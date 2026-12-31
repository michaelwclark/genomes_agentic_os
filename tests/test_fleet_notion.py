import json
from copy import deepcopy

import pytest

from genomes_agentic_os import fleet_notion as fn

NOW = "2026-12-31T01:20:00Z"
RAW = dict(work_id="AGE-999", version=1, assignment="Verify resume", stage="Testing",
           host="test-host", next_action="Verify the second attempt", heartbeat_at=NOW,
           tracker_url="https://linear.app/genomes/issue/AGE-999")
ROW = fn.clean(RAW)


class Store:
    database = "db"

    def __init__(self):
        self.live = None
        self.writes = 0
        self.mode = "healthy"

    def read(self, key):
        if self.mode == "offline":
            raise ConnectionError("credential")
        return self.live

    def write(self, page_id, row):
        assert page_id == ("page" if self.live else None)
        self.writes += 1
        if self.mode == "unknown":
            raise TimeoutError
        self.live = ("page", deepcopy(row))
        if self.mode == "lost_ack":
            raise TimeoutError
        if self.mode == "mismatch":
            self.live[1]["Host"] = "unexpected"


def push(db, directory, version=1, apply=True):
    return fn.publish(db, dict(ROW, Version=version), directory, apply=apply, now=NOW)


def test_outage_and_versioned_catch_up(tmp_path):
    db = Store()
    assert push(db, tmp_path, apply=False) == "create"
    assert not db.writes
    assert push(db, tmp_path) == "verified"
    db.mode = "offline"
    with pytest.raises(ConnectionError):
        push(db, tmp_path, 2)
    db.mode = "healthy"
    assert push(db, tmp_path, 3) == "verified"
    assert push(db, tmp_path, 2) == "superseded"
    assert push(db, tmp_path, 3) == "unchanged"
    assert db.writes == 2
    assert db.live[1]["Version"] == 3
    receipt = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert receipt["status"] == "verified" and receipt["version"] == 3


@pytest.mark.parametrize("initial", [False, True])
def test_lost_acknowledgement(tmp_path, initial):
    db = Store()
    if initial:
        push(db, tmp_path)
    db.mode = "lost_ack"
    assert push(db, tmp_path, 2) == "verified"
    db.mode = "healthy"
    assert push(db, tmp_path, 2) == "unchanged"
    assert db.writes == 1 + int(initial)


@pytest.mark.parametrize("mode,exception", [("mismatch", fn.Hold), ("unknown", fn.Hold)])
def test_no_blind_retry(tmp_path, mode, exception):
    db = Store()
    db.mode = mode
    with pytest.raises(exception):
        push(db, tmp_path)
    db.mode = "healthy"
    with pytest.raises(fn.Hold):
        push(db, tmp_path, 2)
    assert db.writes == 1


def test_equal_version_conflict(tmp_path):
    db = Store()
    db.live = ("page", dict(ROW, Host="third", **{"Last sync": NOW}))
    with pytest.raises(fn.Hold, match="version_conflict"):
        push(db, tmp_path)
    assert not db.writes


def test_writer_lock(tmp_path):
    with fn.exclusive(tmp_path), pytest.raises(BlockingIOError), fn.exclusive(tmp_path):
        pytest.fail("lock must not be shared")


@pytest.mark.parametrize("bad", [
    {"assignment": "api_key abc"}, {"stage": "Bearer private"}, {"host": "/Users/private"},
    {"pr_url": "https://github.com/owner/repo/pull/33?token=data"},
    {"tracker_url": "https://linear.app.attacker.org/foo/issue/A-1"},
    {"work_id": "bad/key"}, {"version": True}, {"version": 0},
    {"heartbeat_at": "2026-10-25"}, {"next_action": ""}, {"host": "a" * 241},
])
def test_reject_sensitive_or_invalid_data(bad):
    with pytest.raises(fn.Hold):
        fn.clean({**RAW, **bad})


def test_snapshot_bounds_and_allowlist(tmp_path):
    f = tmp_path / "snapshot"
    f.write_text(json.dumps({"schema": "fleet/v1", "items": [dict(RAW, private_notes="sensitive")]}))
    assert fn.snapshot(f) == [ROW]
    f.write_text(json.dumps({"schema": "fleet/v1", "items": [RAW, RAW]}))
    with pytest.raises(fn.Hold, match="duplicate_input"):
        fn.snapshot(f)
    f.write_bytes(b"x" * (fn.MAX_BYTES + 1))
    with pytest.raises(fn.Hold, match="too_large"):
        fn.snapshot(f)


def test_wrong_parent_and_duplicates(monkeypatch):
    class Bridge:
        def request(self, *args):
            return {"id": "1" * 32, "parent": {"type": "page_id", "id": "2" * 32},
                    "dataSourceIds": ["3" * 32]}
    monkeypatch.setattr(fn, "client_from_environment", Bridge)
    with pytest.raises(fn.Hold, match="wrong_destination"):
        fn.Notion("4" * 32, "1" * 32)
    dest = fn.Notion("2" * 32, "1" * 32)
    monkeypatch.setattr(fn.notion_api, "query_database", lambda *a: [{}, {}])
    with pytest.raises(fn.Hold, match="duplicate_destination"):
        dest.read("AGE-999")


