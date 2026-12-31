"""Deterministic, advisory review of one current assignment attempt.

The observer owns authority checks and evidence verification. This module never
reads evidence, interprets domain output, dispatches work, or archives a thread.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .state.db import parse_iso


def _utc(value: Any) -> datetime | None:
    """Reject missing, naive or non-UTC timestamps instead of assuming local time."""
    if not isinstance(value, str):
        return None
    try:
        stamp = parse_iso(value)
    except ValueError:
        return None
    return stamp if stamp.utcoffset() == timedelta(0) else None


def _text(value: Any) -> bool:
    """Require an actual, nonblank reference or description."""
    return isinstance(value, str) and bool(value.strip())


def _required(intent: dict) -> list[str] | None:
    """Preserve declared order and reject empty or ambiguous completion gates."""
    criteria = intent.get("acceptance_criteria")
    obligations = intent.get("obligations", [])
    if not isinstance(criteria, dict) or not criteria or not isinstance(obligations, list):
        return None
    ids = [*criteria, *obligations]
    if not all(map(_text, ids)) or not all(map(_text, criteria.values())) or len(set(ids)) != len(ids):
        return None
    return ids


def _missing(required: list[str], latest: dict) -> list[str]:
    """A previous snapshot cannot vouch for a reference in this one."""
    evidence = latest.get("evidence")
    verified = latest.get("verified")
    if not isinstance(evidence, dict) or not isinstance(verified, list):
        return required
    checked = {item for item in verified if _text(item)}
    return [key for key in required if key not in checked or not _text(evidence.get(key))]


def review(intent: dict, observations: list[dict], *, now: str, stale_seconds: int = 900, terminal: bool = False) -> dict:
    """Review normalized, oldest-first snapshots from one intent revision and attempt.

    Only the latest snapshot supplies current state, including any open blocker
    and the independently verified IDs for its exact evidence references. The
    previous snapshot distinguishes repeated failures from a single report.
    Callers must filter out old attempts and never accept worker-supplied
    verification. All outputs are advisory, even when ready for master review.
    """
    required = _required(intent)
    missing = required or []

    def result(status: str, reason: str, prompt: str) -> dict:
        """Expose only codes, intent IDs and fixed guidance, never worker text."""
        return {"status": status, "reasons": [reason], "missing": missing, "recommendation": prompt}

    current, start = _utc(now), _utc(intent.get("started_at"))
    if not required or not _text(intent.get("objective")):
        return result("incomplete", "invalid_intent", "Ask the master to confirm the objective and criteria.")
    if not start or not current or start > current or type(stale_seconds) is not int or stale_seconds <= 0:
        return result("incomplete", "invalid_clock", "Verify the assignment start, review time and timeout.")
    if not observations:
        if (current - start).total_seconds() >= stale_seconds:
            return result("offline", "no_heartbeat", "Check host reachability and the existing Fabric lease.")
        return result("waiting", "awaiting_first_report", "Allow the worker time to report its first step.")

    latest = observations[-1]
    heartbeat = _utc(latest.get("observed_at"))
    if not heartbeat or not start <= heartbeat <= current:
        return result("incomplete", "invalid_heartbeat", "Request a current observation for this attempt.")
    if not terminal and (current - heartbeat).total_seconds() >= stale_seconds:
        return result("offline", "heartbeat_expired", "Check host reachability and the existing Fabric lease.")

    prior = observations[-2] if len(observations) >= 2 else {}
    previous = _utc(prior.get("observed_at"))
    if previous and previous > heartbeat:
        return result("incomplete", "out_of_order", "Recheck the latest observation for this attempt.")
    progress = start if latest.get("progress_at") is None else _utc(latest["progress_at"])
    if not progress or not start <= progress <= heartbeat:
        return result("incomplete", "invalid_progress", "Check the latest progress timestamp against the heartbeat.")
    missing = _missing(required, latest)
    if latest.get("blocker"):
        return result("blocked", "open_blocker", "Ask the master to resolve the blocker before continuing.")
    if latest.get("drift"):
        return result("drift", "intent_mismatch", "Compare the next action with the approved objective and non-goals.")
    if latest.get("context_degraded"):
        return result("context_degraded", "context_loss", "Restore the latest checkpoint and approved intent.")
    if latest.get("failure"):
        if prior.get("failure") and previous and progress <= previous < heartbeat:
            return result("repeated_failure", "consecutive_failures", "Ask the master to review the failed attempts.")
        return result("incomplete", "unresolved_failure", "Check the failure and record the next recovery step.")

    wait_until = _utc(latest.get("wait_until"))
    if wait_until and current < wait_until and _text(latest.get("wait_reason")):
        return result("waiting", "expected_wait", "Recheck when the declared wait ends.")
    if latest.get("completed") is True:
        if (wait_until and current < wait_until) or (
            wait_until is None and (latest.get("wait_until") or latest.get("wait_reason"))
        ):
            return result("incomplete", "unconfirmed_wait", "Confirm that outstanding waits have ended.")
        if missing:
            return result("incomplete", "evidence_gap", "Return the missing criteria for independent verification.")
        return result("ready_for_master", "evidence_verified", "Ask the master to review the evidence and decide.")
    if (current - progress).total_seconds() >= stale_seconds:
        return result("stale", "progress_expired", "Compare the checkpoint and next action with the approved intent.")
    return result("healthy", "within_progress_window", "Continue observing the current assignment.")
