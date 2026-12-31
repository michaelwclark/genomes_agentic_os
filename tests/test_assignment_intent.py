"""Assignment registration, optimistic steering and persistence contracts."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from genomes_agentic_os import assignment_intent as intent
from genomes_agentic_os.state import db, work_items


START = "2026-12-30T21:43:00Z"
LATER = "2026-12-30T22:03:00Z"


@pytest.fixture
def registry(tmp_path):
    path = tmp_path / "state.db"
    with closing(db.connect(path)) as conn:
        work_items.upsert(conn, item_id="task", title="Exercise assignment supervision", state="ready")
    return path


@pytest.fixture
def conn(registry):
    with closing(db.connect(registry)) as connection:
        yield connection


@pytest.fixture
def payload():
    return dict(
        assignment_id="a", work_item_id="task", coordinator="master", authority="observe",
        original_request="  Preserve this verbatim.\n", objective="Check evidence",
        acceptance_criteria={"AC1": "Show both sessions"}, constraints=["Keep local"],
        non_goals=["Archive"], thread="manual", host="one", provider="desktop",
    )


def test_empty_and_initialized_readonly_databases(registry, conn, payload):
    before = work_items.get(conn, "task")
    with closing(db.connect_readonly(registry)) as reader:
        assert intent.get(reader, "a") is None
        assert intent.history(reader, "a") == intent.list_current(reader) == []
        assert not reader.execute("SELECT name FROM sqlite_master WHERE name LIKE 'assignment_%'").fetchall()
        value = intent.register(conn, {**payload, "run_id": "reserved"}, now=START)
        assert value == {**payload, "started_at": START, "attempt": 1, "revision": 1,
                         "run_id": "reserved", "obligations": ["tests", "closeout"]}
        assert intent.list_current(reader) == [value]
        assert intent.history(reader, "a") == [value]
        assert intent.get(reader, "a") == value
        assert reader.execute("SELECT COUNT(*) FROM run_queue").fetchone()[0] == 0
        assert work_items.get(reader, "task") == before


def test_parent_chain_and_independent_assignments_on_one_thread(conn, payload):
    a = intent.register(conn, payload, now=START)
    b = intent.register(conn, dict(payload, assignment_id="b", parent_assignment_id="a"), now=START)
    c = intent.register(conn, dict(payload, assignment_id="c", parent_assignment_id="b"), now=START)
    assert intent.list_current(conn) == [a, b, c]


def test_steering_preserves_original_and_does_not_restart_attempt(conn, payload):
    payload.update(original_intent_ref="ORIGINAL_INTENT.md", original_intent_revision="v1")
    first = intent.register(conn, payload, now=START)
    changes = dict(objective="Collect verification", acceptance_criteria={"AC2": "Reproduce"},
                   obligations=["review", "monitoring"], original_intent_ref="ORIGINAL_INTENT.md",
                   original_intent_revision="v2")
    second = intent.revise(conn, "a", changes, coordinator="master", expected_revision=1, now=LATER)
    assert second == {**first, **changes, "revision": 2,
                      "obligations": ["review", "monitoring", "tests", "closeout"]}
    assert intent.register(conn, payload, now=LATER) == second
    with pytest.raises(ValueError, match="already registered"):
        intent.register(conn, dict(payload, objective="Replace the task"), now=LATER)
    assert intent.history(conn, "a") == [first, second]
    assert intent.list_current(conn) == [second]


@pytest.mark.parametrize("changes", [
    {"host": "two"}, {"thread": "continued"}, {"provider": "other"}, {"run_id": "new"},
    {"host": "two", "thread": "continued", "attempt": 2}, {"attempt": 2},
])
def test_continuation_records_new_start_once(conn, payload, changes):
    old = intent.register(conn, payload, now=START)
    new = intent.revise(conn, "a", changes, coordinator="master", expected_revision=1, now=LATER)
    assert new == {**old, **changes, "revision": 2, "attempt": 2, "started_at": LATER}
    assert intent.history(conn, "a") == [old, new]


@pytest.mark.parametrize("invalid", [
    {"work_item_id": "unknown"}, {"parent_assignment_id": "a"}, {"parent_assignment_id": "missing"},
    {"acceptance_criteria": {}}, {"acceptance_criteria": {"AC": ""}}, {"acceptance_criteria": {"tests": "x"}},
    {"original_request": None}, {"coordinator": ""}, {"thread": False}, {"authority": []},
    {"original_intent_ref": "ORIGINAL_INTENT.md"}, {"original_intent_revision": 1},
    {"revision": 2}, {"attempt": True}, {"attempt": 0}, {"run_id": "  "}, {"unknown": "field"},
    {"constraints": "no"}, {"non_goals": [None]}, {"obligations": "x"}, {"started_at": LATER},
    {"started_at": "2026-12-30T21:42:59"}, {"started_at": "2026-12-30T21:43:00+01:00"},
])
def test_invalid_registration_leaves_existing_database_untouched(conn, payload, invalid):
    with pytest.raises(ValueError):
        intent.register(conn, {**payload, **invalid}, now=START)
    assert not conn.in_transaction
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'assignment_%'").fetchall()


@pytest.mark.parametrize("changes", [
    {}, {"objective": "Check evidence"}, {"coordinator": "worker"}, {"started_at": LATER},
    {"authority": "archive"}, {"original_request": "Rewrite"}, {"parent_assignment_id": "b"},
    {"attempt": 3}, {"attempt": 2.0}, {"host": "new", "attempt": 1}, {"work_item_id": "other"},
    {"original_intent_revision": "v2"}, {"obligations": ["AC1"]},
])
def test_invalid_edit_is_atomic(conn, payload, changes):
    first = intent.register(conn, payload, now=START)
    with pytest.raises(ValueError):
        intent.revise(conn, "a", changes, coordinator="master", expected_revision=1, now=LATER)
    assert intent.history(conn, "a") == [first]


def test_only_matching_coordinator_can_approve(conn, payload):
    intent.register(conn, payload, now=START)
    with pytest.raises(ValueError, match="coordinator"):
        intent.revise(conn, "a", {"host": "two"}, coordinator="worker", expected_revision=1, now=LATER)
    assert intent.get(conn, "a")["revision"] == 1


def test_rejects_backdated_continuation_even_after_steering(conn, payload):
    first = intent.register(conn, payload, now=START)
    revised = intent.revise(conn, "a", {"objective": "Inspect"}, coordinator="master",
                            expected_revision=1, now=LATER)
    with pytest.raises(ValueError, match="predates"):
        intent.revise(conn, "a", {"host": "two"}, coordinator="master", expected_revision=2, now=START)
    assert intent.history(conn, "a") == [first, revised]


def test_unknown_assignment_cannot_be_revised(conn):
    with pytest.raises(ValueError, match="unknown assignment_id"):
        intent.revise(conn, "unknown", {"host": "two"}, coordinator="master", expected_revision=1, now=START)
    assert intent.list_current(conn) == []


def test_two_hosts_register_then_race_one_revision(registry, conn, payload):
    barrier = Barrier(2)

    def submit(host):
        with closing(db.connect(registry)) as writer:
            barrier.wait(timeout=5)
            assert intent.register(writer, payload, now=START)["revision"] == 1
            barrier.wait(timeout=5)
            try:
                return intent.revise(writer, "a", {"host": host}, coordinator="master",
                                     expected_revision=1, now=LATER)["host"]
            except ValueError as exc:
                assert "stale" in str(exc)
                return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ["two", "three"]))
    assert sorted(results) == sorted(["stale", intent.get(conn, "a")["host"]])
    assert [record["revision"] for record in intent.history(conn, "a")] == [1, 2]


@pytest.mark.parametrize("invalid", ["secret text", "file/path", "line\nbreak", "é", "A" * 129])
@pytest.mark.parametrize("field", ["assignment_id", "acceptance_criteria", "obligations"])
def test_only_opaque_codes_are_exposed(conn, payload, invalid, field):
    payload[field] = {"assignment_id": invalid, "acceptance_criteria": {invalid: "test"},
                      "obligations": [invalid]}[field]
    with pytest.raises(ValueError, match="non-secret code") as error:
        intent.register(conn, payload, now=START)
    assert invalid not in str(error.value)
    assert intent.list_current(conn) == []


def test_maximum_length_codes_and_safe_revision(conn, payload):
    code = "AZ09:._-" + "a" * 120
    first = intent.register(conn, dict(payload, assignment_id=code, obligations=["test:1.2_x-y"]), now=START)
    with pytest.raises(ValueError, match="non-secret code"):
        intent.revise(conn, code, {"acceptance_criteria": {"private content": "text"}},
                      coordinator="master", expected_revision=1, now=LATER)
    assert intent.get(conn, code) == first
