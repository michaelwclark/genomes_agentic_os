"""Assignment Doctor checks using synthetic worker snapshots and a fixed clock."""

from copy import deepcopy

import pytest

from genomes_agentic_os.assignment_review import review

START = "2026-01-02T10:00:00Z"
CUTOFF = "2026-01-02T10:15:00Z"
RECENT = "2026-01-02T10:28:00Z"
NOW = "2026-01-02T10:30:00Z"
FUTURE = "2026-01-02T10:40:00Z"
INTENT = {
    "started_at": START,
    "objective": "Repair session logging",
    "acceptance_criteria": {"A1": "Preserve both transcripts", "A2": "Preserve retries"},
    "obligations": ["tests", "review", "monitoring", "closeout"],
}
REQUIRED = [*INTENT["acceptance_criteria"], *INTENT["obligations"]]
CURRENT = {"observed_at": RECENT, "progress_at": RECENT, "step": "testing"}
COMPLETE = {
    **CURRENT,
    "completed": True,
    "verified": REQUIRED,
    "evidence": {key: f"receipt-{key}" for key in REQUIRED},
}


@pytest.mark.parametrize(
    ("history", "status", "reason"),
    [
        ([], "offline", "no_heartbeat"),
        ([CURRENT], "healthy", "within_progress_window"),
        ([{"observed_at": RECENT}], "stale", "progress_expired"),
        ([{**CURRENT, "progress_at": CUTOFF}], "stale", "progress_expired"),
        ([{**COMPLETE, "observed_at": CUTOFF}], "offline", "heartbeat_expired"),
        ([{**COMPLETE, "blocker": "private"}], "blocked", "open_blocker"),
        ([{**COMPLETE, "drift": True}], "drift", "intent_mismatch"),
        ([{**COMPLETE, "context_degraded": True}], "context_degraded", "context_loss"),
        ([{**COMPLETE, "failure": "private"}], "incomplete", "unresolved_failure"),
        ([{**COMPLETE, "completed": False}], "healthy", "within_progress_window"),
        ([{**COMPLETE, "completed": "true"}], "healthy", "within_progress_window"),
        ([COMPLETE], "ready_for_master", "evidence_verified"),
    ],
)
def test_health_and_completion_precedence(history: list[dict], status: str, reason: str) -> None:
    before = deepcopy(history)
    decision = review(INTENT, history, now=NOW)
    assert decision["status"] == status
    assert decision["reasons"] == [reason]
    assert decision["recommendation"]
    assert "private" not in repr(decision)
    assert history == before
    assert review(INTENT, history, now=NOW) == decision


def test_first_report_grace_and_custom_timeout() -> None:
    assert review(INTENT, [], now=START)["status"] == "waiting"
    assert review(INTENT, [CURRENT], now=NOW, stale_seconds=120)["status"] == "offline"
    assert review(INTENT, [CURRENT], now=NOW, stale_seconds=121)["status"] == "healthy"


@pytest.mark.parametrize("reason", ["CI", "review"])
def test_bounded_wait_excuses_lack_of_progress_but_not_worker_loss(reason: str) -> None:
    waiting = {**CURRENT, "progress_at": START, "wait_reason": reason, "wait_until": FUTURE}
    assert review(INTENT, [waiting], now=NOW)["status"] == "waiting"
    assert review(INTENT, [{**waiting, "wait_reason": " "}], now=NOW)["status"] == "stale"
    assert review(INTENT, [{**waiting, "wait_until": NOW}], now=NOW)["status"] == "stale"
    assert review(INTENT, [{**waiting, "observed_at": CUTOFF}], now=NOW)["status"] == "offline"
    assert review(INTENT, [{**waiting, "completed": True}], now=NOW)["status"] == "waiting"


def test_failure_streak_resets_with_progress_or_clearance_and_ignores_replays() -> None:
    failure = {"progress_at": START, "observed_at": RECENT, "failure": "private failure"}
    newer = {**failure, "observed_at": NOW}
    assert review(INTENT, [failure, newer], now=NOW)["status"] == "repeated_failure"
    assert review(INTENT, [failure, failure], now=NOW)["status"] == "incomplete"
    assert review(INTENT, [failure, {**newer, "progress_at": NOW}], now=NOW)["status"] == "incomplete"
    assert review(INTENT, [failure, {**CURRENT, "observed_at": NOW}], now=NOW)["status"] == "healthy"


@pytest.mark.parametrize("key", REQUIRED)
def test_latest_snapshot_needs_both_current_reference_and_verification(key: str) -> None:
    previous = {**COMPLETE, "observed_at": RECENT}
    latest = {**COMPLETE, "observed_at": NOW}
    for gap in (
        {"verified": [item for item in REQUIRED if item != key]},
        {"evidence": {**COMPLETE["evidence"], key: "  "}},
        {"evidence": {**COMPLETE["evidence"], key: True}},
    ):
        decision = review(INTENT, [previous, {**latest, **gap}], now=NOW)
        assert decision["status"] == "incomplete"
        assert decision["missing"] == [key]
        assert "receipt-" not in repr(decision)


@pytest.mark.parametrize("gap", [{"verified": None}, {"verified": "tests"}, {"evidence": []}, {"evidence": {}}])
def test_malformed_evidence_fails_closed(gap: dict) -> None:
    decision = review(INTENT, [{**COMPLETE, **gap}], now=NOW)
    assert decision["reasons"] == ["evidence_gap"]
    assert decision["missing"] == REQUIRED


@pytest.mark.parametrize(
    "change",
    [
        {"acceptance_criteria": {}},
        {"acceptance_criteria": {"A1": ""}},
        {"obligations": ["A1"]},
        {"obligations": "tests"},
        {"objective": " "},
    ],
)
def test_invalid_intent_cannot_be_satisfied(change: dict) -> None:
    assert review({**INTENT, **change}, [COMPLETE], now=NOW)["reasons"] == ["invalid_intent"]


@pytest.mark.parametrize("stamp", ["bad", None, FUTURE, "2026-01-02T10:29:00", "2026-01-01T22:00:00Z"])
def test_invalid_heartbeat_does_not_clear_completion(stamp: str | None) -> None:
    decision = review(INTENT, [{**COMPLETE, "observed_at": stamp}], now=NOW)
    assert decision["reasons"] == ["invalid_heartbeat"]
    assert decision["missing"] == REQUIRED


def test_invalid_clock_and_future_progress() -> None:
    assert review(INTENT, [COMPLETE], now=NOW, stale_seconds=0)["reasons"] == ["invalid_clock"]
    assert review(INTENT, [COMPLETE], now="bad")["reasons"] == ["invalid_clock"]
    assert review(INTENT, [{**COMPLETE, "progress_at": NOW}], now=NOW)["reasons"] == ["invalid_progress"]


def test_out_of_order_completion_cannot_replace_a_newer_blocker() -> None:
    blocked = {**CURRENT, "observed_at": NOW, "blocker": "private"}
    decision = review(INTENT, [blocked, COMPLETE], now=NOW)
    assert decision["reasons"] == ["out_of_order"]
    assert "private" not in repr(decision)


@pytest.mark.parametrize(
    "pending",
    [{"wait_until": FUTURE}, {"wait_until": "bad"}, {"wait_reason": "review"}],
)
def test_unconfirmed_wait_cannot_clear_completion(pending: dict) -> None:
    assert review(INTENT, [{**COMPLETE, **pending}], now=NOW)["reasons"] == ["unconfirmed_wait"]
