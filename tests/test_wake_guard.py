from concurrent.futures import ThreadPoolExecutor
import json
import sys

import pytest
import yaml

from genomes_agentic_os import runtime_ops, wake_guard
from genomes_agentic_os.cli import main


POLICY = {"lane": "build", "model": "fixture"}
USAGE = {"cached": 100, "uncached": 10, "output": 3, "tools": 2, "responses": 1}
SUCCESS = {"ok": True, "stdout": json.dumps({"monitor_usage": USAGE})}


def emit(root, kind="review", head="a", delta="change", **extra):
    path = root / "state/monitor-inputs/build.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(kind=kind, head=head, delta=delta, **extra)))
    return wake_guard.decide(root, POLICY, preview=True)["fingerprint"]


def test_idle_and_action(tmp_path):
    decide = wake_guard.decide
    assert decide(tmp_path, POLICY)["reason"] == "invalid-monitor-state"
    emit(tmp_path, "waiting")
    assert decide(tmp_path, POLICY)["retry_seconds"] == 1800
    emit(tmp_path, "heartbeat")
    assert decide(tmp_path, POLICY)["reason"] == "heartbeat"
    emit(tmp_path, "fix", available=False)
    assert decide(tmp_path, POLICY)["reason"] == "hold"
    key = emit(tmp_path, "fix")
    assert decide(tmp_path, POLICY)["reason"] == "ready"
    assert decide(tmp_path, POLICY)["reason"] == "pending"
    emit(tmp_path, "fix", delta="local")
    assert decide(tmp_path, POLICY, dispatch=key)["reason"] == "superseded"
    assert decide(tmp_path, POLICY)["reason"] == "ready"
    assert decide(tmp_path, dict(POLICY, limits={"context_bytes": 10}))["reason"] == "invalid-monitor-state"


def test_racing_owners_and_replay(tmp_path):
    key = emit(tmp_path)
    assert not wake_guard.report(tmp_path)
    with ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(lambda _: wake_guard.decide(tmp_path, POLICY, dispatch=key), range(2)))
    assert sorted(c["reason"] for c in claims) == ["owned", "start"]
    wake_guard.finish(tmp_path, next(c for c in claims if "owner" in c), SUCCESS)
    assert wake_guard.decide(tmp_path, POLICY)["reason"] == "duplicate"
    emit(tmp_path, head="b")
    assert wake_guard.decide(tmp_path, POLICY)["reason"] == "ready"
    emit(tmp_path)
    assert wake_guard.decide(tmp_path, POLICY)["reason"] == "duplicate"


@pytest.mark.parametrize("metric", ["wakes", *USAGE])
def test_cap_and_recovery(tmp_path, metric, monkeypatch):
    now = wake_guard.time.time()
    key = emit(tmp_path)
    policy = dict(POLICY, limits={metric: 1})
    wake_guard.finish(tmp_path, wake_guard.decide(tmp_path, policy, dispatch=key), SUCCESS)
    emit(tmp_path, "resume")
    assert wake_guard.decide(tmp_path, policy)["reason"] == "limit"
    monkeypatch.setattr(wake_guard.time, "time", lambda: now + 3601)
    assert wake_guard.decide(tmp_path, policy)["reason"] == "ready"


def test_unknown_usage_and_override(tmp_path):
    key = emit(tmp_path)
    claim = wake_guard.decide(tmp_path, POLICY, dispatch=key)
    wake_guard.finish(tmp_path, claim, {"ok": False})
    assert wake_guard.decide(tmp_path, POLICY)["reason"] == "circuit-open"
    policy = dict(POLICY, override={"reason": "verified clean", "fingerprint": key, "id": "once"})
    emit(tmp_path, approved=False)
    assert wake_guard.decide(tmp_path, policy, dispatch=key)["reason"] == "hold"
    emit(tmp_path)
    claim = wake_guard.decide(tmp_path, policy, dispatch=key)
    assert claim["reason"] == "override"
    wake_guard.finish(tmp_path, claim, SUCCESS)
    assert wake_guard.decide(tmp_path, policy, dispatch=key)["reason"] == "duplicate"


def test_failure_breaker_and_orphan(tmp_path, monkeypatch):
    key = emit(tmp_path)
    now = wake_guard.time.time()
    policy = dict(POLICY, limits={"failures": 1})
    claim = wake_guard.decide(tmp_path, policy, dispatch=key)
    monkeypatch.setattr(wake_guard.time, "time", lambda: now + 61)
    assert wake_guard.decide(tmp_path, policy)["reason"] == "uncertain"
    wake_guard.finish(tmp_path, claim, dict(SUCCESS, ok=False))
    assert wake_guard.decide(tmp_path, policy)["reason"] == "circuit-open"
    monkeypatch.setattr(wake_guard.time, "time", lambda: now + 1862)
    assert wake_guard.decide(tmp_path, policy)["reason"] == "ready"


