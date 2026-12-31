"""Durable, opt-in assignment intent in the coordinator's state database.

A thread may host multiple assignments. Only an assignment ID identifies a
revision stream. Replaying the original registration returns the effective
intent without rewinding that stream. The caller authenticates the coordinator
and enforces the authority boundary before submitting steering. The optional
run ID reserves a binding before dispatch; the observer must verify the lease.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import re
import sqlite3
from typing import Any

from .state import db, work_items

Intent = dict[str, Any]

# Only opaque codes may appear in advisory output. Their issuer must supply
# non-secret identifiers; descriptive strings stay in the local intent record.
_CODE = re.compile(r"[A-Za-z0-9:._-]{1,128}")
_BINDING = {"host", "provider", "thread", "run_id"}
_SOURCE = {"original_intent_ref", "original_intent_revision"}
_EDITABLE = _BINDING | _SOURCE | {
    "objective", "acceptance_criteria", "constraints", "non_goals", "obligations", "attempt",
}
_FIELDS = _EDITABLE | {
    "assignment_id", "work_item_id", "parent_assignment_id", "original_request",
    "authority", "coordinator", "started_at", "revision",
}

# Created only on first registration. Read-only supervisor ticks must work
# against older databases without creating schema or changing work lifecycle.
_CREATE = """
CREATE TABLE IF NOT EXISTS assignment_intent_revisions (
    assignment_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    work_item_id TEXT NOT NULL REFERENCES work_items(id),
    recorded_at TEXT NOT NULL,
    intent_json TEXT NOT NULL,
    PRIMARY KEY (assignment_id, revision)
) WITHOUT ROWID
"""


def _present(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='assignment_intent_revisions'"
    ).fetchone() is not None


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"{field} must be nonempty text")
    return value


def _code(value: Any, field: str) -> None:
    if not isinstance(value, str) or not _CODE.fullmatch(value):
        raise ValueError(f"{field} must be a non-secret code of 1–128 characters (A-Z, a-z, 0-9, :._-)")


def _positive(value: Any, field: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{field} must be a positive integer")
    return value


def _utc(value: str) -> datetime:
    try:
        timestamp = db.parse_iso(_text(value, "timestamp"))
    except ValueError:
        raise ValueError("an explicit UTC timestamp is required") from None
    if timestamp.utcoffset() != timedelta(0):
        raise ValueError("an explicit UTC timestamp is required")
    return timestamp


def _validate_evidence_requirements(intent: Intent) -> None:
    criteria = intent.get("acceptance_criteria")
    if not isinstance(criteria, dict) or not criteria:
        raise ValueError("acceptance_criteria must map IDs to expected outcomes")
    for key, outcome in criteria.items():
        _code(key, "criterion ID")
        _text(outcome, "criterion outcome")
    for field in ("constraints", "non_goals", "obligations"):
        if not isinstance(intent[field], list):
            raise ValueError(f"{field} must be a list")
        validate_item = _code if field == "obligations" else _text
        for item in intent[field]:
            validate_item(item, field)
    obligations = list(dict.fromkeys([*intent["obligations"], "tests", "closeout"]))
    if criteria.keys() & set(obligations):
        raise ValueError("criterion and obligation IDs must be distinct")
    intent["obligations"] = obligations


def _validate(intent: Intent) -> None:
    _code(intent.get("assignment_id"), "assignment_id")
    if "parent_assignment_id" in intent:
        _code(intent["parent_assignment_id"], "parent_assignment_id")
    if "run_id" in intent:
        _text(intent["run_id"], "run_id")
    for field in (
        "work_item_id", "coordinator", "authority", "original_request",
        "objective", "thread", "host", "provider",
    ):
        _text(intent.get(field), field)
    _positive(intent["attempt"], "attempt")
    if _SOURCE.intersection(intent):
        _text(intent.get("original_intent_ref"), "original_intent_ref")
        revision = intent.get("original_intent_revision")
        if isinstance(revision, str):
            _text(revision, "original_intent_revision")
        else:
            _positive(revision, "original_intent_revision")
    _validate_evidence_requirements(intent)


def _latest(conn: sqlite3.Connection, assignment_id: str) -> sqlite3.Row | None:
    _code(assignment_id, "assignment_id")
    if not _present(conn):
        return None
    return conn.execute(
        "SELECT intent_json, recorded_at FROM assignment_intent_revisions "
        "WHERE assignment_id=? ORDER BY revision DESC LIMIT 1",
        (assignment_id,),
    ).fetchone()


def get(conn: sqlite3.Connection, assignment_id: str) -> Intent | None:
    """Return the current revision, or None for an unregistered assignment."""
    row = _latest(conn, assignment_id)
    return json.loads(row["intent_json"]) if row else None


def history(conn: sqlite3.Connection, assignment_id: str) -> list[Intent]:
    """Return original intent followed by approved revisions in commit order."""
    _code(assignment_id, "assignment_id")
    if not _present(conn):
        return []
    rows = conn.execute(
        "SELECT intent_json FROM assignment_intent_revisions WHERE assignment_id=? ORDER BY revision",
        (assignment_id,),
    )
    return [json.loads(row["intent_json"]) for row in rows]


def list_current(conn: sqlite3.Connection) -> list[Intent]:
    """Load one consistent snapshot across threads and nested assignments."""
    if not _present(conn):
        return []
    rows = conn.execute(
        """
        SELECT intent_json FROM assignment_intent_revisions
        JOIN (
            SELECT assignment_id, MAX(revision) AS revision FROM assignment_intent_revisions
            GROUP BY assignment_id
        ) USING (assignment_id, revision)
        ORDER BY assignment_id
        """
    )
    return [json.loads(row["intent_json"]) for row in rows]


def _append(conn: sqlite3.Connection, intent: Intent, now: str) -> None:
    conn.execute(
        "INSERT INTO assignment_intent_revisions "
        "(assignment_id, revision, work_item_id, recorded_at, intent_json) VALUES (?, ?, ?, ?, ?)",
        (intent["assignment_id"], intent["revision"], intent["work_item_id"], now, json.dumps(intent)),
    )


def register(conn: sqlite3.Connection, payload: Intent, *, now: str) -> Intent:
    """Register before dispatch or explicitly adopt a desktop assignment."""
    if not isinstance(payload, dict) or payload.keys() - _FIELDS:
        raise ValueError("invalid registration fields")
    intent = {
        "revision": 1, "attempt": 1, "constraints": [], "non_goals": [],
        "obligations": [], "started_at": now, **payload,
    }
    if _positive(intent["revision"], "revision") != 1:
        raise ValueError("registration must begin at revision 1")
    _validate(intent)
    if _utc(intent["started_at"]) > _utc(now):
        raise ValueError("started_at cannot be in the future")
    with db.transaction(conn):
        if work_items.get(conn, intent["work_item_id"]) is None:
            raise ValueError("unknown work_item_id")
        parent = intent.get("parent_assignment_id")
        if parent and (parent == intent["assignment_id"] or not get(conn, parent)):
            raise ValueError("invalid parent_assignment_id")
        conn.execute(_CREATE)
        original = conn.execute(
            "SELECT intent_json FROM assignment_intent_revisions WHERE assignment_id=? AND revision=1",
            (intent["assignment_id"],),
        ).fetchone()
        if original:
            first = json.loads(original["intent_json"])
            if "started_at" not in payload:
                intent["started_at"] = first["started_at"]
            if intent != first:
                raise ValueError("assignment_id already registered with different intent")
            return get(conn, intent["assignment_id"]) or first
        _append(conn, intent, now)
    return intent


def revise(
    conn: sqlite3.Connection, assignment_id: str, changes: Intent, *,
    coordinator: str, expected_revision: int, now: str,
) -> Intent:
    """Append authorized steering, fencing previous attempts on continuation."""
    if not isinstance(changes, dict) or not changes or changes.keys() - _EDITABLE:
        raise ValueError("changes must specify editable fields only")
    if _SOURCE.intersection(changes) and not _SOURCE.issubset(changes):
        raise ValueError("revise the original intent reference and revision together")
    _positive(expected_revision, "expected_revision")
    with db.transaction(conn):
        row = _latest(conn, assignment_id)
        if row is None:
            raise ValueError("unknown assignment_id")
        current = json.loads(row["intent_json"])
        if coordinator != current["coordinator"]:
            raise ValueError("coordinator approval required")
        if expected_revision != current["revision"]:
            raise ValueError("stale assignment revision")
        if _utc(now) < _utc(row["recorded_at"]):
            raise ValueError("revision predates current intent")
        updated = {**current, **changes}
        moved = any(updated.get(key) != current.get(key) for key in _BINDING)
        if moved or "attempt" in changes:
            next_attempt = current["attempt"] + 1
            if _positive(changes.get("attempt", next_attempt), "attempt") != next_attempt:
                raise ValueError("continuation must increment attempt by one")
            updated.update(attempt=next_attempt, started_at=now)
        _validate(updated)
        if updated == current:
            raise ValueError("revision must change effective intent")
        updated["revision"] += 1
        _append(conn, updated, now)
    return updated
