"""Exercise the advisory supervisor against temporary registry and Fabric state."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from threading import Barrier
from typing import Iterator

import pytest

from genomes_agentic_os import assignment_doctor as doctor
from genomes_agentic_os import assignment_intent as intents
from genomes_agentic_os.state import db, execution_fabric as fabric, queue, work_items


START = "2026-12-30T12:00:00Z"
FIRST = "2026-12-30T12:01:00Z"
SECOND = "2026-12-30T12:02:00Z"
DUE = "2026-12-30T12:05:00Z"
LATER = "2026-12-30T12:06:00Z"
NEXT = "2026-12-30T12:10:00Z"
STALE = "2026-12-30T12:15:00Z"
INTENT = dict(
    assignment_id="a", work_item_id="task", coordinator="master", authority="observe",
    original_request="private request", objective="Preserve logs", acceptance_criteria={"AC1": "Two logs"},
    thread="desktop", host="one", provider="manual", obligations=["review"],
)
BINDING = dict(assignment_id="a", revision=1, attempt=1, thread="desktop", host="one", provider="manual")
REPORT = dict(**BINDING, observation_id="r1", observed_at=FIRST, step="check", next_action="verify")
PROOF = {"AC1": "ref-a", "review": "ref-b", "tests": "ref-c", "closeout": "ref-d"}
COMPLETE = dict(**REPORT, completed=True, evidence=PROOF)
CHECK = dict(**BINDING, observation_id="r1", coordinator="master", evidence=PROOF)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(db.connect(db.default_db_path(tmp_path))) as connection:
        work_items.upsert(connection, item_id="task", state="ready", title="Review evidence", now=START)
        yield connection


@pytest.fixture
def desktop(conn: sqlite3.Connection) -> sqlite3.Connection:
    intents.register(conn, INTENT, now=START)
    return conn


def enable(root: Path, body: str = '{"enabled":true}') -> None:
    """Enable only the synthetic authority, with no scheduled processes."""
    config = root / "config" / "agentic-doctor.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text(body, encoding="utf-8")


def test_absent_disabled_invalid_and_unavailable_are_non_mutating(tmp_path: Path) -> None:
    assert doctor.tick(tmp_path, dry_run=False)["status"] == "disabled"
    enable(tmp_path, '{"enabled":false}')
    assert doctor.tick(tmp_path, dry_run=False)["status"] == "disabled"
    enable(tmp_path, '{"enabled":true,"interval_seconds":true}')
    with pytest.raises(ValueError):
        doctor.tick(tmp_path, dry_run=False)
    enable(tmp_path)
    assert doctor.tick(tmp_path, dry_run=False)["status"] == "unavailable"
    assert not db.default_db_path(tmp_path).exists()


def test_no_registration_and_first_read_preserve_state(conn: sqlite3.Connection, tmp_path: Path) -> None:
    enable(tmp_path)
    assert doctor.tick(tmp_path, dry_run=False, now=START)["changes"] == []
    with pytest.raises(ValueError, match="unknown assignment"):
        doctor.assess(conn, "a", now=START)
    intents.register(conn, INTENT, now=START)
    with closing(db.connect_readonly(db.default_db_path(tmp_path))) as reader:
        assert doctor.history(reader, "a") == []
        assert doctor.assess(reader, "a", now=START)["status"] == "waiting"
        assert doctor.assess(reader, "a", now=STALE)["status"] == "offline"
    assert doctor.tick(tmp_path, now=START)["assignments"] == ["a"]
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='assignment_decisions'").fetchone()


def test_only_new_checkpoints_or_evidence_count_as_progress(desktop: sqlite3.Connection) -> None:
    assert doctor.observe(desktop, REPORT, now=FIRST)["progress_at"] == START
    same = dict(REPORT, observation_id="r2", observed_at=STALE, step="new text")
    assert doctor.observe(desktop, same, now=STALE)["progress_at"] == START
    assert doctor.assess(desktop, "a", now=STALE)["status"] == "stale"
    for i, checkpoint, evidence, expected in (
        (16, "one", {}, 16), (17, "one", {}, 16), (18, "two", {}, 18),
        (19, "two", PROOF, 19), (20, "two", PROOF, 19),
    ):
        stamp = f"2026-12-30T12:{i}:00Z"
        report = dict(REPORT, observation_id=f"r{i}", observed_at=stamp, checkpoint=checkpoint, evidence=evidence)
        result = doctor.observe(desktop, report, now=stamp)
        assert result["progress_at"] == f"2026-12-30T12:{expected}:00Z"
        assert doctor.assess(desktop, "a", now=stamp)["status"] == "healthy"


@pytest.mark.parametrize("invalid", [
    {"revision": True}, {"attempt": 2}, {"host": "other"}, {"provider": "other"}, {"thread": "other"},
    {"revision": 2}, {"assignment_id": "unknown"}, {"verified": list(PROOF)}, {"progress_at": FIRST},
    {"completed": "true"}, {"step": " "}, {"step": "x" * 513}, {"observed_at": SECOND},
    {"observed_at": "2026-12-30T11:00:00Z"}, {"observed_at": "2026-12-30T12:01:00"},
    {"evidence": {"unknown": "ref"}}, {"evidence": {"AC1": ""}}, {"wait_until": SECOND},
    {"wait_reason": "CI", "wait_until": FIRST},
])
def test_invalid_reports_never_create_history(desktop: sqlite3.Connection, invalid: dict) -> None:
    with pytest.raises(ValueError):
        doctor.observe(desktop, dict(REPORT, **invalid), now=FIRST)
    assert not desktop.in_transaction
    assert doctor.assess(desktop, "a", now=FIRST)["reasons"] == ["awaiting_first_report"]


def test_report_replay_across_connections_and_one_decision(desktop: sqlite3.Connection, tmp_path: Path) -> None:
    enable(tmp_path)
    barrier = Barrier(2, timeout=10)

    def submit() -> dict:
        with closing(db.connect(db.default_db_path(tmp_path))) as other:
            barrier.wait()
            return doctor.observe(other, REPORT, now=FIRST)

    def supervise() -> list:
        barrier.wait()
        return doctor.tick(tmp_path, dry_run=False, now=FIRST)["changes"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        received = [pool.submit(submit) for _ in range(2)]
        assert sorted(f.result()["accepted"] for f in received) == [False, True]
        ticks = [pool.submit(supervise) for _ in range(2)]
        assert sorted(len(f.result()) for f in ticks) == [0, 1]
    assert len(doctor.history(desktop, "a")) == 1
    with pytest.raises(ValueError, match="conflicting replay"):
        doctor.observe(desktop, dict(REPORT, step="rewrite"), now=FIRST)
    with pytest.raises(ValueError, match="out-of-order"):
        doctor.observe(desktop, dict(REPORT, observation_id="older", observed_at=START), now=FIRST)
    assert desktop.execute("SELECT count(*) FROM assignment_reports").fetchone()[0] == 1


def test_master_verifies_current_snapshot_only_and_replay_is_idempotent(desktop: sqlite3.Connection) -> None:
    before = work_items.get(desktop, "task")
    with pytest.raises(ValueError):
        doctor.verify(desktop, CHECK, now=FIRST)
    doctor.observe(desktop, COMPLETE, now=FIRST)
    assert doctor.assess(desktop, "a", now=FIRST)["status"] == "incomplete"
    for changes in ({"coordinator": "worker"}, {"evidence": {}}, {"evidence": {"AC1": "ref-a", "tests": "old"}}):
        with pytest.raises(ValueError):
            doctor.verify(desktop, dict(CHECK, **changes), now=FIRST)
    assert set(doctor.assess(desktop, "a", now=FIRST)["missing"]) == set(PROOF)
    doctor.verify(desktop, dict(CHECK, evidence={"AC1": "ref-a"}), now=FIRST)
    assert set(doctor.assess(desktop, "a", now=FIRST)["missing"]) == {"review", "tests", "closeout"}
    doctor.verify(desktop, CHECK, now=FIRST)
    doctor.verify(desktop, CHECK, now=SECOND)
    assert desktop.execute("SELECT count(*) FROM assignment_verifications").fetchone()[0] == len(PROOF)
    decision = doctor.assess(desktop, "a", now=SECOND)
    assert decision["status"] == "ready_for_master" and decision["audience"] == "master"
    revised = dict(COMPLETE, observation_id="r2", observed_at=SECOND, evidence=dict(PROOF, AC1="replacement"))
    doctor.observe(desktop, revised, now=SECOND)
    with pytest.raises(ValueError, match="stale"):
        doctor.verify(desktop, CHECK, now=SECOND)
    with pytest.raises(ValueError, match="match"):
        doctor.verify(desktop, dict(CHECK, observation_id="r2"), now=SECOND)
    assert set(doctor.assess(desktop, "a", now=SECOND)["missing"]) == set(PROOF)
    assert work_items.get(desktop, "task") == before


def test_controller_cannot_predate_report(desktop: sqlite3.Connection) -> None:
    doctor.observe(desktop, COMPLETE, now=FIRST)
    with pytest.raises(ValueError):
        doctor.verify(desktop, CHECK, now=START)
    assert doctor.assess(desktop, "a", now=FIRST)["status"] == "incomplete"


@pytest.mark.parametrize("fields", [
    {"state": "blocked", "blocked_reason": "private"},
    {"state": "ready", "blockers": [{"id": "private"}]},
])
def test_open_work_blockers_override_completed_receipts(desktop: sqlite3.Connection, fields: dict) -> None:
    doctor.observe(desktop, COMPLETE, now=FIRST)
    doctor.verify(desktop, CHECK, now=FIRST)
    work_items.upsert(desktop, item_id="task", title="Check", now=SECOND, **fields)
    decision = doctor.assess(desktop, "a", now=SECOND)
    assert decision["status"] == "blocked" and "private" not in repr(decision)
    work_items.upsert(desktop, item_id="task", title="Check", state="archived", now=DUE)
    assert doctor.assess(desktop, "a", now=DUE)["audience"] is None


def test_steering_and_host_changes_fence_reports_and_receipts(desktop: sqlite3.Connection) -> None:
    doctor.observe(desktop, COMPLETE, now=FIRST)
    doctor.verify(desktop, CHECK, now=FIRST)
    intents.revise(desktop, "a", {"objective": "Check a new scenario"}, coordinator="master",
                   expected_revision=1, now=SECOND)
    with pytest.raises(ValueError):
        doctor.observe(desktop, dict(REPORT, revision=2), now=SECOND)
    with pytest.raises(ValueError):
        doctor.verify(desktop, CHECK, now=SECOND)
    doctor.observe(desktop, dict(COMPLETE, revision=2, observed_at=SECOND), now=SECOND)
    assert set(doctor.assess(desktop, "a", now=SECOND)["missing"]) == set(PROOF)
    intents.revise(desktop, "a", {"host": "two"}, coordinator="master", expected_revision=2, now=DUE)
    with pytest.raises(ValueError):
        doctor.observe(desktop, dict(COMPLETE, revision=2, observed_at=DUE), now=DUE)
    new = dict(REPORT, host="two", revision=3, attempt=2, observed_at=DUE)
    doctor.observe(desktop, new, now=DUE)
    assert doctor.assess(desktop, "a", now=DUE)["attempt"] == 2


def test_unchanged_tick_starts_new_interval_and_keeps_advice_private(
    desktop: sqlite3.Connection, tmp_path: Path,
) -> None:
    enable(tmp_path)
    doctor.observe(desktop, dict(REPORT, observed_at=START), now=START)
    assert doctor.tick(tmp_path, dry_run=False, now=START)["changes"][0]["status"] == "healthy"
    assert doctor.tick(tmp_path, dry_run=False, now=DUE)["changes"] == []
    doctor.observe(desktop, dict(REPORT, observation_id="r2", observed_at=LATER, failure="private"), now=LATER)
    assert doctor.tick(tmp_path, dry_run=False, now=LATER)["changes"] == []
    doctor.observe(desktop, dict(REPORT, observation_id="r3", observed_at=NEXT, failure="private"), now=NEXT)
    only, = doctor.tick(tmp_path, dry_run=False, now=NEXT)["changes"]
    assert only["status"] == "repeated_failure" and only["audience"] == "master"
    assert doctor.tick(tmp_path, dry_run=False, now=STALE)["changes"] == []
    history = doctor.history(desktop, "a")
    assert [row["evaluated_at"] for row in history] == [START, NEXT]
    assert "private" not in repr(history)


def assign(conn: sqlite3.Connection, *, worker_seconds: int = 600, task_seconds: int = 600) -> tuple[dict, dict]:
    """Register before dispatch, then claim through the real temporary Fabric tables."""
    intents.register(conn, dict(INTENT, run_id="run"), now=START)
    assert doctor.assess(conn, "a", now=START)["status"] == "unknown"
    fabric.configure_queue(conn, "jobs", max_concurrency=1)
    fabric.configure_worker_pool(conn, "test", queue_name="jobs", max_workers=1, max_concurrency=1)
    worker = fabric.register_worker(conn, "owner", pool_name="test", lease_seconds=worker_seconds, now=START)
    fabric.enqueue_task(conn, queue_name="jobs", worker_pool="test", kind="manual", id="run", created_at=START)
    claim = fabric.claim_next(
        conn, worker_id="owner", worker_token=worker["lease_token"], lease_seconds=task_seconds, now=START,
    )
    assert claim and claim["id"] == "run"
    return worker, claim


@pytest.mark.parametrize("worker_seconds,task_seconds", [(300, 600), (600, 300)])
def test_expired_worker_or_task_yields_no_action_and_leaves_lease_untouched(
    conn: sqlite3.Connection, tmp_path: Path, worker_seconds: int, task_seconds: int,
) -> None:
    assign(conn, worker_seconds=worker_seconds, task_seconds=task_seconds)
    enable(tmp_path)
    with pytest.raises(ValueError, match="ownership"):
        doctor.observe(conn, dict(REPORT, worker_id="stranger"), now=FIRST)
    doctor.observe(conn, dict(COMPLETE, worker_id="owner"), now=FIRST)
    assert doctor.assess(conn, "a", now=SECOND)["status"] == "incomplete"
    before = queue.get(conn, "run")
    with pytest.raises(ValueError, match="ownership"):
        doctor.verify(conn, CHECK, now=DUE)
    with pytest.raises(ValueError, match="ownership"):
        doctor.observe(conn, dict(REPORT, observation_id="r2", observed_at=DUE, worker_id="owner"), now=DUE)
    only, = doctor.tick(tmp_path, dry_run=False, now=DUE)["changes"]
    assert only["status"] == "unknown" and only["audience"] is None
    assert only["reasons"] == ["ownership_unavailable"]
    assert queue.get(conn, "run") == before


@pytest.mark.parametrize("outcome,expected", [("done", "ready_for_master"), ("failed", "unknown")])
def test_completed_run_requires_success_and_exact_evidence(
    conn: sqlite3.Connection, outcome: str, expected: str,
) -> None:
    worker, task = assign(conn)
    doctor.observe(conn, dict(COMPLETE, worker_id="owner"), now=FIRST)
    fabric.complete_task(conn, "run", worker_id="owner", worker_token=worker["lease_token"],
                         lease_token=task["lease_token"], status=outcome, now=SECOND)
    if outcome == "done":
        assert doctor.assess(conn, "a", now=SECOND)["status"] == "incomplete"
        doctor.verify(conn, CHECK, now=SECOND)
    else:
        with pytest.raises(ValueError, match="ownership"):
            doctor.verify(conn, CHECK, now=SECOND)
    with pytest.raises(ValueError, match="ownership"):
        doctor.observe(conn, dict(REPORT, observation_id="r2", observed_at=DUE, worker_id="owner"), now=DUE)
    assert doctor.assess(conn, "a", now=DUE)["status"] == expected


def test_review_wait_suppresses_stalled_progress_only_until_its_deadline(desktop: sqlite3.Connection) -> None:
    waiting = dict(REPORT, wait_reason="Await review", wait_until=NEXT)
    doctor.observe(desktop, waiting, now=FIRST)
    assert doctor.assess(desktop, "a", now=DUE, stale_seconds=300)["status"] == "waiting"
    doctor.observe(desktop, dict(waiting, observation_id="r2", observed_at=LATER), now=LATER)
    assert doctor.assess(desktop, "a", now=NEXT, stale_seconds=300)["status"] == "stale"


def test_recovered_fabric_attempt_needs_new_coordinator_binding(conn: sqlite3.Connection) -> None:
    assign(conn, worker_seconds=300, task_seconds=300)
    doctor.observe(conn, dict(COMPLETE, worker_id="owner"), now=FIRST)
    doctor.verify(conn, CHECK, now=FIRST)
    assert fabric.recover_expired_leases(conn, now=LATER)["recovered"] == ["run"]
    new_worker = fabric.register_worker(conn, "replacement", pool_name="test", now=NEXT)
    claim = fabric.claim_next(conn, worker_id="replacement", worker_token=new_worker["lease_token"], now=NEXT)
    assert claim and claim["id"] == "run" and claim["attempts"] == 2
    assert doctor.assess(conn, "a", now=NEXT)["status"] == "unknown"
    next_report = dict(COMPLETE, observed_at=NEXT, worker_id="replacement")
    with pytest.raises(ValueError, match="ownership"):
        doctor.observe(conn, next_report, now=NEXT)
    intents.revise(conn, "a", {"host": "two"}, coordinator="master", expected_revision=1, now=NEXT)
    doctor.observe(conn, dict(next_report, host="two", attempt=2, revision=2), now=NEXT)
    assert set(doctor.assess(conn, "a", now=NEXT)["missing"]) == set(PROOF)
    with pytest.raises(ValueError):
        doctor.verify(conn, CHECK, now=NEXT)
    assert queue.get(conn, "run") == claim


def test_verified_live_claim_waits_for_success_and_keeps_terminal_proof(conn):
    worker, task = assign(conn)
    doctor.observe(conn, dict(COMPLETE, worker_id="owner"), now=FIRST)
    doctor.verify(conn, CHECK, now=SECOND)
    assert doctor.assess(conn, "a", now=SECOND)["reasons"] == ["awaiting_fabric_success"]
    fabric.complete_task(conn, "run", worker_id="owner", worker_token=worker["lease_token"],
                         lease_token=task["lease_token"], status="done", now=DUE)
    assert doctor.assess(conn, "a", now=STALE, stale_seconds=300)["status"] == "ready_for_master"


def test_worker_heartbeat_is_not_assignment_progress(conn):
    worker, _ = assign(conn, task_seconds=1800, worker_seconds=1800)
    assert doctor.assess(conn, "a", now=FIRST)["status"] == "healthy"
    assert doctor.assess(conn, "a", now=LATER, stale_seconds=300)["status"] == "offline"
    fabric.heartbeat_worker(conn, worker_id="owner", worker_token=worker["lease_token"], now=LATER)
    assert doctor.assess(conn, "a", now=LATER, stale_seconds=300)["status"] == "stale"


def test_one_malformed_lease_does_not_starve_next_assignment(conn, tmp_path):
    assign(conn)
    intents.register(conn, dict(INTENT, assignment_id="b"), now=START)
    conn.execute("UPDATE run_queue SET lease_until='private' WHERE id='run'")
    enable(tmp_path)
    result = doctor.tick(tmp_path, now=FIRST, dry_run=False)
    assert not result["ok"] and "private" not in repr(result)
    assert [item["assignment_id"] for item in result["changes"]] == ["b"]


def test_recovery_brief_contains_checkpoint_only_when_needed(desktop):
    doctor.observe(desktop, dict(REPORT, context_degraded=True, checkpoint="safe-ref"), now=FIRST)
    brief = doctor.recovery_brief(desktop, "a", now=SECOND)
    assert brief["approved"]["objective"] == INTENT["objective"]
    assert brief["untrusted_observation"]["checkpoint"] == "safe-ref"
    assert "original_request" not in repr(brief)
    doctor.observe(desktop, dict(REPORT, observation_id="r2", observed_at=SECOND), now=SECOND)
    with pytest.raises(ValueError, match="no recovery"):
        doctor.recovery_brief(desktop, "a", now=SECOND)


def test_between_intervals_no_writer_opens(desktop, tmp_path, monkeypatch):
    enable(tmp_path)
    assert doctor.tick(tmp_path, now=START, dry_run=False)["ok"]
    monkeypatch.setattr(db, "connect", lambda *a, **kw: pytest.fail("unexpected write connection"))
    assert doctor.tick(tmp_path, now=FIRST, dry_run=False)["changes"] == []
    assert doctor.tick(tmp_path, now=FIRST)["assignments"] == []


@pytest.mark.parametrize("field", ["checkpoint", "evidence"])
def test_replayed_reference_after_omission_or_alternation_is_not_progress(
    desktop: sqlite3.Connection, field: str,
) -> None:
    """Only previously unseen references may refresh the current revision's progress clock."""
    progress = []
    for stamp, ref in [(FIRST, "A"), (SECOND, None), (DUE, "A"), (LATER, "B"), (NEXT, "A"), (STALE, "B")]:
        report = dict(REPORT, observation_id=stamp, observed_at=stamp)
        if ref:
            report[field] = ref if field == "checkpoint" else {"AC1": ref}
        progress.append(doctor.observe(desktop, report, now=stamp)["progress_at"])
    assert progress == [FIRST, FIRST, FIRST, LATER, LATER, LATER]
    assert doctor.assess(desktop, "a", now=STALE, stale_seconds=300)["status"] == "stale"

    intents.revise(desktop, "a", {"objective": "Recheck the evidence"}, coordinator="master",
                   expected_revision=1, now=STALE)
    revised = dict(report, revision=2)
    assert doctor.observe(desktop, revised, now=STALE)["progress_at"] == STALE


