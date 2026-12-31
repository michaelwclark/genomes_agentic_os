"""Bounded offline status for authorized local clients. No task or provider writes."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .fleet_policy import approved_ticket, pull_request_pattern

SCHEMA = "fleet/v1"
MAX_BYTES = 512 * 1024
MAX_ROWS = 100
DEFAULT_STALE = 45 * 60
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,159}")
_SECRET = re.compile(
    r"(?i)://|@|(?:^|[\s:=])[/\\~]|[A-Z]:\\|(?:password|passwd|secret|token|api[_-]?key)\s*[:=]"
    r"|bearer\s+|-----BEGIN|\b(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-|ntn_|secret_|AKIA)[a-z0-9_-]{8,}"
    r"|[a-z0-9+]{40,}"
)


def _links() -> dict[str, re.Pattern[str]]:
    return {
        "pr_url": pull_request_pattern(),
        "tracker_url": re.compile(r"https://linear\.app/genomes/issue/(AGE-[1-9][0-9]{0,9})(?:/[a-z0-9-]{1,160})?/?"),
    }


Row = dict[str, Any]


def _timestamp(value: object) -> datetime | None:
    """Read timezone-aware timestamps only. Missing time never implies freshness."""
    if not isinstance(value, str) or len(value) > 40 or "T" not in value:
        return None
    try:
        stamp = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (OverflowError, ValueError):
        return None


def _iso(value: datetime) -> str:
    """Use sortable UTC timestamps in both renderers."""
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _load(path: Path) -> Row:
    """Read one explicit regular file without following final symlinks or blocking on FIFOs."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular file")
        data = source.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Snapshot size limit exceeded")
    try:
        value = json.loads(data.decode("utf-8"))
    except (RecursionError, ValueError):
        raise ValueError("Invalid snapshot JSON") from None
    if not isinstance(value, dict):
        raise ValueError("Invalid snapshot object")
    return value


def _label(value: object, limit: int = 120) -> str | None:
    """Take only reviewed public labels, suppressing private-looking values in full."""
    if isinstance(value, str) and value.strip() and len(value) <= limit and value.isprintable():
        if not _SECRET.search(value):
            return value.strip()
    return None


def _item(raw: Row, captured: datetime, now: datetime, stale_after: int) -> Row:
    """Project only public fields. Never expand a source path or a linked object."""
    key, version = raw.get("work_id"), raw.get("version")
    if not isinstance(key, str) or not _ID.fullmatch(key) or not _label(key, 160):
        raise ValueError("Invalid work ID")
    if type(version) is not int or not 1 <= version < 2**53:
        raise ValueError("Invalid work version")
    row: Row = {"work_id": key, "version": version}
    for field in ("host", "agent", "worktree", "stage", "pr_state", "tracker_state"):
        label = _label(raw.get(field))
        if label and re.fullmatch(r"[\w. :()-]+", label):
            row[field] = label
    for field in ("assignment", "blocker", "next_action"):
        if label := _label(raw.get(field), 200):
            row[field] = label
    branch = _label(raw.get("branch"), 160)
    if branch and re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", branch) and ".." not in branch:
        row["branch"] = branch
    commit = raw.get("commit")
    if isinstance(commit, str) and re.fullmatch(r"[0-9a-fA-F]{7,40}", commit):
        row["commit"] = commit
    ticket = raw.get("tracker_id")
    if isinstance(ticket, str) and re.fullmatch(r"AGE-[1-9][0-9]{0,9}", ticket):
        row["tracker_id"] = ticket
    links = _links()
    for field, pattern in links.items():
        url = raw.get(field)
        if isinstance(url, str) and len(url) <= 260 and (match := pattern.fullmatch(url)):
            if field == "tracker_url":
                if match[1] != row.get("tracker_id", match[1]):
                    continue
                row["tracker_id"] = match[1]
                url = "https://linear.app/genomes/issue/" + match[1]
            row[field] = url.rstrip("/")
    # A rejected link must stay distinguishable from an intentionally empty
    # link when this sanitized report is passed to the status writer.
    if raw.get("links_rejected") or any(
        raw.get(field) not in (None, "") and field not in row for field in links
    ):
        row["links_rejected"] = True
    completed, total = raw.get("completed"), raw.get("total")
    if type(completed) is int and 0 <= completed <= 1_000_000:
        row["completed"] = completed
    if type(total) is int and 1 <= total <= 1_000_000 and total >= row.get("completed", 0):
        row["total"] = total
    artifacts = raw.get("artifacts")
    if isinstance(artifacts, list):
        labels = [value for item in artifacts[:12] if (value := _label(item, 80)) and "/" not in value]
        if labels:
            row["artifacts"] = labels
    heartbeat = _timestamp(raw.get("heartbeat_at"))
    sync = _timestamp(raw.get("last_sync_at"))
    for name, stamp in (("heartbeat_at", heartbeat), ("last_sync_at", sync)):
        if stamp:
            row[name] = _iso(stamp)
    row["stale"] = (
        raw.get("stale") is True or heartbeat is None or heartbeat > captured
        or captured > now or (now - heartbeat).total_seconds() >= stale_after
    )
    return row


