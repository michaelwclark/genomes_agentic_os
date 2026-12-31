# Checkpoint and resume a worker assignment

A checkpoint records the last completed step of a replay-safe Auto-Dev packet.
The next eligible worker recreates a detached Git worktree at the same commit,
then runs the remaining steps. A step interrupted before its checkpoint may run
again. Use this path for deterministic work on committed source. It does not
copy uncommitted files, move an active process, or transfer credentials.

## Ownership and admission

The existing Auto-Dev delivery engine owns the project profile, work item,
stage approvals and receipts. The remote Execution Fabric owns task identity,
leases, attempts, checkpoints, terminal results and effect delivery. Local
SQLite fallback does not implement this protocol.

1. Keep producers held during a rolling upgrade. Apply the additive
   `017_attempt_checkpoint.sql` migration before upgrading the control plane.
   Existing task rows start with a null checkpoint.
2. Use an approved route with a closed payload containing `work_item_id`.
   Include `autodev.checkpoint.v1` in the task's required capabilities, the
   selected pool and the corresponding worker bootstrap grants. Restrict hosts
   through the existing route policy. A task waits in the original queue if
   no registered, eligible worker is available.
3. Configure each eligible worker with a trusted, local packet resolver.
   Resolve the exact Fabric task ID, work item ID and task type to an approved
   `HandoffPlan` in `genomes_agentic_os.auto_dev_handoff`. Reject unknown
   combinations. The resolver must enforce stage policy and select a locally
   available commit and the same versioned step names on all eligible hosts.
   Change step names if their semantics change. Supply a repository ID for
   projects with a repository catalog. Never convert task text into a command.
4. Pass `AutoDevHandoffExecutor(client, worker_id, resolve)` as the existing
   `RemoteFabricWorker` executor, using that same client and worker ID. The
   generic CLI worker refuses the capability without an approved adapter.
   No additional poller or scheduler is needed. No live route is enabled by
   installing this code.

## Verification and recovery

The worker writes a cursor before starting work and after each clean step.
The server accepts `POST /api/v1/attempts/{attemptId}/checkpoint` only under
the corresponding lease bearer, worker session, attempt and current epoch.
It compares the next version while holding the task and attempt locks.
Replaying the latest identical write on an active attempt is safe.
`task.checkpoint` events preserve the cursor history. The next assignment
includes its latest cursor and keeps the same task ID. A different commit,
changed plan digest, dirty checkout or conflicting version stops progress.

Only the terminal transaction can stage provider effects. The adapter emits
one stable task-scoped key per configured effect type. A prior outbox row on
a reclaimed task, or a step raising `UncertainEffect`, produces
`effect_reconciliation_required` and a dead letter. Preserve the attempt,
provider receipt and effect key. Check the provider independently before
authorizing any corrective work. Generic requeue cannot clear the quarantine.
An outbox row proves staging only. Confirm delivery separately through the
existing effect consumer's receipt.

For a synthetic drill run `python -m pytest tests/test_auto_dev_handoff.py -q`
in the source package and `npm test` in the control-plane service. The
two-host database scenario in `tests/integration.test.ts` requires a disposable
PostgreSQL and Valkey fixture. That suite truncates its test tables. Verify
one expired attempt, one successful terminal event and one outbox row.
Check that the wrong host consumes no attempts and that expired writers
cannot save or finish the task.

## Rollback

Hold new checkpoint submissions and stop the opted-in workers after recording
their current attempts. Keep affected queues held across a downgrade.
Preserve task rows, the additive column, event history, outbox and registered
worktrees. Older workers cannot safely interpret partially completed work.
Reconcile each outstanding attempt and external receipt before resuming
eligible work on a compatible release.
