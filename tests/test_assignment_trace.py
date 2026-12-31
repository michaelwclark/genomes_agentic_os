"""Exercise the real Stop hook with a disposable home and loopback MCP receiver."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Event, Thread
import time

import pytest


HOOK = Path(__file__).resolve().parents[1] / "harness/hooks/harness-emit-trace.sh"
STOP = '{"hookSpecificOutput":{"hookEventName":"Stop","additionalContext":""}}\n'
SECRET = "never-log-this-response"
OK = {"content": [{"type": "text", "text": "ok"}]}
pytestmark = pytest.mark.skipif(
    any(shutil.which(command) is None for command in ("bash", "curl", "jq")),
    reason="the shell trace emitter requires bash, curl and jq",
)


def rpc(**fields):
    return json.dumps({"jsonrpc": "2.0", "id": 1, **fields}).encode().ljust(128)


def run_hook(home, body, *, status=200, delay=False, truncated=False):
    requests = []
    release = Event()

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            requests.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            if delay:
                release.wait(timeout=10)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body) + int(truncated)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        env = {
            "HOME": str(home),
            "TMPDIR": str(home),
            "PATH": os.environ["PATH"],
            "GENOMES_BRAIN_MCP_URL": f"http://127.0.0.1:{server.server_port}/mcp",
            "NO_PROXY": "*",
        }
        try:
            # The background sender must not keep either output pipe open.
            result = subprocess.run(
                ["bash", str(HOOK), "codex"], env=env, cwd=home,
                input=json.dumps({"session_id": "synthetic", "cwd": str(home)}),
                capture_output=True, text=True, timeout=4, check=True,
            )
            release.set()
            assert result.stdout == STOP
            assert result.stderr == ""
            log = home / ".local/state/harness/emit-trace.log"
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                text = log.read_text() if log.exists() else ""
                rows = [line for line in text.splitlines() if "async_status=" in line]
                if rows:
                    break
                time.sleep(0.02)
            assert len(rows) == 1
            assert SECRET not in text and str(home) not in text
            assert f"async_status={status} resp_bytes={len(body)}" in rows[0]
            assert len(requests) == 1
            path, request = requests[0]
            assert path == "/mcp" and request["id"] == 1 and request["method"] == "tools/call"
            assert request["params"]["name"] == "memory_write"
            assert request["params"]["arguments"]["kindHint"] == "AGENT_TRACE"
            return rows[0].split()
        finally:
            release.set()
            server.shutdown()
            worker.join(timeout=2)


@pytest.mark.parametrize(("body", "expected"), [
    (rpc(result=OK), "acknowledged"),
    (rpc(result={"isError": False, **OK}), "acknowledged"),
    (rpc(result={"content": [], "structuredContent": {"ok": True}}), "acknowledged"),
    (rpc(result={"structuredContent": {"success": False}, **OK}), "tool_error"),
    (rpc(result={"content": [{"type": "text", "text": "ok\nfailed"}]}), "ambiguous"),
    (rpc(result={"error": SECRET, **OK}), "tool_error"),
    (rpc(error={"code": -32603, "message": SECRET}), "rpc_error"),
    (rpc(result={"isError": True, "content": []}), "tool_error"),
    (rpc(result={"isError": True, **OK}), "tool_error"),
    (rpc(result={"isError": False, "content": []}), "ambiguous"),
    (rpc(result={"content": [{"type": "text", "text": SECRET}]}), "ambiguous"),
    (rpc(id=2, result=OK), "ambiguous"),
    (rpc(result=OK, error={"code": -32603, "message": SECRET}), "malformed"),
    (rpc(result={"isError": "false", **OK}), "malformed"),
    (rpc(result={"content": "ok"}), "malformed"),
    (rpc(result=None), "malformed"),
    (rpc(jsonrpc="1.0", result=OK), "malformed"),
    (b"", "malformed"),
    (b"invalid " + SECRET.encode(), "malformed"),
    (rpc(result=OK) + rpc(result=OK), "malformed"),
])
def test_response_classification(tmp_path, body, expected):
    assert "application_status=" + expected in run_hook(tmp_path, body)


def test_http_failure_cannot_acknowledge_a_success_body(tmp_path):
    assert "application_status=http_error" in run_hook(tmp_path, rpc(result=OK), status=503)


def test_truncated_transfer_cannot_acknowledge_a_success_body(tmp_path):
    assert "application_status=transport_error" in run_hook(tmp_path, rpc(result=OK), truncated=True)


def test_hook_exits_while_response_is_outstanding(tmp_path):
    assert "application_status=acknowledged" in run_hook(tmp_path, rpc(result=OK), delay=True)


def test_large_body_does_not_authorize_an_acknowledgement(tmp_path):
    assert "application_status=ambiguous" in run_hook(tmp_path, rpc(result=OK).ljust(65537))


def test_missing_encoder_never_claims_dispatch(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    for command in ("hostname", "date", "mkdir", "cat"):
        (tools / command).symlink_to(shutil.which(command))
    result = subprocess.run(
        [shutil.which("bash"), str(HOOK), "codex"],
        env={"HOME": str(tmp_path), "PATH": str(tools), "GENOMES_BRAIN_MCP_URL": "http://127.0.0.1:0/mcp"},
        input="{}", text=True, capture_output=True, timeout=4, check=True,
    )
    assert result.stdout == STOP and result.stderr == ""
    log = (tmp_path / ".local/state/harness/emit-trace.log").read_text()
    assert "async_status=jq_error resp_bytes=0 application_status=not_sent" in log
    assert "dispatched" not in log
