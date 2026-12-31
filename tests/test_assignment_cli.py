"""The normal entry points exercise the same state as the supervisor."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
import json
import sys
from contextlib import closing

import pytest

from genomes_agentic_os import assignment_doctor, supervisor
from genomes_agentic_os.cli import main
from genomes_agentic_os.thread_closeout import close_thread
from genomes_agentic_os.state import db, work_items


@pytest.fixture
def active(tmp_path):
    with closing(db.connect(db.default_db_path(tmp_path))) as conn:
        work_items.upsert(conn, item_id="work", title="Check", state="building")
    return tmp_path


def test_worker_coordinator_and_supervisor(active, monkeypatch, capsys):
    args = ["doctor", "--root", str(active), "assignment"]

    def execute(action, payload=None, *extra):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert main([*args, action, *([] if payload else ["a"]), *extra]) == 0
        out = capsys.readouterr().out
        assert "private request" not in out
        return json.loads(out)

    binding = dict(assignment_id="a", host="local", thread="t1", provider="desktop", attempt=1, revision=1)
    payload = dict(**binding, coordinator="master", authority="observe", original_request="private request",
                   objective="Verify", work_item_id="work", acceptance_criteria={"AC1": "Works"})
    assert execute("register", payload)["revision"] == 1
    result = close_thread(active, thread_id="t1", cwd=active, skip_notion=True)
    path = Path(result["files"]["thread_closeout"])
    digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    evidence = {"AC1": "demo", "tests": "test-report", "closeout": digest}
    report = dict(**binding, observation_id="a1", observed_at=assignment_doctor.utc_now(), step="check", completed=True,
                  next_action="review", evidence=evidence)
    assert execute("observe", report)["accepted"]
    assert execute("review")["status"] == "incomplete"
    brief = active / "brief.json"
    assert main([*args, "brief", "a", "--output", str(brief)]) == 0
    assert brief.stat().st_mode & 0o777 == 0o600
    assert json.loads(brief.read_text())["decision"]["status"] == "incomplete"
    assert main([*args, "brief", "a", "--output", str(brief)]) == 2
    capsys.readouterr()
    approval = dict(**binding, coordinator="master", observation_id="a1", evidence=evidence)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(approval)))
    assert main([*args, "verify"]) == 2
    assert execute("review")["status"] == "incomplete"
    execute("verify", approval, "--closeout", str(path))
    assert execute("review")["status"] == "ready_for_master"
    assert assignment_doctor.tick(active)["status"] == "disabled"
    config = active / "config" / "agentic-doctor.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text('{"enabled": true}')
    # No external dispatch. The surrounding tick's unrelated steps use test doubles.
    for name in ("heartbeat_list", "schedule_run_due", "run_due_watch_sources", "process_due",
                 "_dispatch_run_queue", "backup_state_database", "runtime_doctor"):
        monkeypatch.setattr(supervisor, name, lambda *args, **kwargs: {"ok": True})
    monkeypatch.setattr(supervisor, "runtime_priority_dispatch_refs", lambda *a: [])
    preview = supervisor.supervise_tick(active)
    assert any(s["step"] == "assignment_doctor" for s in preview["steps"])
    assert execute("history")["decisions"] == []
    applied = supervisor.supervise_tick(active, dry_run=False)
    assert applied["ok"]
    assert execute("history")["decisions"][0]["status"] == "ready_for_master"
    config.write_text("{")
    invalid = supervisor.supervise_tick(active, dry_run=False)
    assert invalid["ok"]
    assert any(s["step"] == "assignment_doctor" and not s["ok"] for s in invalid["steps"])
    config.write_text('{"enabled":false}')
    revision = execute("revise", {"assignment_id": "a", "coordinator": "master", "expected_revision": 1,
                                  "changes": {"thread": "t2", "host": "elsewhere"}})
    assert revision["revision"] == revision["attempt"] == 2
    assert execute("review")["status"] == "waiting"
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(report)))
    assert main([*args, "observe"]) == 2


def test_absent_database_and_invalid_inputs(tmp_path, capsys, monkeypatch):
    args = ["doctor", "--root", str(tmp_path), "assignment"]
    assert main([*args, "review", "a"]) == 2
    assert not db.default_db_path(tmp_path).exists()
    for raw in ("private request", "[]", "x" * 66000):
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        assert main([*args, "register"]) == 2
        assert "private request" not in capsys.readouterr().err


def test_malformed_timestamp_is_private(active, monkeypatch, capsys):
    payload = {"observed_at": "private worker message", "observation_id": "a1", "step": "test", "next_action": "qa"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert main(["doctor", "--root", str(active), "assignment", "observe"]) == 2
    assert "private worker message" not in capsys.readouterr().err


@pytest.mark.parametrize("use_file", [False, True])
def test_request_limit_is_utf8_bytes_and_nesting_is_bounded(active, monkeypatch, capsys, use_file):
    args = ["doctor", "--root", str(active), "assignment", "register"]
    request = active / "request.json"
    if use_file:
        args.extend(["--input", str(request)])
    for raw, reason in ((json.dumps({"objective": "漢" * 22000}, ensure_ascii=False), "64 KiB"),
                        ("[" * 2000 + "]" * 2000, "invalid request")):
        if use_file:
            request.write_text(raw, encoding="utf-8")
        else:
            monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        assert main(args) == 2
        error = capsys.readouterr().err
        assert reason in error
        assert "漢" not in error
