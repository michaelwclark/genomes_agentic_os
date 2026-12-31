"""Local, observation-only assignment supervision on the existing Fabric authority.

Only the trusted controller writes here. Host reports carry neither transcripts
nor a right to verify themselves. Decisions are advisory, never queue effects.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from . import assignment_intent as intents
from .assignment_review import review
from .state import db, work_items

Record = dict[str, Any]
Key = tuple[str, int]
_BINDING = ("assignment_id", "revision", "attempt", "host", "thread", "provider")
_FLAGS = {"completed", "context_degraded", "drift"}
_TEXT = {"step", "next_action", "checkpoint", "blocker", "failure", "wait_until", "wait_reason"}
_FIELDS = set(_BINDING) | _FLAGS | _TEXT | {"observation_id", "observed_at", "evidence", "worker_id"}
_TABLES = (
    """CREATE TABLE IF NOT EXISTS assignment_reports (
        assignment_id TEXT, revision INTEGER, observation_id TEXT, body TEXT NOT NULL,
        UNIQUE(assignment_id, revision, observation_id))""",
    """CREATE TABLE IF NOT EXISTS assignment_progress_refs (
        assignment_id TEXT, revision INTEGER, kind TEXT, ref TEXT,
        PRIMARY KEY(assignment_id, revision, kind, ref)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS assignment_review_state (
        assignment_id TEXT, revision INTEGER, escalated INTEGER NOT NULL, progress_at TEXT,
        PRIMARY KEY(assignment_id, revision)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS assignment_verifications (
        assignment_id TEXT, revision INTEGER, observation_id TEXT, criterion TEXT, receipt TEXT,
        PRIMARY KEY(assignment_id, revision, observation_id, criterion))""",
    """CREATE TABLE IF NOT EXISTS assignment_last_check (
        assignment_id TEXT PRIMARY KEY, revision INTEGER, evaluated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS assignment_decisions (
        assignment_id TEXT, revision INTEGER, evaluated_at TEXT, body TEXT NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS assignment_latest_decision
        ON assignment_decisions(assignment_id, revision)""",
)


def utc_now() -> str:
    # Whole-second registry times cannot distinguish an immediate same-thread retry.
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _ensure(conn: sqlite3.Connection) -> None:
    for statement in _TABLES:
        conn.execute(statement)


def _present(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _utc(value: Any) -> datetime:
    try:
        stamp = db.parse_iso(value) if isinstance(value, str) else None
    except ValueError:
        stamp = None
    if stamp is None or stamp.utcoffset() != timedelta(0):
        raise ValueError("expected explicit UTC time")
    return stamp


def _bound(conn: sqlite3.Connection, data: Record) -> Record:
    intent = intents.get(conn, data["assignment_id"])
    if not intent or any(data.get(k) != intent[k] or type(data.get(k)) is not type(intent[k]) for k in _BINDING):
        raise ValueError("stale or unknown assignment binding")
    return intent


def _lease(conn: sqlite3.Connection, intent: Record, report: Record, now: str, *, accepting: bool = False) -> bool:
    """Check ownership without renewing it. A completed run may still need review."""
    if not intent.get("run_id"):
        return True
    row = conn.execute(
        "SELECT status, attempts, lease_owner, lease_until FROM run_queue WHERE id=?", (intent["run_id"],)
    ).fetchone()
    if not row or row["attempts"] != intent["attempt"]:
        return False
    if not accepting and row["status"] in {"done", "completed"} and report.get("completed"):
        return True
    if row["status"] != "running" or not row["lease_owner"] or not row["lease_until"]:
        return False
    if report.get("worker_id") != row["lease_owner"] or _utc(row["lease_until"]) <= _utc(now):
        return False
    worker = conn.execute(
        "SELECT status, lease_until FROM execution_workers WHERE id=?", (row["lease_owner"],)
    ).fetchone()
    return bool(worker and worker["status"] == "online" and _utc(worker["lease_until"]) > _utc(now))


def _reports(conn: sqlite3.Connection, key: Key) -> list[Record]:
    if not _present(conn, "assignment_reports"):
        return []
    rows = conn.execute(
        "SELECT body FROM assignment_reports WHERE assignment_id=? AND revision=? ORDER BY rowid DESC LIMIT 2",
        key,
    ).fetchall()
    return [json.loads(row["body"]) for row in reversed(rows)]


def revision_start(conn: sqlite3.Connection, key: Key) -> str:
    row = conn.execute(
        "SELECT recorded_at FROM assignment_intent_revisions WHERE assignment_id=? AND revision=?", key,
    ).fetchone()
    if row is None:
        raise ValueError("unknown assignment revision")
    return row[0]


def _refs(report: Record) -> set[tuple[str, str]]:
    """A relabelled reference does not imply new work."""
    refs = {("evidence", ref.strip()) for ref in report.get("evidence", {}).values()}
    if report.get("checkpoint"):
        refs.add(("checkpoint", report["checkpoint"].strip()))
    return refs


def _remember_refs(conn: sqlite3.Connection, key: Key, refs: set[tuple[str, str]]) -> bool:
    if not refs:
        return False
    inserted = conn.executemany(
        "INSERT OR IGNORE INTO assignment_progress_refs VALUES (?, ?, ?, ?)",
        [(*key, kind, ref) for kind, ref in refs],
    )
    return inserted.rowcount > 0


def _progress_clock(conn: sqlite3.Connection, key: Key, *, seed: bool = False) -> str | None:
    """Reconstruct old histories once on a write. Read-only review never migrates."""
    if _present(conn, "assignment_review_state"):
        current = conn.execute(
            "SELECT progress_at FROM assignment_review_state WHERE assignment_id=? AND revision=?", key,
        ).fetchone()
        if current:
            return current[0]
    seen: set[tuple[str, str]] = set()
    progress_at = eligible_since = None
    consecutive = 0
    for row in conn.execute(
        "SELECT body FROM assignment_reports WHERE assignment_id=? AND revision=? ORDER BY rowid", key,
    ):
        report = json.loads(row[0])
        refs = _refs(report)
        if refs - seen:
            seen.update(refs)
            progress_at = report["observed_at"]
            consecutive = 0
        consecutive = consecutive + 1 if report.get("failure") else 0
        if consecutive < 2:
            eligible_since = None
        elif consecutive == 2:
            eligible_since = _utc(report["observed_at"])
    if not seed:
        return progress_at
    # Legacy decisions have no observation ID. A referral before the second
    # failure cannot cover this streak. Preserve a possible prior referral
    # within the window rather than delivering it again.
    escalated = False
    if eligible_since is not None:
        for stamp, body in conn.execute(
            "SELECT evaluated_at, body FROM assignment_decisions WHERE assignment_id=? AND revision=? "
            "ORDER BY rowid DESC", key,
        ):
            if _utc(stamp) < eligible_since:
                break
            if json.loads(body)["status"] == "repeated_failure":
                escalated = True
                break
    _remember_refs(conn, key, seen)
    conn.execute("INSERT INTO assignment_review_state VALUES (?, ?, ?, ?)", (*key, int(escalated), progress_at))
    return progress_at


def observe(conn: sqlite3.Connection, data: Record, *, now: str) -> Record:
    """Accept an idempotent full snapshot. Only first-seen references advance progress."""
    if data.keys() - _FIELDS or any(type(data[k]) is not bool for k in _FLAGS & data.keys()):
        raise ValueError("unexpected observation fields")
    for k in (_TEXT & data.keys()) | {"observation_id", "step", "next_action"} | ({"worker_id"} & data.keys()):
        if not isinstance(data.get(k), str) or not data[k].strip() or len(data[k]) > 512:
            raise ValueError("observations need short nonempty identifiers, step and next_action")
    stamp = _utc(data["observed_at"])
    if "wait_until" in data or "wait_reason" in data:
        if not data.get("wait_reason") or _utc(data.get("wait_until")) <= stamp:
            raise ValueError("expected waits need a reason and a future deadline")
    evidence = data.get("evidence", {})
    with db.transaction(conn):
        intent = _bound(conn, data)
        allowed = set(intent["acceptance_criteria"]) | set(intent["obligations"])
        if not isinstance(evidence, dict) or evidence.keys() - allowed or any(
            not isinstance(ref, str) or not ref.strip() or len(ref) > 512 for ref in evidence.values()
        ):
            raise ValueError("unknown criterion or invalid evidence reference")
        key = (intent["assignment_id"], intent["revision"])
        if not _utc(revision_start(conn, key)) <= stamp <= _utc(now):
            raise ValueError("heartbeat outside assignment lifetime")
        if not _lease(conn, intent, data, now, accepting=True):
            raise ValueError("Fabric ownership unavailable, stale or expired")
        _ensure(conn)
        prior = conn.execute(
            "SELECT body FROM assignment_reports WHERE assignment_id=? AND revision=? AND observation_id=?",
            (*key, data["observation_id"]),
        ).fetchone()
        if prior:
            saved = json.loads(prior["body"])
            saved.pop("progress_at")
            if saved != data:
                raise ValueError("conflicting replay")
            return {"accepted": False, "duplicate": True}
        reports = _reports(conn, key)
        last = reports[-1] if reports else {}
        if last and stamp <= _utc(last["observed_at"]):
            raise ValueError("out-of-order observation")
        previous_progress = _progress_clock(conn, key, seed=True)
        progress = _remember_refs(conn, key, _refs(data))
        progress_at = data["observed_at"] if progress else previous_progress or intent["started_at"]
        if progress or not data.get("failure"):
            conn.execute(
                "UPDATE assignment_review_state SET escalated=0, progress_at=? WHERE assignment_id=? AND revision=?",
                (progress_at, *key),
            )
        conn.execute("INSERT INTO assignment_reports VALUES (?, ?, ?, ?)",
                     (*key, data["observation_id"], json.dumps({**data, "progress_at": progress_at})))
    return {"accepted": True, "progress_at": progress_at}


def verify(conn: sqlite3.Connection, data: Record, *, now: str) -> Record:
    """Record the controller's explicit inspection of exact current references."""
    with db.transaction(conn):
        intent = _bound(conn, data)
        key = (intent["assignment_id"], intent["revision"])
        reports = _reports(conn, key)
        if data.get("coordinator") != intent["coordinator"] or not reports:
            raise ValueError("coordinator and current report required")
        current = reports[-1]
        if _utc(now) < _utc(current["observed_at"]):
            raise ValueError("verification predates observation")
        if data["observation_id"] != current["observation_id"] or not _lease(conn, intent, current, now):
            raise ValueError("stale observation or ownership")
        if not isinstance(data["evidence"], dict) or not data["evidence"]:
            raise ValueError("explicit evidence required")
        for criterion, ref in data["evidence"].items():
            if not ref or current.get("evidence", {}).get(criterion) != ref:
                raise ValueError("evidence must match current observation")
            receipt = {"approved_by": data["coordinator"], "ref": ref, "at": now}
            conn.execute("INSERT OR IGNORE INTO assignment_verifications VALUES (?, ?, ?, ?, ?)",
                         (*key, data["observation_id"], criterion, json.dumps(receipt)))
    return {"verified": list(data["evidence"])}


def assess(conn: sqlite3.Connection, assignment_id: str, *, now: str, stale_seconds: int = 900) -> Record:
    """Caller holds a consistent read snapshot or the decision write transaction."""
    intent = intents.get(conn, assignment_id)
    if not intent:
        raise ValueError("unknown assignment")
    key = (assignment_id, intent["revision"])
    reports = _reports(conn, key)
    latest = reports[-1] if reports else {}
    if reports:
        latest["progress_at"] = _progress_clock(conn, key) or intent["started_at"]
        latest["verified"] = [row[0] for row in conn.execute(
            "SELECT criterion FROM assignment_verifications WHERE assignment_id=? AND revision=? AND observation_id=?",
            (*key, latest["observation_id"]),
        )]
    succeeded = False
    # A live leased worker is useful even before the first explicit snapshot.
    # Fabric heartbeats never count as evidence or advance meaningful progress.
    if intent.get("run_id"):
        row = conn.execute(
            """SELECT w.id, w.heartbeat_at FROM run_queue q
               JOIN execution_workers w ON q.lease_owner=w.id
               WHERE q.id=? AND q.status='running' AND q.attempts=? AND w.status='online'""",
            (intent["run_id"], intent["attempt"]),
        ).fetchone()
        if row is None and latest.get("completed"):
            succeeded = bool(conn.execute(
                "SELECT 1 FROM run_queue WHERE id=? AND attempts=? AND status IN ('done','completed')",
                (intent["run_id"], intent["attempt"]),
            ).fetchone())
        if row and not reports:
            latest = {"worker_id": row["id"], "observed_at": row["heartbeat_at"]}
            if _utc(latest["observed_at"]) >= _utc(intent["started_at"]):
                reports.append(latest)
        elif row and row["id"] == latest.get("worker_id") and _utc(row["heartbeat_at"]) > _utc(latest["observed_at"]):
            latest["observed_at"] = row["heartbeat_at"]
    decision = review(intent, reports, now=now, stale_seconds=stale_seconds, terminal=succeeded)
    work = work_items.get(conn, intent["work_item_id"])
    if work and (work["state"] == "archived" or work["attention"] == "closed"):
        decision.update(status="closed", reasons=["master_closed"], recommendation="No action.")
    elif not work or work["state"] == "blocked" or work["blocked_reason"] or work["blockers"]:
        decision.update(status="blocked", reasons=["work_blocked"], recommendation="Ask the master to check work state.")
    elif not _lease(conn, intent, latest, now):
        decision.update(status="unknown", reasons=["ownership_unavailable"],
                        recommendation="Check Fabric lease recovery with the master.")
    elif intent.get("run_id") and not succeeded and decision["status"] == "ready_for_master":
        decision.update(status="waiting", reasons=["awaiting_fabric_success"],
                        recommendation="Wait for Fabric to confirm a successful outcome.")
    status = decision["status"]
    target = {"healthy": None, "waiting": None, "closed": None, "unknown": None,
              "stale": "worker", "context_degraded": "worker", "incomplete": "worker"}.get(status, "master")
    return {"assignment_id": assignment_id, "revision": key[1], "attempt": intent["attempt"],
            "audience": target, **decision}


def recovery_brief(conn: sqlite3.Connection, assignment_id: str, *, now: str, stale_seconds: int = 900) -> Record:
    """Prepare private context on demand, rechecking authority before giving advice."""
    decision = assess(conn, assignment_id, now=now, stale_seconds=stale_seconds)
    if not decision["audience"] or decision["status"] == "ready_for_master":
        raise ValueError("no recovery advice for the current state")
    intent = intents.get(conn, assignment_id)
    reports = _reports(conn, (assignment_id, intent["revision"]))
    latest = reports[-1] if reports else {}
    return {
        "decision": decision,
        "approved": {k: intent[k] for k in ("objective", "constraints", "non_goals", "authority",
                                             "acceptance_criteria", "obligations", "original_intent_ref",
                                             "original_intent_revision") if k in intent},
        "untrusted_observation": {k: latest[k] for k in ("checkpoint", "step", "next_action") if k in latest},
    }


def history(conn: sqlite3.Connection, assignment_id: str) -> list[Record]:
    if not _present(conn, "assignment_decisions"):
        return []
    return [dict(evaluated_at=row[0], **json.loads(row[1])) for row in conn.execute(
        "SELECT evaluated_at, body FROM assignment_decisions WHERE assignment_id=? ORDER BY rowid",
        (assignment_id,),
    )]


def settings(root: str | Path) -> tuple[bool, int, int]:
    """An absent file keeps the scheduler disabled. Manual reviews share the timeout."""
    path = Path(root).expanduser() / "config" / "agentic-doctor.json"
    config = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if not isinstance(config, dict):
        raise ValueError("invalid assignment doctor configuration")
    interval, stale = config.get("interval_seconds", 300), config.get("stale_seconds", 900)
    if not all(type(value) is int and value > 0 for value in (interval, stale)):
        raise ValueError("invalid review interval")
    return config.get("enabled") is True, interval, stale


def _due(reader: sqlite3.Connection, clock: str, interval: int) -> list[str]:
    """Avoid a write lock on every supervisor tick. Recheck in the writer for races."""
    if not _present(reader, "assignment_intent_revisions"):
        return []
    if not _present(reader, "assignment_last_check"):
        return [row[0] for row in reader.execute(
            "SELECT DISTINCT assignment_id FROM assignment_intent_revisions ORDER BY assignment_id"
        )]
    rows = reader.execute(
        """SELECT current.assignment_id, checked.evaluated_at FROM
           (SELECT assignment_id, MAX(revision) revision FROM assignment_intent_revisions
            GROUP BY assignment_id) current
           LEFT JOIN assignment_last_check checked USING (assignment_id, revision)
           ORDER BY current.assignment_id"""
    )
    due = []
    for assignment, last in rows:
        try:
            if last and (_utc(clock) - _utc(last)).total_seconds() < interval:
                continue
        except ValueError:
            # The writer isolates and reports a corrupt timestamp for this item.
            pass
        due.append(assignment)
    return due


def tick(root: str | Path, *, dry_run: bool = True, now: str | None = None) -> Record:
    """Opt in only on the authority. No external calls or long-running database lock."""
    enabled, interval, stale = settings(root)
    if not enabled:
        return {"status": "disabled", "ok": True}
    database = db.default_db_path(root)
    clock = now or utc_now()
    if not database.is_file():
        return {"ok": False, "status": "unavailable"}
    with closing(db.connect_readonly(database, busy_timeout_ms=250)) as reader:
        todo = _due(reader, clock, interval)
    if dry_run:
        return {"ok": True, "status": "preview", "assignments": todo}
    changed = []
    failures = []
    if todo:
        with closing(db.connect(database, busy_timeout_ms=250)) as conn:
            _ensure(conn)
            for assignment_id in todo:
                try:
                    decision = _record_if_due(conn, assignment_id, clock, interval, stale)
                except (ValueError, TypeError, KeyError, sqlite3.Error):
                    # Never include worker content or abort unrelated assignments.
                    failures.append("assessment_unavailable")
                    continue
                if decision is not None:
                    changed.append(decision)
    return {"ok": not failures, "status": "degraded" if failures else "observed",
            "changes": changed, "failures": failures}


def _record_if_due(
    conn: sqlite3.Connection, assignment_id: str, clock: str, interval: int, stale: int,
) -> Record | None:
    with db.transaction(conn):
        key = (assignment_id, intents.get(conn, assignment_id)["revision"])
        last = conn.execute(
            "SELECT evaluated_at FROM assignment_last_check WHERE assignment_id=? AND revision=?", key,
        ).fetchone()
        if last and (_utc(clock) - _utc(last[0])).total_seconds() < interval:
            return None
        conn.execute("INSERT OR REPLACE INTO assignment_last_check VALUES (?, ?, ?)", (*key, clock))
        prior = conn.execute(
            "SELECT body FROM assignment_decisions WHERE assignment_id=? AND revision=? ORDER BY rowid DESC LIMIT 1",
            key,
        ).fetchone()
        _progress_clock(conn, key, seed=True)
        decision = assess(conn, assignment_id, now=clock, stale_seconds=stale)
        if decision["status"] == "repeated_failure":
            # One master referral per unresolved streak, even if evidence gaps or
            # lease visibility change. Assessment still returns the current gaps.
            claim = conn.execute(
                "UPDATE assignment_review_state SET escalated=1 WHERE assignment_id=? AND revision=? AND escalated=0",
                key,
            )
            if not claim.rowcount:
                return None
        elif prior and json.loads(prior[0]) == decision:
            return None
        conn.execute("INSERT INTO assignment_decisions VALUES (?, ?, ?, ?)", (*key, clock, json.dumps(decision)))
        return decision