@pytest.mark.parametrize("initial", [{"checkpoint": "cp1"}, {"evidence": {"AC1": "ref-a"}}])
def test_replayed_reference_does_not_restart_an_escalation(
    desktop: sqlite3.Connection, tmp_path: Path, initial: dict,
) -> None:
    enable(tmp_path, '{"enabled":true,"interval_seconds":1}')
    changes = []
    for stamp, fields in [(FIRST, initial), (SECOND, {}), (DUE, initial), (LATER, {})]:
        report = dict(REPORT, observation_id=stamp, observed_at=stamp, failure="same_fault", **fields)
        doctor.observe(desktop, report, now=stamp)
        changes.extend(doctor.tick(tmp_path, now=stamp, dry_run=False)["changes"])
    assert [(row["status"], row["audience"]) for row in changes] == [
        ("incomplete", "worker"), ("repeated_failure", "master"),
    ]
    assert [row["evaluated_at"] for row in doctor.history(desktop, "a")] == [FIRST, SECOND]


def test_escalation_deduplicates_even_when_verified_evidence_changes(
    desktop: sqlite3.Connection, tmp_path: Path,
) -> None:
    """Live gaps reflect each report, but unchanged repeated failures need one master review."""
    enable(tmp_path, '{"enabled":true,"interval_seconds":1}')
    changes = []
    for stamp, checked in [(FIRST, None), (SECOND, "AC1"), (DUE, "tests"), (LATER, None)]:
        report = dict(REPORT, observation_id=stamp, observed_at=stamp, failure="same_fault", evidence=PROOF)
        doctor.observe(desktop, report, now=stamp)
        if checked:
            receipt = dict(CHECK, observation_id=stamp, evidence={checked: PROOF[checked]})
            doctor.verify(desktop, receipt, now=stamp)
        assert set(doctor.assess(desktop, "a", now=stamp)["missing"]) == set(PROOF) - {checked}
        changes.extend(doctor.tick(tmp_path, now=stamp, dry_run=False)["changes"])
    assert [row["status"] for row in changes] == ["incomplete", "repeated_failure"]
    assert [row["evaluated_at"] for row in doctor.history(desktop, "a")] == [FIRST, SECOND]