@pytest.mark.parametrize("fabric", [False, True])
def test_schedule_and_worker_cli(tmp_path, capsys, fabric):
    root = tmp_path / "os"
    assert main(["init", "--target", str(root)]) == 0
    assert main(["runtime", "init", "--root", str(root)]) == 0
    capsys.readouterr()
    if fabric:
        from genomes_agentic_os.runtime_backend import apply_queue_mode
        apply_queue_mode(root, "execution_fabric", dry_run=False)
    path = root / runtime_ops.RUNTIME_REGISTRY
    registry = yaml.safe_load(path.read_text())
    adapter = root / "adapter.py"
    adapter.write_text("import sys,json\nassert json.loads(sys.argv[4])['tools'] == 32\nassert sys.argv[1] == '--monitor-fingerprint'\n"
                       "open('calls', 'a').write(sys.argv[2])\n" + f"print({SUCCESS['stdout']!r})\n")
    schedule = dict(id="monitor", enabled=True, cadence="every_5_minutes", timezone="UTC",
                    execution_target="script", command=f'"{sys.executable}" adapter.py',
                    interim_timeout_sec=10, wake_guard=POLICY)
    registry["schedules"] = [schedule]

    def run(*args):
        assert main([*args, "--root", str(root)]) == 0
        return yaml.safe_load(capsys.readouterr().out)

    path.write_text(yaml.safe_dump(registry))
    emit(root, "waiting")
    assert run("schedule", "run-due", "--apply")["skipped"][0]["retry_seconds"] == 1800
    assert run("schedule", "run-due", "--apply")["skipped"][0]["reason"] == "not due"
    key = emit(root, "fix")
    assert run("schedule", "run-due")["queued"][0]["monitor_fingerprint"] == key
    assert [r["outcome"] for r in wake_guard.report(root)] == ["waiting"]
    item = run("schedule", "run-due", "--apply")["queued"][0]
    assert not runtime_ops._run_queue_command(root, dict(item, monitor_host="foreign"), timeout_seconds=10)["ok"]
    emit(root, "fix", available=False)
    assert runtime_ops._run_queue_command(root, item, timeout_seconds=10)["monitor_skip"] == "hold"
    assert not (root / "calls").exists()
    emit(root, "fix")
    assert run("runtime", "run-next", "--item-id", item["id"], "--apply")["status"] == "done"
    assert (root / "calls").read_text() == key
    path.write_text(yaml.safe_dump(registry))
    assert run("schedule", "run-due", "--apply")["skipped"][0]["reason"] == "duplicate"
    rows = run("schedule", "wake-report")
    done = next(r for r in rows if r["outcome"] == "done")
    assert done["cached"] == 100 and done["uncached"] == 10 and done["measured"] == 1


def test_packaged_claude_monitor(tmp_path, monkeypatch, capsys):
    """Drive the actual installed adapter with an offline provider executable."""
    from pathlib import Path
    import subprocess

    root = tmp_path / "os"
    assert main(["init", "--target", str(root)]) == 0
    assert main(["runtime", "init", "--root", str(root)]) == 0
    capsys.readouterr()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(wake_guard.__file__).resolve().parents[1]))
    monkeypatch.delenv("AGENTIC_HARNESS_FORCE", raising=False)
    fake = tmp_path / ".local/bin/claude"
    fake.parent.mkdir(parents=True)
    fake.write_text(f"#!{sys.executable}\n" + """
import json, pathlib, sys
args = sys.argv
assert args[args.index('--max-turns') + 1] == '1'
assert args[args.index('--tools') + 1] == ''
assert '--strict-mcp-config' in args and '--disable-slash-commands' in args
assert '--no-session-persistence' in args
prompt = sys.stdin.read()
assert 'change' in prompt and 'not-for-provider' not in prompt
with pathlib.Path('calls').open('a') as log:
    log.write('x')
print(json.dumps(dict(subtype='success', is_error=False, result='private suggestion', num_turns=1,
    usage=dict(input_tokens=7, cache_creation_input_tokens=3, cache_read_input_tokens=90, output_tokens=4))))
""")
    fake.chmod(0o700)
    key = emit(root, unrelated="not-for-provider")
    argv = [sys.executable, "harness/bin/agentic-harness-run", "--harness", "claude",
            "--model", "fixture", "--monitor-lane", "build"]
    assert json.loads(subprocess.check_output(argv, cwd=root))["preview"]
    assert not (root / "calls").exists()
    registry_path = root / runtime_ops.RUNTIME_REGISTRY
    registry = yaml.safe_load(registry_path.read_text())
    for target in registry["execution_targets"]:
        if target["id"] == "claude_harness":
            target["status"] = "active"
    registry["schedules"] = [dict(id="monitor", enabled=True, cadence="every_15_minutes",
                                  execution_target="script", command=" ".join(argv),
                                  interim_timeout_sec=20, wake_guard=POLICY)]
    registry_path.write_text(yaml.safe_dump(registry))
    assert main(["schedule", "run-due", "--apply", "--root", str(root)]) == 0
    item = yaml.safe_load(capsys.readouterr().out)["queued"][0]
    assert item["execution_target"] == "claude_harness"
    assert main(["runtime", "run-next", "--item-id", item["id"], "--apply", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "private suggestion" not in out
    assert yaml.safe_load(out)["status"] == "done"
    assert (root / "calls").read_text() == "x"
    row = next(r for r in wake_guard.report(root) if r["outcome"] == "done")
    assert (row["cached"], row["uncached"], row["responses"], row["tools"]) == (90, 10, 1, 0)
    assert "private suggestion" in (root / "state/monitor-results/build" / (key + ".json")).read_text()
    assert subprocess.run(argv + ["--monitor-fingerprint", key, "--monitor-budget", "{}"], cwd=root).returncode
    assert (root / "calls").read_text() == "x"


def test_monitor_claim_is_bound_and_single_use(tmp_path):
    key = emit(tmp_path)
    claim = wake_guard.decide(tmp_path, POLICY, dispatch=key, timeout=60)

    def consume(model="fixture", budget=claim["budget"]):
        return wake_guard.monitor_input(tmp_path, "build", model, key, budget)

    with pytest.raises(ValueError):
        consume(model="different")
    with pytest.raises(ValueError):
        consume(budget={"tools": 99})
    emit(tmp_path, available=False)
    with pytest.raises(ValueError):
        consume()
    emit(tmp_path)
    assert consume()["input"] == {"kind": "review", "head": "a", "delta": "change"}
    with pytest.raises(ValueError):
        consume()
