"""Verify exact finalizer output, even when a worker supplies a fresh hash."""

from datetime import datetime, timedelta
import hashlib
from pathlib import Path

import pytest
import yaml

from genomes_agentic_os.assignment_closeout import validate_closeout
from genomes_agentic_os.conversation_logging import session_key
from genomes_agentic_os.thread_closeout import close_thread


THREAD = "worker/A"
SINCE = "2025-01-01T00:00:00Z"
NOW = "2099-01-01T00:00:00Z"


def _receipt(tmp_path: Path, **kwargs) -> Path:
    result = close_thread(tmp_path, cwd=tmp_path, thread_id=THREAD, skip_notion=True, **kwargs)
    return Path(result["files"]["thread_closeout"])


def _ref(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _verify(path: Path, *, thread=THREAD, ref=None, since=SINCE, now=NOW) -> None:
    validate_closeout(path, thread=thread, expected_ref=ref or _ref(path), since=since, now=now)


@pytest.mark.parametrize("mode", ["artifact-closeout", "implementation-closeout", "cleanup"])
def test_finalizer_accepts_exact_receipt_with_inclusive_utc_bounds(tmp_path, mode):
    path = _receipt(tmp_path, mode=mode)
    info = yaml.safe_load(path.read_bytes())["thread"]
    assert info["source_session_key"] == session_key(THREAD)
    assert info["id"] != THREAD
    _verify(path, since=info["finished_at"], now=info["finished_at"].replace("Z", "+00:00"))


@pytest.mark.parametrize("mode", ["status-only", "noop", "archive"])
def test_non_attesting_modes_rejected_even_with_matching_digest(tmp_path, mode):
    path = _receipt(tmp_path, mode=mode)
    with pytest.raises(ValueError, match="mode"):
        _verify(path)


def test_blocked_then_finalized_cannot_reuse_old_attestation(tmp_path):
    path = _receipt(tmp_path, next_action="Private task details")
    previous_digest = _ref(path)
    with pytest.raises(ValueError, match="unresolved"):
        _verify(path)
    assert _receipt(tmp_path) == path
    with pytest.raises(ValueError, match="digest"):
        _verify(path, ref=previous_digest)
    _verify(path)
    approved = _ref(path)
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="digest"):
        _verify(path, ref=approved)


def test_reject_other_thread_and_other_attempt(tmp_path):
    path = _receipt(tmp_path)
    with pytest.raises(ValueError, match="thread"):
        _verify(path, thread="worker_A")
    end = datetime.fromisoformat(yaml.safe_load(path.read_bytes())["thread"]["finished_at"].replace("Z", "+00:00"))
    delta = timedelta(microseconds=1)
    with pytest.raises(ValueError, match="timing"):
        _verify(path, since=(end + delta).isoformat())
    with pytest.raises(ValueError, match="timing"):
        _verify(path, now=(end - delta).isoformat())


@pytest.mark.parametrize(("section", "key", "value"), [
    ("closeout", "blockers", ["pending"]),
    ("closeout", "receipts", []),
    ("thread", "id", None),
    ("closeout", "next_action", "pending"),
    ("thread", "closeout_mode", ["implementation-closeout"]),
    ("thread", "source_session_key", None),
    ("thread", "started_at", NOW),
    ("thread", "started_at", "2025-01-01T00:00:00"),
    ("thread", "finished_at", "2025-01-01T00:00:00-05:00"),
    ("thread", "finished_at", "2025-02-30T00:00:00Z"),
])
def test_reject_invalid_fields_even_with_updated_digest(tmp_path, section, key, value):
    path = _receipt(tmp_path)
    data = yaml.safe_load(path.read_bytes())
    data[section][key] = value
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError):
        _verify(path)


@pytest.mark.parametrize("raw", [
    b"secret: [",
    b"secret: !!python/object/apply:os.getcwd []",
    b"secret: !!timestamp invalid",
    b"secret: &a [*a]",
    b"secret: " + b"[" * 20 + b"]" * 20,
    b"secret: 1\nsecret: 2",
    b"secret: \xff",
    b"# secret" + b"x" * 65536,
])
def test_malformed_or_oversize_documents_never_echo_input(tmp_path, raw):
    path = tmp_path / "secret.yml"
    path.write_bytes(raw)
    with pytest.raises(ValueError) as error:
        _verify(path)
    assert "secret" not in str(error.value)


def test_symlink_and_missing_file_never_echo_paths(tmp_path):
    path = _receipt(tmp_path)
    link = tmp_path / "private-name"
    for exists in (False, True):
        if exists:
            link.symlink_to(path)
        with pytest.raises(ValueError) as error:
            _verify(link, ref=_ref(path))
        assert "private-name" not in str(error.value)