def test_cli_preserves_source_and_masks_provider_errors(tmp_path, monkeypatch, capsys):
    path = tmp_path / "input.json"
    original = json.dumps({"schema": "fleet/v1", "items": [RAW]})
    path.write_text(original)
    args = ["--snapshot", str(path), "--receipts", str(tmp_path), "--parent", "p", "--database", "d"]
    db = Store()
    monkeypatch.setattr(fn, "Notion", lambda *a: db)
    db.mode = "offline"
    assert fn.main(args + ["--apply"]) == 2
    assert "credential" not in capsys.readouterr().out
    db.mode = "healthy"
    assert fn.main(args) == 0 and db.writes == 0
    assert fn.main(args + ["--apply"]) == 0 and db.writes == 1
    assert path.read_text() == original


def test_task_alias_stale_with_no_heartbeat(monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_FLEET_PROJECT", "example:app")
    stale = fn.clean(dict(RAW, work_id="example:app:age-999",
                          stale=True, heartbeat_at=None))
    assert stale["Work ID"] == "AGE-999"
    assert stale["Stage"] == "Stale · Testing"
    assert fn.properties(stale)["Heartbeat"] == {"date": None}


@pytest.mark.parametrize("bad", [
    {"work_id": "other:project:age-999"},
    {"tracker_url": "https://linear.app/genomes/issue/AGE-1"},
    {"pr_url": "https://github.com/other/repo/pull/1"},
    {"heartbeat_at": None},
])
def test_foreign_or_absent_data(bad):
    with pytest.raises(fn.Hold):
        fn.clean({**RAW, **bad})


def test_replacement_row_is_never_updated(tmp_path):
    db = Store()
    push(db, tmp_path)
    db.live = ("replaced", dict(db.live[1], Version=2))
    with pytest.raises(fn.Hold, match="identity_changed"):
        push(db, tmp_path, 3)
    assert db.writes == 1


@pytest.mark.parametrize("project,repo", [
    ("", ""), ("example:.*", "example/.*"), ("other:app", "example/app2"),
    ("example:app:third", "example/app?x"), ("example:app\n", "example/app\n"),
])
def test_untrusted_alias_and_link_fail_closed(monkeypatch, project, repo):
    monkeypatch.setenv("AGENTIC_OS_FLEET_PROJECT", project)
    monkeypatch.setenv("AGENTIC_OS_FLEET_REPOSITORY", repo)
    assert fn.clean(RAW)["Work ID"] == "AGE-999"
    with pytest.raises(fn.Hold, match="unapproved_project"):
        fn.clean(dict(RAW, work_id="example:app:age-999"))
    with pytest.raises(fn.Hold, match="unsafe_link"):
        fn.clean(dict(RAW, pr_url="https://github.com/example/app/pull/33"))


def test_exact_project_and_repository(monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_FLEET_PROJECT", "example:app")
    monkeypatch.setenv("AGENTIC_OS_FLEET_REPOSITORY", "example/app.io")
    url = "https://github.com/example/app.io/pull/33"
    clean = fn.clean(dict(RAW, work_id="example:app:age-999", pr_url=url))
    assert (clean["Work ID"], clean["PR"]) == ("AGE-999", url)
    for bad in (url.replace(".", "x", 2), url.replace("app.io", "appxio"), url + "?private=x"):
        with pytest.raises(fn.Hold, match="unsafe_link"):
            fn.clean(dict(RAW, pr_url=bad))


@pytest.mark.parametrize("project", ["example:bad-app", "bad.domain:app", "EXAMPLE:app"])
def test_registry_names_must_be_canonical(monkeypatch, project):
    monkeypatch.setenv("AGENTIC_OS_FLEET_PROJECT", project)
    with pytest.raises(fn.Hold, match="unapproved_project"):
        fn.clean(dict(RAW, work_id=project + ":age-999"))


def test_viewer_export_does_not_clear_rejected_links(tmp_path, monkeypatch):
    from genomes_agentic_os import fleet
    from genomes_agentic_os.fleet_dashboard import render

    url = "https://github.com/example/app/pull/33/"
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps({"schema": "fleet/v1", "captured_at": NOW,
                                "items": [dict(RAW, pr_url=url)]}))
    monkeypatch.delenv("AGENTIC_OS_FLEET_REPOSITORY", raising=False)
    export = fleet.read_snapshot(path)
    assert "pr_url" not in export["items"][0] and url not in json.dumps(export)
    held = tmp_path / "held.json"
    held.write_text(json.dumps(export))
    monkeypatch.setenv("AGENTIC_OS_FLEET_REPOSITORY", "example/app")
    with pytest.raises(fn.Hold, match="unsafe_link"):
        fn.clean(fleet.read_snapshot(held)["items"][0])
    trusted = fleet.read_snapshot(path)
    assert "#33" in render(trusted)
    assert fn.clean(trusted["items"][0])["PR"] == url.rstrip("/")


def test_direct_writer_omits_tracker_title_after_identity_check():
    original = RAW["tracker_url"]
    row = fn.clean(dict(RAW, tracker_url=original + "/private-title"))
    assert row["Tracker"] == original
    assert "private-title" not in json.dumps(fn.properties(row))
    with pytest.raises(fn.Hold, match="wrong_tracker"):
        fn.clean(dict(RAW, tracker_url=original.replace("999", "998") + "/private-title"))