@pytest.mark.parametrize("field", ["checkpoint", "evidence"])
def test_fresh_reference_breaks_failure_streak_but_alternation_cannot_repeat_escalation(
    desktop: sqlite3.Connection, tmp_path: Path, field: str,
) -> None:
    enable(tmp_path, '{"enabled":true,"interval_seconds":1}')
    changes = []
    for stamp, ref in [(FIRST, "A"), (SECOND, "A"), (DUE, "B"), (LATER, "B"), (NEXT, "A"), (STALE, "B")]:
        report = dict(REPORT, observation_id=stamp, observed_at=stamp, failure="same_fault")
        report[field] = ref if field == "checkpoint" else {"AC1": ref}
        doctor.observe(desktop, report, now=stamp)
        changes.extend((stamp, row["status"]) for row in doctor.tick(tmp_path, now=stamp, dry_run=False)["changes"])
    assert changes == [
        (FIRST, "incomplete"), (SECOND, "repeated_failure"),
        (DUE, "incomplete"), (LATER, "repeated_failure"),
    ]


def test_upgrade_seeds_seen_references_and_preserves_open_escalation(desktop, tmp_path):
    enable(tmp_path, '{"enabled":true,"interval_seconds":1}')
    one = dict(REPORT, failure="fault", checkpoint="one", evidence=PROOF)
    two = dict(REPORT, failure="fault", observation_id="r2", observed_at=SECOND)
    doctor.observe(desktop, one, now=FIRST)
    doctor.observe(desktop, two, now=SECOND)
    assert doctor.tick(tmp_path, now=SECOND, dry_run=False)["changes"][0]["status"] == "repeated_failure"
    before = doctor.history(desktop, "a")
    # Simulate a previous installation which had only reports and decisions.
    desktop.execute("DROP TABLE assignment_progress_refs")
    desktop.execute("DROP TABLE assignment_review_state")
    assert doctor.observe(desktop, two, now=SECOND)["duplicate"]
    resumed = dict(one, observed_at=DUE, observation_id="r3")
    assert doctor.observe(desktop, resumed, now=DUE)["progress_at"] == FIRST
    assert not doctor.tick(tmp_path, now=DUE, dry_run=False)["changes"]
    assert doctor.history(desktop, "a") == before
    assert doctor.observe(desktop, dict(resumed, observation_id="r4", checkpoint="two", observed_at=LATER),
                          now=LATER)["progress_at"] == LATER


