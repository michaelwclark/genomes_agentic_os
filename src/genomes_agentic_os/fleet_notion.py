"""Project approved fleet/v1 snapshots to a dedicated Notion database.

Run once from the single designated projection host. The immutable input is
the retry source. Receipts guard ambiguous writes, never schedule work, and
cannot advance an Auto-Dev task. Nothing is published without --apply.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from . import notion_api
from .fleet_policy import approved_ticket, pull_request_pattern
from .notion_bridge import client_from_environment

MAX_BYTES = 512 * 1024
MAX_ROWS = 100
TEXT = {"assignment": "Assignment", "stage": "Stage", "host": "Host",
        "blocker": "Blocker", "next_action": "Next action"}
TRACKER_URL = re.compile(r"https://linear\.app/genomes/issue/AGE-[1-9]\d*(?:/[\w-]+)?")
PRIVATE = re.compile(
    r"(?i)://|[/\\]|[\x00-\x1f\x7f]|@|bearer\b|password|secret|api[_ -]?key|"
    r"authorization|token\s*[:=]|(?:gh[pousr]_|ntn_|sk-|xox[baprs]-)\S+|[\w-]{48,}"
)


class Hold(ValueError):
    """A record needs review before any further submission."""


def timestamp(raw: str) -> str:
    try:
        instant = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError
        return instant.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:00Z")
    except (ValueError, AttributeError, TypeError):
        raise Hold("invalid_timestamp") from None


def clean(row: dict[str, Any]) -> dict[str, Any]:
    if row.get("links_rejected"):
        raise Hold("unsafe_link")
    key = row.get("work_id")
    version = row.get("version")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}", key):
        raise Hold("invalid_work_id")
    if PRIVATE.search(key) or type(version) is not int or not 1 <= version < 2**53:
        raise Hold("invalid_identity")
    # Auto-Dev emits canonical IDs. Use their exact project + AGE suffix to
    # update the same row as a reviewed coordinator snapshot, never a second ID.
    key = approved_ticket(key, allow_short=True)
    if not key:
        raise Hold("unapproved_project")
    heartbeat = row.get("heartbeat_at")
    stale = row.get("stale") is True
    if not heartbeat and not stale:
        raise Hold("missing_heartbeat")
    out = {"Work ID": key, "Version": version, "Heartbeat": timestamp(heartbeat) if heartbeat else None}
    for name, field in TEXT.items():
        value = row.get(name) or ""
        if not isinstance(value, str) or len(value) > 240 or PRIVATE.search(value):
            raise Hold("unsafe_text")
        out[field] = value.strip()
    if not all(out[k] for k in ("Stage", "Host", "Next action")):
        raise Hold("missing_status")
    if stale:
        out["Stage"] = "Stale · " + out["Stage"]
    for name, field, pattern in (("tracker_url", "Tracker", TRACKER_URL),
                                 ("pr_url", "PR", pull_request_pattern())):
        url = row.get(name)
        if url and (not isinstance(url, str) or len(url) > 300 or not pattern.fullmatch(url)):
            raise Hold("unsafe_link")
        if field == "Tracker" and url:
            if url.split("/")[5] != key:
                raise Hold("wrong_tracker")
            # Human-readable slugs can contain private assignment details.
            url = "https://linear.app/genomes/issue/" + key
        out[field] = url or None
    return out


def snapshot(path: Path) -> list[dict[str, Any]]:
    with path.open("rb") as src:
        raw = src.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise Hold("snapshot_too_large")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("schema") != "fleet/v1":
        raise Hold("invalid_schema")
    items = data.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ROWS or not all(isinstance(r, dict) for r in items):
        raise Hold("invalid_items")
    rows = [clean(r) for r in items]
    if len({r["Work ID"].casefold() for r in rows}) != len(rows):
        raise Hold("duplicate_input")
    return rows


def properties(row: dict[str, Any]) -> dict[str, Any]:
    props = {}
    for key, value in row.items():
        if key in ("Heartbeat", "Last sync"):
            prop = {"date": {"start": value} if value else None}
        elif key in ("PR", "Tracker"):
            prop = {"url": value}
        elif key == "Version":
            prop = {"number": value}
        else:
            prop = {"title" if key == "Work ID" else "rich_text":
                    [{"type": "text", "text": {"content": value}}] if value else []}
        props[key] = prop
    return props


class Notion:
    """Use only the shared, ancestry-checked bridge and one data source."""

    def __init__(self, parent: str, database: str):
        self.parent = str(UUID(parent))
        self.database = str(UUID(database))
        meta = client_from_environment().request("getDatabase", {"databaseId": self.database})
        owner = meta.get("parent") or {}
        if (meta.get("inTrash") or str(UUID(meta["id"])) != self.database
                or owner.get("type") != "page_id" or str(UUID(owner["id"])) != self.parent
                or len(meta.get("dataSourceIds", [])) != 1):
            raise Hold("wrong_destination")
        self.source = str(UUID(meta["dataSourceIds"][0]))

    def read(self, key: str):
        res = notion_api.query_database(self.database, {"property": "Work ID", "title": {"equals": key}})
        if not res:
            return None
        if len(res) != 1:
            raise Hold("duplicate_destination")
        page = res[0]
        owner = page.get("parent") or {}
        if (page.get("inTrash") or owner.get("type") != "data_source_id"
                or str(UUID(owner["id"])) != self.source):
            raise Hold("wrong_row_parent")
        row = notion_api.notion_page_summary(page)["properties"]
        if row.get("Work ID") != key or type(row.get("Version")) is not int:
            raise Hold("invalid_destination_row")
        for field in ("Heartbeat", "Last sync"):
            if field == "Heartbeat" and row.get(field) is None:
                continue
            row[field] = timestamp(row.get(field))
        return page["id"], row

    def write(self, page_id: str | None, row: dict[str, Any]):
        if page_id:
            notion_api.update_database_page(page_id, properties(row), approved_parent_page_id=self.parent)
        else:
            notion_api.create_database_page(self.database, properties(row), approved_parent_page_id=self.parent)


def persist(path: Path, info: dict[str, Any]):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(info, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def exclusive(directory: Path):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / ".writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def publish(target, row, directory: Path, *, apply: bool, now: str) -> str:
    """Caller serializes one designated writer. Never blindly retry a mutation."""
    key, version = row["Work ID"], row["Version"]
    name = hashlib.sha256(f"{target.database}:{key.casefold()}".encode()).hexdigest()
    path = directory / (name + ".json")
    prior = json.loads(path.read_text()) if path.exists() else {}
    digest = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
    live = target.read(key)
    current = live[1] if live else {}
    seen = current.get("Version", 0)
    if prior and (seen < prior["version"] or live is None):
        raise Hold("uncertain_or_regressed")
    if prior.get("page_id") and prior["page_id"] != live[0]:
        raise Hold("identity_changed")
    if prior and seen == prior["version"]:
        saved = {k: current.get(k) for k in row}
        if hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest() != prior["digest"]:
            raise Hold("unreconciled_version")
        if prior.get("last_sync") and prior["last_sync"] != current.get("Last sync"):
            raise Hold("sync_changed")
    if seen > version:
        return "superseded"
    if seen == version and any(current.get(k) != v for k, v in row.items()):
        raise Hold("version_conflict")
    if not apply:
        return "unchanged" if seen == version else ("update" if live else "create")
    receipt = {"work_id": key, "version": version, "digest": digest,
               "page_id": live[0] if live else None, "status": "pending"}
    if seen < version:
        desired = {**row, "Last sync": timestamp(now)}
        persist(path, {**receipt, "last_sync": desired["Last sync"]})
        try:
            target.write(receipt["page_id"], desired)
        except Exception:
            # The provider may have committed before the response was lost.
            # A retry is never a second write unless the old request is resolved.
            live = target.read(key)
            if not live or any(live[1].get(k) != v for k, v in desired.items()):
                raise Hold("unconfirmed_write") from None
        else:
            live = target.read(key)
        if (not live or (receipt["page_id"] and live[0] != receipt["page_id"])
                or any(live[1].get(k) != v for k, v in desired.items())):
            raise Hold("readback_failed")
    persist(path, {**receipt, "status": "verified", "page_id": live[0],
                   "last_sync": live[1]["Last sync"]})
    return "unchanged" if seen == version else "verified"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--parent", required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--receipts", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        rows = snapshot(args.snapshot)
        target = Notion(args.parent, args.database)
        with exclusive(args.receipts):
            for row in rows:
                result = publish(target, row, args.receipts, apply=args.apply,
                                 now=datetime.now(timezone.utc).isoformat())
                print(json.dumps({"work_id": row["Work ID"], "version": row["Version"], "result": result}))
        return 0
    except Hold as error:
        print(json.dumps({"result": "held", "reason": str(error)}))
    except Exception:
        # Provider output, request payloads and paths must not appear in operator logs.
        print(json.dumps({"result": "held", "reason": "check_input_bridge_or_receipts"}))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
