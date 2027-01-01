"""Local admission for recurring monitors. Fabric still owns run and effect leases."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import socket
import sqlite3
import time
from uuid import uuid4


DEFAULTS = dict(wakes=4, uncached=64000, cached=500000, output=16000, tools=32,
                responses=16, context_bytes=16384, failures=3)
LABEL = re.compile(r"[a-zA-Z0-9_.-]{1,80}")


def _path(root):
    return root / "state" / "monitor-wakes.sqlite3"


def _connect(root, preview):
    path = _path(root)
    if preview and path.exists():
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    if not preview:
        path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(":memory:" if preview else path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS lanes(lane TEXT PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS events(
          at REAL, lane TEXT, host TEXT, model TEXT, outcome TEXT,
          cached INTEGER, uncached INTEGER, output INTEGER, tools INTEGER, responses INTEGER);
        CREATE INDEX IF NOT EXISTS by_lane ON events(lane, at);
        CREATE INDEX IF NOT EXISTS by_time ON events(at);
    """)
    return db


def _load(db, lane, preview=False):
    db.execute("BEGIN" if preview else "BEGIN IMMEDIATE")
    row = db.execute("SELECT data FROM lanes WHERE lane=?", (lane,)).fetchone()
    return json.loads(row[0]) if row else {}


def _save(db, lane, state, now, outcome, usage=None):
    db.execute("INSERT OR REPLACE INTO lanes VALUES (?,?)", (lane, json.dumps(state)))
    db.execute("DELETE FROM events WHERE at < ?", (now - 30 * 86400,))
    db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?)",
               (now, lane, socket.gethostname(), state["model"], outcome,
                *(usage or (None,) * 5)))
    db.commit()


def report(root):
    if not _path(root).exists():
        return []
    with closing(_connect(root, True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute("""
          SELECT lane,host,model,outcome,count(*) AS events,count(cached) AS measured,
                 sum(cached) AS cached,sum(uncached) AS uncached,sum(output) AS output,
                 sum(tools) AS tools,sum(responses) AS responses
          FROM events WHERE at >= ? GROUP BY lane,host,model,outcome ORDER BY 1,2,3,4
        """, (time.time() - 86400,))]


def _snapshot(root, policy):
    lane = policy["lane"]
    model = policy.get("model", "unknown")
    if policy.keys() - {"lane", "model", "limits", "override"}:
        raise ValueError
    if not all(LABEL.fullmatch(value) for value in (lane, model)):
        raise ValueError
    limits = {**DEFAULTS, **policy.get("limits", {})}
    if limits.keys() != DEFAULTS.keys() or any(type(v) is not int or not 0 < v <= 10**9
                                              for v in limits.values()):
        raise ValueError
    path = root / "state" / "monitor-inputs" / (lane + ".json")
    if not path.is_file():
        raise ValueError
    with path.open("rb") as handle:
        raw = handle.read(min(65536, limits["context_bytes"]) + 1)
    if len(raw) > min(65536, limits["context_bytes"]):
        raise ValueError
    event = json.loads(raw)
    if event["kind"] not in ("heartbeat", "waiting", "review", "fix", "test", "resume"):
        raise ValueError
    identity = [event["kind"], event["head"], event["delta"]]
    if not all(isinstance(v, str) and v.strip() for v in identity):
        raise ValueError
    fingerprint = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return lane, model, limits, event, fingerprint


def decide(root: Path, policy, *, preview=False, dispatch=None, timeout=0):
    """Queue preview is advisory. Only a fresh dispatch claim permits model work."""
    try:
        return _decide(root, policy, preview, dispatch, timeout)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, RecursionError):
        return {"reason": "invalid-monitor-state", "retry_seconds": 1800}


