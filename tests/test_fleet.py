"""Public readback and failure boundaries for the offline personal fleet viewer."""

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from genomes_agentic_os import fleet
from genomes_agentic_os.fleet_dashboard import render

STAMP = "2026-12-30T16:00:00Z"
NOW = datetime(2026, 12, 30, 16, tzinfo=timezone.utc)
ITEM = {"work_id": "AGE-293", "version": 3}


def snapshot(path: Path, *items: dict) -> Path:
    """Write a synthetic, timestamped snapshot."""
    path.write_text(json.dumps({"schema": "fleet/v1", "captured_at": STAMP, "items": items}))
    return path


def invoke(*args: str) -> subprocess.CompletedProcess:
    """Exercise the user entry point, with no system configuration."""
    env = {"PYTHONPATH": str(Path(fleet.__file__).parents[1]),
           "AGENTIC_OS_FLEET_PROJECT": "example:app",
           "AGENTIC_OS_FLEET_REPOSITORY": "example/app"}
    return subprocess.run(
        [sys.executable, "-m", "genomes_agentic_os.fleet", *args],
        env=env, capture_output=True, text=True, timeout=10, check=False,
    )


def test_latest_per_id_lookup_and_no_task_mutation(tmp_path):
    path = snapshot(tmp_path / "status", ITEM, {**ITEM, "version": 1}, ITEM,
                    {**ITEM, "work_id": "AGE-999"})
    before = path.read_bytes()
    result = invoke("--snapshot", str(path), "--work-id", "AGE-293")
    assert result.returncode == 0
    assert json.loads(result.stdout)["items"] == [{**ITEM, "stale": True}]
    missing = invoke("--snapshot", str(path), "--work-id", "absent")
    assert missing.returncode == 2 and not missing.stdout
    assert before == path.read_bytes()


def test_conflict_is_not_order_dependent(tmp_path):
    with pytest.raises(ValueError, match="Conflicting"):
        fleet.read_snapshot(snapshot(tmp_path / "x", ITEM, {**ITEM, "host": "Different"}))


@pytest.mark.parametrize("stamp, stale", [
    (STAMP, False), ("2026-12-30T10:00:00-06:00", False), ("2026-12-30T15:15:00Z", True),
    ("2026-12-30T16:00:01Z", True), (None, True), ("malformed", True),
    ("2026-12-30T16:00:00", True),
])
def test_freshness_and_clock_skew(tmp_path, stamp, stale):
    row = {**ITEM, "heartbeat_at": stamp, "last_sync_at": STAMP}
    data = fleet.read_snapshot(snapshot(tmp_path / "x", row), now=NOW)
    assert data["items"][0]["stale"] is stale
    assert data["items"][0]["last_sync_at"] == STAMP


def test_missing_progress_overdue_host_and_lease_override(tmp_path):
    row = {**ITEM, "host": "Offline", "completed": 2, "heartbeat_at": STAMP, "stale": True}
    data = fleet.read_snapshot(snapshot(tmp_path / "x", row), now=NOW)
    html = render(data)
    assert "Offline" in html and "2 done · remaining unknown" in html and "<progress " not in html
    assert 'class="badge stale"' in html and "Assignment not reported" in html


def test_complete_card_and_escaped_labels(tmp_path):
    tracker = "https://linear.app/genomes/issue/AGE-293"
    pr = "https://github.com/example/app/pull/277"
    row = {
        **ITEM, "heartbeat_at": STAMP, "last_sync_at": STAMP, "host": "alpha", "agent": "Aster",
        "assignment": '<img onerror="bad()">', "stage": "Validation", "completed": 5, "total": 7,
        "worktree": "test-tree", "branch": "feature/age-293-view", "commit": "abcdef0",
        "artifacts": ["Demo", "Run summary"], "blocker": "Await review", "next_action": "Verify",
        "pr_url": pr, "tracker_url": tracker, "pr_state": "Open", "tracker_state": "In progress",
    }
    path = snapshot(tmp_path / "x", row)
    result = invoke("--snapshot", str(path), "--format", "html")
    assert result.returncode == 0
    html = result.stdout
    for expected in (tracker, pr, "test-tree", "feature/age-293-view", "abcdef0", "5 done · 2 left",
                     "Run summary", "Await review", "Verify", "In progress", "Open", "&lt;img"):
        assert expected in html
    assert "<img" not in html and "default-src 'none'" in html and "innerHTML" not in html


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "file:///etc/passwd", "https://linear.app.evil/issue/AGE-293",
    "https://linear.app/genomes/issue/AGE-999", "https://github.com/elsewhere/x/pull/2",
    "https://github.com/example/app/pull/277?auth=leak",
])
def test_no_unapproved_or_mismatched_urls(tmp_path, url):
    row = {**ITEM, "pr_url": url, "tracker_url": url, "tracker_id": "AGE-293"}
    output = fleet.read_snapshot(snapshot(tmp_path / "x", row))
    assert not any(k.endswith("_url") for k in output["items"][0])
    assert url not in render(output)