def read_snapshot(path: Path, *, now: datetime | None = None, stale_after: int = DEFAULT_STALE) -> Row:
    """Read the highest version per work ID and reject contradictory same-version reports."""
    snapshot = _load(path)
    items = snapshot.get("items")
    captured = _timestamp(snapshot.get("captured_at"))
    if snapshot.get("schema") != SCHEMA or not captured or not isinstance(items, list):
        raise ValueError("Expected a timestamped fleet/v1 snapshot")
    if len(items) > MAX_ROWS or not 1 <= stale_after <= 86400:
        raise ValueError("Snapshot limit exceeded or invalid freshness threshold")
    now = now or datetime.now(timezone.utc)
    versions: dict[tuple[str, int], Row] = {}
    latest: dict[str, Row] = {}
    for raw in items:
        if not isinstance(raw, dict):
            raise ValueError("Invalid work item")
        item = _item(raw, captured, now, stale_after)
        key, version = item["work_id"], item["version"]
        if versions.setdefault((key, version), item) != item:
            raise ValueError("Conflicting reports for this work ID and version")
        if key not in latest or latest[key]["version"] < version:
            latest[key] = item
    return {"schema": SCHEMA, "captured_at": _iso(captured), "items": list(latest.values())}


def task_snapshot(
    path: Path, version: int, host: str | None = None, *,
    assignment: str | None = None, next_action: str | None = None,
) -> Row:
    """Adapt one Auto-Dev task without reading its referenced files or private narrative."""
    task = _load(path)
    if task.get("schema") != "development-task/v1":
        raise ValueError("Expected development-task/v1")
    lease = task.get("lease") if isinstance(task.get("lease"), dict) else {}
    tree = task.get("worktree") if isinstance(task.get("worktree"), dict) else {}
    now = datetime.now(timezone.utc)
    expiry = _timestamp(lease.get("until"))
    row = _item({
        "work_id": task.get("canonical_work_id"), "version": version, "host": host,
        "assignment": assignment, "next_action": next_action,
        "agent": lease.get("owner"), "stage": task.get("state"), "tracker_id": task.get("ticket"),
        "heartbeat_at": lease.get("heartbeat_at"), "stale": not expiry or expiry <= now,
        "worktree": tree.get("name"), "branch": tree.get("branch"),
        "blocker": "Review task failure" if task.get("failure") else None,
    }, now, now, DEFAULT_STALE)
    ticket = row.get("tracker_id")
    if not ticket or approved_ticket(row["work_id"]) != ticket:
        raise ValueError("Expected a personal Agentic OS task")
    row["tracker_url"] = "https://linear.app/genomes/issue/" + row["tracker_id"]
    return {"schema": SCHEMA, "captured_at": _iso(now), "items": [row]}


def main(argv: list[str] | None = None) -> int:
    """Send a sanitized snapshot or self-contained dashboard to stdout."""
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--snapshot", type=Path, help="Reviewed public fleet/v1 snapshot")
    source.add_argument("--task", type=Path, help="Single personal Auto-Dev development-task/v1")
    parser.add_argument("--version", type=int, help="Monotonic work version, required with --task")
    parser.add_argument("--host", help="Verified host label for --task")
    parser.add_argument("--assignment", help="Reviewed public assignment label for --task")
    parser.add_argument("--next-action", help="Reviewed public next step for --task")
    parser.add_argument("--work-id", help="Return only this exact work ID")
    parser.add_argument("--format", choices=("json", "html"), default="json")
    args = parser.parse_args(argv)
    try:
        if args.task:
            if not args.version:
                raise ValueError("Provide a positive --version with --task")
            data = task_snapshot(
                args.task, args.version, args.host,
                assignment=args.assignment, next_action=args.next_action,
            )
        else:
            if any(value is not None for value in (args.version, args.host, args.assignment, args.next_action)):
                raise ValueError("Task metadata applies only to --task")
            data = read_snapshot(args.snapshot)
        if args.work_id is not None:
            data["items"] = [item for item in data["items"] if item["work_id"] == args.work_id]
            if not data["items"]:
                raise ValueError("Work ID absent from this snapshot")
        if args.format == "html":
            from .fleet_dashboard import render
            print(render(data))
        else:
            print(json.dumps(data, sort_keys=True))
    except (ValueError, OSError):
        print("Cannot read fleet status. Verify input, version, work ID and permissions.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
