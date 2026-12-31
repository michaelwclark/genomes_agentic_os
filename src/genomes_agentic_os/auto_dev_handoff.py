"""Opt-in Auto-Dev stage adapter for the existing RemoteFabricWorker.

The producer and worker agree on one immutable, locally authorized packet.
Only replay-safe steps run in the checkout. Provider calls belong exclusively
to the Fabric effect outbox at terminal completion.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Mapping
from uuid import UUID

from .development_delivery import load_development_profile, project_root, select_development_repository
from .execution_fabric_config import resolve_execution_fabric_host_id
from .execution_fabric_remote import (
    HANDOFF_CAPABILITY, AttemptQuarantined, ExecutionFabricApiError, ExecutionFabricClient,
    ExecutionFabricTransportError, TaskExecutionError, _is_transient_leadership_api_error,
    execute_assignment, validate_task_route,
)
from .scaffold import project_worktree_root, register_project_worktree

CAPABILITY = HANDOFF_CAPABILITY


class UncertainEffect(RuntimeError):
    """A stage discovered an outcome that needs independent reconciliation."""


def _reject(message: str) -> TaskExecutionError:
    """Keep local filenames and contents out of the shared failure record."""
    return TaskExecutionError("handoff_rejected", message, retryable=False)


def _git(path: Path, *args: str) -> str:
    """Perform only bounded local operations in the trusted project clone."""
    result = subprocess.run(
        ["git", "-C", str(path), "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True, text=True, timeout=90, check=False,
    )
    if result.returncode:
        raise _reject("Local revision or isolated checkout unavailable")
    return result.stdout.strip()


@dataclass(frozen=True)
class HandoffPlan:
    """Worker-local approval, never constructed from commands or paths in a task."""

    domain: str
    project: str
    commit: str
    steps: tuple[tuple[str, Callable[[Path], None]], ...]
    repository_id: str | None = None
    effect_types: tuple[str, ...] = ()

    def digest(self) -> str:
        """Bind the ordered stage identifiers, source and outbox contract."""
        names = [name for name, _ in self.steps]
        if not names or len(set(names)) != len(names) or "start" in names or any(
            not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", name) for name in names
        ):
            raise _reject("Invalid or duplicate handoff step")
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", self.commit):
            raise _reject("Exact source commit required")
        if len(set(self.effect_types)) != len(self.effect_types):
            raise _reject("Duplicate effect type")
        return sha256(json.dumps([
            self.domain, self.project, self.repository_id, self.commit, names, self.effect_types,
        ], separators=(",", ":")).encode()).hexdigest()

    def checkout(self, root: Path, attempt_id: str) -> Path:
        """Recreate a registered detached worktree, never repoint an existing one."""
        profile, _ = load_development_profile(root, self.domain, self.project)
        if profile.get("enabled") is not True:
            raise _reject("Project development disabled")
        selected = select_development_repository(profile, self.repository_id)
        repo = Path(selected["repository"]["root"]).expanduser().resolve()
        if _git(repo, "rev-parse", "--verify", f"{self.commit}^{{commit}}") != self.commit:
            raise _reject("Commit unavailable in selected repository")
        project = project_root(root, self.domain, self.project)
        name = f"handoff-{UUID(attempt_id).hex}"
        destination = project_worktree_root(project, selected) / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() or destination.is_symlink():
            raise _reject("Attempt checkout already exists")
        _git(repo, "worktree", "add", "--detach", str(destination), self.commit)
        if _git(destination, "rev-parse", "HEAD") != self.commit:
            raise _reject("Checkout revision mismatch")
        register_project_worktree(root, self.domain, self.project, name, path=destination)
        return destination


@dataclass(frozen=True)
class AutoDevHandoffExecutor:
    """Inject as RemoteFabricWorker.executor with an approved packet resolver."""

    client: ExecutionFabricClient
    worker_id: str
    resolve: Callable[[str, str, str], HandoffPlan]

    def __call__(self, root: str | Path, assignment: Mapping[str, Any]) -> dict[str, Any]:
        """Resume at the first incomplete step after verifying the current lease."""
        task = assignment["task"]
        if CAPABILITY not in task.get("requiredCapabilities", ()):
            return execute_assignment(root, assignment)
        route = validate_task_route(
            root, task["queue"], task["taskType"], payload=task["payload"], remote=True,
        )
        if route["allowed_host_ids"] and resolve_execution_fabric_host_id(
            root, require_registered=False,
        ) not in route["allowed_host_ids"]:
            raise _reject("Host is not eligible for this assignment")
        work_id = task["payload"]["work_item_id"]
        task_id = str(UUID(task["id"]))
        attempt_id = str(UUID(assignment["attemptId"]))
        plan = self.resolve(task_id, work_id, task["taskType"])
        if not set(plan.effect_types).issubset(route["allowed_effect_types"]):
            raise _reject("Unapproved outbox type")
        digest = plan.digest()
        checkpoint = assignment.get("checkpoint")
        version = 0
        stage = "start"
        if checkpoint is not None:
            version = checkpoint.get("version")
            stage = checkpoint.get("stage")
            if (
                type(version) is not int or version < 1
                or checkpoint.get("workId") != work_id
                or checkpoint.get("planDigest") != digest
                or checkpoint.get("commit") != plan.commit
                or checkpoint.get("effectState") != "outbox_only"
                or checkpoint.get("attemptId") == attempt_id
                or stage not in {"start", *(name for name, _ in plan.steps)}
            ):
                raise _reject("Checkpoint identity, source, progress or effects unresolved")

        def save(cursor: str, *, uncertain: bool = False) -> None:
            """Accept only a matching durable receipt from this epoch and attempt."""
            nonlocal version
            body = {
                "workId": work_id, "version": version + 1, "stage": cursor,
                "commit": plan.commit, "planDigest": digest,
                "effectState": "uncertain" if uncertain else "outbox_only",
            }
            # Only the identical cursor is idempotent under this live lease.
            # Never rerun a stage or advance the version to recover a lost reply.
            outcome_unknown = uncertain
            for delay in (0, 0.1, 0.2):
                if delay:
                    time.sleep(delay)
                try:
                    receipt = self.client.checkpoint_attempt(
                        attempt_id, worker_id=self.worker_id, lease_token=assignment["leaseToken"],
                        fabric_epoch=assignment["fabricEpoch"], checkpoint=body,
                    )
                    break
                except ExecutionFabricApiError as exc:
                    if not _is_transient_leadership_api_error(exc):
                        raise
                except ExecutionFabricTransportError:
                    # A later leadership refusal cannot disprove an earlier commit.
                    outcome_unknown = True
            else:
                if outcome_unknown:
                    raise TaskExecutionError(
                        "effect_reconciliation_required",
                        "Checkpoint or effect outcome unknown. Reconcile before retry.",
                        retryable=False,
                    )
                raise TaskExecutionError(
                    "checkpoint_unavailable",
                    "Leadership unavailable before checkpoint admission.",
                    retryable=True,
                )
            expected = {**body, "attemptId": attempt_id, "fabricEpoch": assignment["fabricEpoch"]}
            if receipt == {**expected, "effectState": "uncertain"}:
                raise AttemptQuarantined("Effect reconciliation required") from None
            if receipt != expected:
                raise _reject("Checkpoint readback mismatch")
            version += 1

        save(stage)
        path = plan.checkout(Path(root), attempt_id)
        start = ["start", *(name for name, _ in plan.steps)].index(stage)
        for name, run in plan.steps[start:]:
            try:
                run(path)
            except UncertainEffect:
                save(stage, uncertain=True)
                raise _reject("Expected quarantine receipt") from None
            if _git(path, "rev-parse", "HEAD") != plan.commit or _git(path, "status", "--porcelain"):
                raise _reject("Uncommitted or moved worktree cannot be checkpointed")
            save(name)
            stage = name
        result = {"checkpointVersion": version, "workId": work_id, "commit": plan.commit}
        return {
            "result": result,
            "effects": [
                {"effectKey": f"{task_id}:{kind}", "effectType": kind, "payload": result.copy()}
                for kind in plan.effect_types
            ],
        }