def test_private_content_and_unbounded_labels_do_not_cross_boundary(tmp_path):
    row = {
        **ITEM, "token": "canary-0", "assignment": "Bearer canary-1",
        "blocker": "/Users/canary-2/private-note", "next_action": "api_key=canary-3",
        "artifacts": ["~/canary-4", "Report"] + ["Evidence"] * 40,
        "worktree": "../canary-5", "log": {"text": "canary-6"},
        "stage": "x" * 130, "branch": "../canary-7", "agent": "canary-8@example.org",
    }
    data = fleet.read_snapshot(snapshot(tmp_path / "x", row))
    assert len(data["items"][0]["artifacts"]) <= 12
    assert "stage" not in data["items"][0]
    assert "canary" not in json.dumps(data) + render(data)


@pytest.mark.parametrize("version", [False, 0, -1, 1.5, "7", 2**53])
def test_invalid_version(tmp_path, version):
    with pytest.raises(ValueError):
        fleet.read_snapshot(snapshot(tmp_path / "x", {**ITEM, "version": version}))


def test_file_limits_and_nonregular_input(tmp_path):
    path = tmp_path / "bounded"
    with pytest.raises(ValueError):
        fleet.read_snapshot(snapshot(path, *([ITEM] * (fleet.MAX_ROWS + 1))))
    path.write_bytes(b"x" * (fleet.MAX_BYTES + 1))
    with pytest.raises(ValueError):
        fleet.read_snapshot(path)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(OSError):
        fleet.read_snapshot(link)
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(ValueError):
        fleet.read_snapshot(tmp_path / "pipe")


def test_hundred_rows_no_external_reads(tmp_path, monkeypatch):
    path = snapshot(tmp_path / "x", *[{**ITEM, "work_id": f"demo-{i}"} for i in range(100)])
    opened = []
    original = os.open

    def observe(*args):
        opened.append(args[0])
        return original(*args)

    monkeypatch.setattr(os, "open", observe)
    assert render(fleet.read_snapshot(path)).count("<article ") == 100
    assert opened == [path]


def test_task_adapter_omits_free_text_and_referenced_paths(tmp_path):
    task = {
        "schema": "development-task/v1", "ticket": "AGE-293",
        "canonical_work_id": "example:app:age-293", "state": "validating",
        "failure": {"detail": "canary-1"}, "lease": {"owner": "Aster", "until": STAMP},
        "worktree": {"name": "demo", "branch": "feature/demo", "path": "/Users/canary-2"},
        "receipts": [{"ref": "/private/canary-3"}], "title": "canary-4", "autodev_path": "/canary-5",
    }
    path = tmp_path / "task"
    path.write_text(json.dumps(task))
    result = invoke("--task", str(path), "--version", "4", "--host", "Local Mac",
                    "--assignment", "Test the fleet", "--next-action", "Review receipts")
    assert result.returncode == 0 and "canary" not in result.stdout
    row = json.loads(result.stdout)["items"][0]
    assert (row["version"], row["worktree"], row["host"], row["stale"]) == (4, "demo", "Local Mac", True)
    assert row["assignment"] == "Test the fleet" and row["next_action"] == "Review receipts"
    report = tmp_path / "reviewed.json"
    report.write_text(result.stdout)
    assert fleet.read_snapshot(report)["items"] == [row]
    assert row["agent"] == "Aster" and row["blocker"] == "Review task failure"
    task["canonical_work_id"] = "another:project:age-293"
    path.write_text(json.dumps(task))
    assert invoke("--task", str(path), "--version", "4").returncode == 2
    assert invoke("--task", str(path)).returncode == 2


def test_bad_input_reports_no_private_detail(tmp_path):
    path = tmp_path / "canary"
    path.write_text("canary: not JSON")
    result = invoke("--snapshot", str(path))
    assert result.returncode == 2
    assert "canary" not in result.stderr and not result.stdout


def test_only_canonical_tracker_url_survives_and_task_prefix_is_allowed(tmp_path):
    row = {**ITEM, "work_id": "task-12345678", "tracker_url": "https://linear.app/genomes/issue/AGE-293/internal-title"}
    data = fleet.read_snapshot(snapshot(tmp_path / "x", row))
    assert data["items"][0]["tracker_url"] == "https://linear.app/genomes/issue/AGE-293"
    assert data["items"][0]["work_id"] == "task-12345678"