def test_master_escalation_survives_offline_then_resets_after_a_clear_report(desktop, tmp_path):
    enable(tmp_path, '{"enabled":true,"interval_seconds":1,"stale_seconds":180}')
    def submit(stamp, **changes):
        report = dict(REPORT, observation_id=stamp, observed_at=stamp, **changes)
        doctor.observe(desktop, report, now=stamp)

    submit(FIRST, failure="fault")
    submit(SECOND, failure="fault")
    assert doctor.tick(tmp_path, now=SECOND, dry_run=False)["changes"][0]["status"] == "repeated_failure"
    assert doctor.tick(tmp_path, now=DUE, dry_run=False)["changes"][0]["status"] == "offline"
    submit(LATER, failure="fault")
    assert not doctor.tick(tmp_path, now=LATER, dry_run=False)["changes"]
    assert doctor.assess(desktop, "a", now=LATER)["status"] == "repeated_failure"
    submit(NEXT)
    submit(STALE, failure="new fault")
    later = "2026-12-30T12:16:00Z"
    submit(later, failure="new fault")
    barrier = Barrier(2, timeout=10)

    def supervise():
        barrier.wait()
        return doctor.tick(tmp_path, dry_run=False, now=later)["changes"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        outputs = [pool.submit(supervise) for _ in range(2)]
        assert [d["status"] for f in outputs for d in f.result()] == ["repeated_failure"]


def test_evidence_relabel_is_not_progress_but_new_references_in_a_mixed_batch_count(desktop):
    first = dict(REPORT, evidence={"tests": "abc"})
    doctor.observe(desktop, first, now=FIRST)
    second = dict(REPORT, evidence={"review": " abc "}, observed_at=SECOND, observation_id="r2")
    assert doctor.observe(desktop, second, now=SECOND)["progress_at"] == FIRST
    mixed = dict(REPORT, evidence={"tests": "abc", "review": "new"}, observed_at=DUE, observation_id="r3")
    assert doctor.observe(desktop, mixed, now=DUE)["progress_at"] == DUE
    assert doctor.observe(desktop, mixed, now=DUE)["duplicate"]


def test_legacy_false_progress_recomputed_before_first_write(desktop, tmp_path):
    enable(tmp_path, '{"enabled":true,"stale_seconds":180}')
    for stamp, fields in [(FIRST, {"checkpoint": "one"}), (SECOND, {}), (DUE, {"checkpoint": "one"})]:
        doctor.observe(desktop, dict(REPORT, observation_id=stamp, observed_at=stamp, **fields), now=stamp)
    desktop.execute("DROP TABLE assignment_progress_refs")
    desktop.execute("DROP TABLE assignment_review_state")
    desktop.execute("UPDATE assignment_reports SET body=json_set(body,'$.progress_at',?) WHERE observation_id=?",
                    (DUE, DUE))
    previous = desktop.execute("SELECT body FROM assignment_reports ORDER BY rowid").fetchall()
    with closing(db.connect_readonly(db.default_db_path(tmp_path))) as reader:
        assert doctor.assess(reader, "a", now=DUE, stale_seconds=180)["status"] == "stale"
    assert doctor.tick(tmp_path, dry_run=False, now=DUE)["changes"][0]["status"] == "stale"
    after = dict(REPORT, observed_at=LATER, observation_id="next")
    assert doctor.observe(desktop, after, now=LATER)["progress_at"] == FIRST
    assert desktop.execute("SELECT body FROM assignment_reports ORDER BY rowid LIMIT 3").fetchall() == previous


def test_legacy_alert_cannot_cover_a_later_second_failure(desktop, tmp_path):
    enable(tmp_path, '{"enabled":true,"interval_seconds":1}')
    for stamp in (FIRST, SECOND):
        doctor.observe(desktop, dict(REPORT, observation_id=stamp, observed_at=stamp, failure="old"), now=stamp)
    assert doctor.tick(tmp_path, now=DUE, dry_run=False)["changes"][0]["status"] == "repeated_failure"
    for stamp, extras in [("2026-12-30T12:03:00Z", {}), ("2026-12-30T12:04:00Z", {"failure": "new"}),
                          (LATER, {"failure": "new"})]:
        doctor.observe(desktop, dict(REPORT, observation_id=stamp, observed_at=stamp, **extras), now=LATER)
    desktop.execute("DROP TABLE assignment_progress_refs")
    desktop.execute("DROP TABLE assignment_review_state")
    assert doctor.tick(tmp_path, now=LATER, dry_run=False)["changes"][0]["status"] == "repeated_failure"