def _decide(root, policy, preview, dispatch, timeout):
    lane, model, limits, event, key = _snapshot(root, policy)
    now = time.time()
    with closing(_connect(root, preview)) as db:
        state = _load(db, lane, preview)
        if not state.get("owner"):
            state["model"] = model
        result = {"fingerprint": key, "retry_seconds": 900}
        override = policy.get("override") or {}
        forced = (override.get("fingerprint") == key and LABEL.fullmatch(override.get("id", ""))
                  and isinstance(override.get("reason"), str) and override["reason"].strip()
                  and override["id"] not in state.get("used", []))
        counts = db.execute("""
          SELECT count(CASE WHEN outcome IN ('start','override') THEN 1 END),sum(cached),sum(uncached),sum(output),sum(tools),sum(responses)
          FROM events WHERE lane=? AND at>? AND outcome IN ('start','override','done','failed')
        """,
                            (lane, now - 3600)).fetchone()
        metrics = ("wakes", "cached", "uncached", "output", "tools", "responses")
        remaining = {name: limits[name] - (value or 0) for name, value in zip(metrics, counts)}
        capped = min(remaining.values()) <= 0
        if dispatch is not None and dispatch != key:
            reason = "superseded"
        elif event.get("approved", True) is not True or event.get("available", True) is not True:
            reason = "hold"
        elif event["kind"] in ("waiting", "heartbeat"):
            reason = event["kind"]
            result["retry_seconds"] = 1800 if reason == "waiting" else 900
        elif state.get("until", 0) > now:
            reason = "owned"
        elif not forced and state.get("owner"):
            reason = "uncertain"
        elif not forced and key in state.get("done", []):
            reason = "duplicate"
            result["retry_seconds"] = 1800
        elif not forced and state.get("pause", 0) > now:
            reason = "circuit-open"
        elif not forced and capped:
            reason = "limit"
        elif dispatch is None and state.get("pending") == key and state.get("expires", 0) > now:
            reason = "pending"
        elif dispatch is None:
            reason = "ready"
            state.update(pending=key, expires=now + 900)
        else:
            reason = "override" if forced else "start"
            if forced:
                state.setdefault("used", []).append(override["id"])
            result["budget"] = {k: limits[k] if forced else remaining[k] for k in metrics[1:]}
            state.pop("pending", None)
            state.update(owner=uuid4().hex, until=now + timeout + 60, model=model,
                         adapter_ticket=[key, result["budget"]], deadline=now + timeout)
            result.update(owner=state["owner"], lane=lane, failures=limits["failures"])
        if not preview:
            _save(db, lane, state, now, reason)
        return dict(result, reason=reason)


def _usage(stdout):
    # A trusted adapter emits one compact final record. Never retain its raw output.
    try:
        row = json.loads(stdout.strip().splitlines()[-1])["monitor_usage"]
        values = tuple(row[k] for k in ("cached", "uncached", "output", "tools", "responses"))
        if all(type(v) is int and 0 <= v <= 10**9 for v in values):
            return values
    except (ValueError, IndexError, KeyError, AttributeError, TypeError, RecursionError):
        pass
    return None


def finish(root, claim, execution):
    lane = claim["lane"]
    now = time.time()
    usage = _usage(execution.get("stdout"))
    with closing(_connect(root, False)) as db:
        state = _load(db, lane)
        if state.get("owner") != claim["owner"]:
            return
        state.pop("owner")
        state.pop("until")
        state.pop("adapter_ticket", None)
        state.pop("deadline", None)
        if execution.get("ok"):
            state["done"] = (state.get("done", []) + [claim["fingerprint"]])[-128:]
            state.update(errors=0, pause=0)
        else:
            state["errors"] = state.get("errors", 0) + 1
            if state["errors"] >= claim["failures"]:
                state["pause"] = now + 1800
        if usage is None:
            state["pause"] = now + 3600
        outcome = "done" if execution.get("ok") else "failed"
        _save(db, lane, state, now, outcome, usage)


def monitor_input(root, lane, model, fingerprint, budget):
    """Bind the installed harness to one scheduler claim and one immutable input."""
    _, _, _, event, key = _snapshot(root, {"lane": lane, "model": model, "limits": {"context_bytes": 65536}})
    if fingerprint is None and budget is None:
        return {"preview": True, "fingerprint": key, "kind": event["kind"]}
    if (not isinstance(budget, dict) or key != fingerprint or event["kind"] in ("heartbeat", "waiting")
            or event.get("approved", True) is not True or event.get("available", True) is not True):
        raise ValueError("non-actionable monitor input")
    with closing(_connect(root, False)) as db:
        state = _load(db, lane)
        seconds = int(state.get("deadline", 0) - time.time()) - 2
        if (state.get("adapter_ticket") != [key, budget] or state.get("model") != model
                or not state.get("owner") or seconds < 1):
            raise ValueError("missing or stale monitor admission")
        del state["adapter_ticket"]
        db.execute("UPDATE lanes SET data=? WHERE lane=?", (json.dumps(state), lane))
        db.commit()
    return {"timeout": seconds, "input": {k: event[k] for k in ("kind", "head", "delta")}}
