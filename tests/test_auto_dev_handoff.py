"""Two isolated installed roots, local-only Git clones and a fenced worker handoff."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml

from genomes_agentic_os.auto_dev_handoff import (
    CAPABILITY, AutoDevHandoffExecutor, HandoffPlan, UncertainEffect,
)
from genomes_agentic_os.execution_fabric_remote import (
    ExecutionFabricApiError, ExecutionFabricClient, ExecutionFabricTransportError,
    RemoteFabricWorker, TaskExecutionError, execute_assignment,
)
from test_development_delivery import _git, _project, _repository
from test_execution_fabric_remote import FakeClient, Response, _assignment, _root


def _host(tmp_path: Path, repo: Path) -> Path:
    root = _root(tmp_path)
    _project(root, repo)
    config = root / "harness/config/execution-fabric.yml"
    data = yaml.safe_load(config.read_text())
    policy = data["execution_fabric"]
    route = next(r for r in policy["task_routes"] if r["task_type"] == "llm.codex")
    route["allowed_effect_types"] = ["example.receipt"]
    pool = next(p for p in policy["worker_pools"] if p["id"] == "codex_workers")
    pool["capabilities"].append(CAPABILITY)
    config.write_text(yaml.safe_dump(data))
    return root


def _work(number: int) -> dict[str, Any]:
    assignment = _assignment(number)
    assignment["task"].update(
        id=_assignment(1)["task"]["id"], queue="codex", taskType="llm.codex",
        payload={"work_item_id": "AGE-290", "instruction_ref": "plan.md"},
        requiredCapabilities=["codex.task", CAPABILITY],
    )
    return assignment


class Client(FakeClient):
    def __init__(self, assignment: dict[str, Any]):
        super().__init__([assignment])
        self.cursor = assignment.get("checkpoint", {})

    def checkpoint_attempt(self, attempt_id: str, **kwargs: Any) -> dict[str, Any]:
        checkpoint = kwargs["checkpoint"]
        assert checkpoint["version"] == self.cursor.get("version", 0) + 1
        self.cursor = {**checkpoint, "attemptId": attempt_id, "fabricEpoch": kwargs["fabric_epoch"]}
        return self.cursor


def _worker(root: Path, client: Client, host: str, plan: HandoffPlan) -> RemoteFabricWorker:
    def resolve(task_id: str, work_id: str, task_type: str) -> HandoffPlan:
        assert (task_id, work_id, task_type) == (_work(1)["task"]["id"], "AGE-290", "llm.codex")
        return plan

    return RemoteFabricWorker(
        client, root=root, worker_id=host, bootstrap_id=host, host_id=host,
        queues=["codex"], capabilities=["codex.task", CAPABILITY],
        executor=AutoDevHandoffExecutor(client, host, resolve),
    )


def test_interrupt_and_resume_at_identical_commit_in_second_clone(tmp_path: Path) -> None:
    repo, commit = _repository(tmp_path)
    clone = tmp_path / "clone"
    _git("clone", "-b", "main", str(repo), str(clone))
    root_a, root_b = _host(tmp_path / "a", repo), _host(tmp_path / "b", clone)
    observed = []

    class WorkerInterrupted(BaseException):
        pass

    def record(path: Path) -> None:
        observed.append((path, _git("rev-parse", "HEAD", cwd=path)))

    def interrupt(path: Path) -> None:
        raise WorkerInterrupted()

    initial = HandoffPlan("acme", "app", commit, (("prepare", record), ("check", interrupt)), effect_types=("example.receipt",))
    a = Client(_work(1))
    with pytest.raises(WorkerInterrupted):
        _worker(root_a, a, "first", initial).work(max_tasks=1)
    assert a.cursor["stage"] == "prepare" and not a.completed and not a.failed

    # The ledger test expires the lease and fences stale writers. Here the
    # second assignment is its readback after checkout recreation on a new host.
    b = Client({**_work(2), "checkpoint": a.cursor})
    resumed = HandoffPlan("acme", "app", commit, (("prepare", record), ("check", record)), effect_types=("example.receipt",))
    result = _worker(root_b, b, "second", resumed).work(max_tasks=1)
    assert result["completed"] == 1 and not b.failed
    assert [head for _, head in observed] == [commit, commit]
    for (path, _), root in zip(observed, (root_a, root_b)):
        assert path.is_relative_to(root)
        assert path.name in (path.parent / "index.yml").read_text()
    assert len(b.completed) == 1
    outcome = b.completed[0][1]
    assert outcome["result"]["checkpointVersion"] == b.cursor["version"] == 4
    assert [e["effectKey"] for e in outcome["effects"]] == [f"{_work(1)['task']['id']}:example.receipt"]


def test_uncertain_effect_quarantines_without_second_terminal_call(tmp_path: Path) -> None:
    repo, commit = _repository(tmp_path)
    root = _host(tmp_path, repo)
    client = Client(_work(1))

    def uncertain(path: Path) -> None:
        raise UncertainEffect("private details")

    plan = HandoffPlan("acme", "app", commit, (("verify", uncertain),))
    result = _worker(root, client, "first", plan).work(max_tasks=1)
    assert result["failed"] == 1
    assert client.cursor["effectState"] == "uncertain"
    assert "private details" not in json.dumps(client.cursor)
    assert not client.completed and not client.failed


def test_mismatched_checkpoint_and_generic_dispatch_fail_closed(tmp_path: Path) -> None:
    repo, commit = _repository(tmp_path)
    root = _host(tmp_path, repo)
    client = Client(_work(2))
    plan = HandoffPlan("acme", "app", commit, (("verify", lambda path: pytest.fail()),))
    worker = _worker(root, client, "second", plan)
    with pytest.raises(TaskExecutionError, match="approved local"):
        execute_assignment(root, _work(2))
    checkpoint = {
        "workId": "AGE-290", "commit": commit, "attemptId": _work(1)["attemptId"],
        "version": 1, "effectState": "outbox_only", "planDigest": plan.digest(), "stage": "start",
    }
    for key, value in [
        ("workId", "wrong"), ("commit", "a" * 40), ("version", True), ("stage", "unexpected"),
        ("effectState", "uncertain"), ("attemptId", _work(2)["attemptId"]), ("planDigest", "changed"),
    ]:
        with pytest.raises(TaskExecutionError, match="unresolved"):
            worker.executor(root, {**_work(2), "checkpoint": {**checkpoint, key: value}})
    assert not client.cursor


def test_default_worker_cannot_advertise_checkpoint_support(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="approved handoff"):
        RemoteFabricWorker(
            Client(_work(1)), root=tmp_path, worker_id="host-a", bootstrap_id="host-a",
            host_id="host-a", queues=["codex"], capabilities=["codex.task", CAPABILITY],
        )


def test_checkpoint_transport_binds_active_lease() -> None:
    attempt, token = str(uuid4()), str(uuid4())

    def transport(request: Any, timeout: float) -> Response:
        assert request.full_url.endswith(f"/api/v1/attempts/{attempt}/checkpoint")
        assert request.headers["Authorization"] == f"Bearer {token}"
        assert json.loads(request.data) == {
            "workerId": "host-a", "leaseToken": token, "fabricEpoch": 5, "checkpoint": {"version": 2},
        }
        return Response({"version": 2})

    client = ExecutionFabricClient(FakeClient([]).settings, transport=transport)
    assert client.checkpoint_attempt(
        attempt, worker_id="host-a", lease_token=token, fabric_epoch=5, checkpoint={"version": 2},
    ) == {"version": 2}


def test_checkpoint_retries_same_write_without_repeating_step(tmp_path: Path) -> None:
    repo, commit = _repository(tmp_path)
    root = _host(tmp_path, repo)
    requests = []
    ran = []

    class RecoveringClient(Client):
        def checkpoint_attempt(self, attempt_id: str, **kwargs: Any) -> dict[str, Any]:
            if kwargs["checkpoint"]["version"] == 1:
                return super().checkpoint_attempt(attempt_id, **kwargs)
            requests.append(json.dumps([attempt_id, kwargs], sort_keys=True))
            if len(requests) == 1:
                raise ExecutionFabricApiError(503, "leadership_fenced", "before commit")
            if len(requests) == 2:
                super().checkpoint_attempt(attempt_id, **kwargs)
                raise ExecutionFabricTransportError("lost receipt after commit")
            return self.cursor

    client = RecoveringClient(_work(1))
    plan = HandoffPlan("acme", "app", commit, (("verify", ran.append),), effect_types=("example.receipt",))
    result = _worker(root, client, "first", plan).work(max_tasks=1)
    assert len(requests) == 3 and len(set(requests)) == 1
    assert len(ran) == 1 and client.cursor["version"] == 2
    assert result["completed"] == 1 and not client.failed
    assert len(client.completed) == 1 and len(client.completed[0][1]["effects"]) == 1


@pytest.mark.parametrize("uncertain, lost_reply", [(False, False), (False, True), (True, False), (True, True)])
def test_checkpoint_exhaustion_requires_proven_safe_retry(
    tmp_path: Path, uncertain: bool, lost_reply: bool,
) -> None:
    repo, commit = _repository(tmp_path)
    root = _host(tmp_path, repo)
    requests = []
    ran = []

    def verify(path: Path) -> None:
        ran.append(path)
        if uncertain:
            raise UncertainEffect("private details")

    class UnavailableClient(Client):
        def checkpoint_attempt(self, attempt_id: str, **kwargs: Any) -> dict[str, Any]:
            if kwargs["checkpoint"]["version"] == 1:
                return super().checkpoint_attempt(attempt_id, **kwargs)
            requests.append(json.dumps([attempt_id, kwargs], sort_keys=True))
            if lost_reply and len(requests) == 1:
                raise ExecutionFabricTransportError("private details")
            raise ExecutionFabricApiError(503, "leadership_unavailable", "private details")

    client = UnavailableClient(_work(1))
    plan = HandoffPlan("acme", "app", commit, (("verify", verify),), effect_types=("example.receipt",))
    result = _worker(root, client, "first", plan).work(max_tasks=1)
    assert len(requests) == 3 and len(set(requests)) == 1
    assert len(ran) == 1 and not client.completed
    assert result["failed"] == 1 and len(client.failed) == 1
    failure = client.failed[0][1]
    safe = not (uncertain or lost_reply)
    assert failure["retryable"] is safe
    assert failure["error_code"] == ("checkpoint_unavailable" if safe else "effect_reconciliation_required")
    assert "private details" not in json.dumps([requests, failure])


def test_lost_quarantine_receipt_then_fencing_never_claims_success(tmp_path: Path) -> None:
    repo, commit = _repository(tmp_path)
    root = _host(tmp_path, repo)
    ran = []

    def verify(path: Path) -> None:
        ran.append(path)
        raise UncertainEffect()

    class QuarantinedClient(Client):
        def checkpoint_attempt(self, attempt_id: str, **kwargs: Any) -> dict[str, Any]:
            if self.cursor.get("effectState") == "uncertain":
                raise ExecutionFabricApiError(409, "conflict", "attempt fenced")
            receipt = super().checkpoint_attempt(attempt_id, **kwargs)
            if receipt["effectState"] == "uncertain":
                raise ExecutionFabricTransportError("lost quarantine receipt")
            return receipt

    client = QuarantinedClient(_work(1))
    plan = HandoffPlan("acme", "app", commit, (("verify", verify),))
    with pytest.raises(ExecutionFabricApiError, match="attempt fenced"):
        _worker(root, client, "first", plan).work(max_tasks=1)
    assert len(ran) == 1 and client.cursor["effectState"] == "uncertain"
    assert not client.completed and not client.failed
