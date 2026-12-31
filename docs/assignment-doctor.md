# Agentic Doctor

A coordinator can ask whether a worker is still pursuing an assignment and
what remains unproved. A worker may be alive while its task has stopped
advancing. A Stop hook records activity. Only the master decides when to
close or archive work.

This is an opt-in observer. It never claims, restarts or messages workers,
changes leases, changes trust settings or invokes an external model. Run the
commands below on the trusted coordinator. Remote workers supply snapshots
through an existing authorized channel. Never copy a live SQLite database
between hosts, expose the CLI as a network service, or pass worker input
through the coordinator-only commands.

## Try a manual assignment in a disposable installation

Use a fresh temporary root and the installed package. Keep the same shell
throughout the example. The sample registers an existing work item before
the master delegates it. Explicit registration also adopts a desktop thread.
Use a different assignment ID for each unit of work, even on the same thread.

```sh
umask 077
ROOT=$(mktemp -d)
agentic-os init --target "$ROOT"
agentic-os runtime init --root "$ROOT"
agentic-os config install-tree --root "$ROOT" --apply
agentic-os work upsert demo --root "$ROOT" --title "Session evidence" \
  --state building --attention active --summary "Exercise independent verification"
assignment_doctor() { agentic-os doctor --root "$ROOT" assignment "$@"; }
assignment_doctor register <<'JSON'
{
  "assignment_id": "log-test", "work_item_id": "demo",
  "coordinator": "lead", "authority": "observe",
  "thread": "t1", "host": "lab", "provider": "desktop",
  "original_request": "Preserve both session records",
  "objective": "Demonstrate two distinct session logs",
  "acceptance_criteria": {"AC1": "Both transcripts survive replay"},
  "obligations": ["review"], "constraints": ["Keep evidence local"],
  "non_goals": ["Changing trust"]
}
JSON
```

Registration returns the current revision, attempt and start time. An identical
retry returns current intent metadata. A conflicting registration fails.
Only dispatch after registration succeeds. A nested assignment references
an existing `parent_assignment_id`. For a groomed task, supply both
`original_intent_ref` (an opaque reference to ORIGINAL_INTENT.md) and
`original_intent_revision`. The immutable original request remains local.
The reference is provenance, never a path to load automatically.

## Report and inspect progress

The host observer supplies a complete snapshot with UTC time after registration.
Include all unresolved conditions on every report. The controller must
authenticate the sender and confirm its worker identity before submission.
Supported inputs are JSON on stdin or `--input FILE`. Keep each object under
64 KiB. Use non-secret codes for identifiers and short evidence references.
Do not include credentials, raw logs or transcript excerpts.

```sh
OBSERVED=$(python3 -c 'from datetime import datetime, timezone; print(datetime.now(timezone.utc).isoformat())')
assignment_doctor observe <<JSON
{
  "assignment_id": "log-test", "revision": 1, "attempt": 1,
  "thread": "t1", "host": "lab", "provider": "desktop",
  "observation_id": "r1", "observed_at": "$OBSERVED",
  "step": "restore", "next_action": "Check both logs",
  "checkpoint": "snapshot-1", "context_degraded": true
}
JSON
assignment_doctor review log-test
assignment_doctor brief log-test --output "$ROOT/recovery.json"
assignment_doctor history log-test
```

The example reports `context_degraded`. The private recovery file contains
the current objective, approved constraints, outstanding criteria and a
separate untrusted observation. It refuses to overwrite an existing file.
The coordinator can use it to reason about the next step, restore a checkpoint
after validating its source, or return a targeted question. Recheck the
revision and ownership first. A historical decision never authorizes action.
History records changes observed by applied supervisor ticks. Manual review
does not write history.

| Input or outcome | How to interpret it |
| --- | --- |
| Current heartbeat | Liveness only. Only a checkpoint or evidence reference first seen in this revision advances reported progress. |
| `wait_reason` and future `wait_until` | Suppress stale progress through a bounded CI or review wait. Keep sending heartbeats. |
| `failure` | Two consecutive failures without progress produce one master referral for that failure streak. |
| `blocker`, `drift` or `context_degraded` | Report an explicit blocker or observed problem. The domain controller assesses correctness. |
| `offline` or `stale` | Check the host or compare the last meaningful progress with the approved objective. These are signals, not proof of failure. |
| `unknown` | The authority or binding cannot be confirmed. Leave recovery to Fabric. |

A reference remains known if a report omits it and a later report restores it.
Alternating old references and relabeling the same evidence cannot refresh the
progress clock. Use distinct, stable references for genuinely new output.
A new reference or a report clearing the failure resets the streak. A change
in verified criteria updates the live review without repeating a referral.
The first write for an older revision indexes existing reports without modifying
their contents. Verified evidence still belongs only to its specific snapshot.

Older decisions lack observation IDs. On upgrade, Doctor preserves a prior
referral dated at or after the second failure of an unresolved streak. If both
failure reports were delayed and predate the old decision, the original order
may be ambiguous. The master should inspect current gaps and the decision
history before acting. New observations update the referral state atomically.

Use a fresh observation ID and a strictly increasing time. Exact replays do
not refresh the heartbeat. If the observation changes, earlier attestations
cannot verify it. Never supply a `verified` flag on a worker report.

## Verify completion

1. Obtain independent results for every named criterion, plus `tests`,
   `closeout` and any declared review or monitoring obligations. The controller
   checks the underlying records. Merely finding a reference cannot prove a
   test passed.
2. Use the actual finalizer with an explicit matching thread ID and a finished
   outcome. For the sandbox example, run
   `agentic-os thread end --root "$ROOT" --cwd "$ROOT" --thread-id t1 --skip-notion`.
   Identify the returned `thread-closeout.yml` and set `RECEIPT` to that file.
   Compute its exact byte digest with `shasum -a 256 "$RECEIPT"`.
3. Submit another current snapshot with `completed` true and an `evidence`
   map. Example keys are `AC1`, `tests`, `review` and `closeout`. Each value
   is a reference. Use `sha256:<lowercase digest>` for closeout.
4. After inspecting the evidence independently, the trusted coordinator runs
   `assignment_doctor verify --closeout "$RECEIPT" --input approval.json`.
   Supply the six binding fields (assignment ID, revision, attempt, thread,
   host and provider), observation ID, coordinator and the exact evidence
   references inspected. Partial verification is supported. The CLI checks
   the receipt digest, session key, finalizer mode, timing and unresolved work.
   An old, blocked or status-only receipt cannot attest closeout.
5. Run `assignment_doctor review log-test`. Missing IDs are returned for
   follow-up. A managed task additionally needs successful Fabric completion.
   `ready_for_master` recommends review. It never archives the assignment.

Coordinator labels and digests protect against mix-ups. They do not authenticate
the author. The lower-level Python verification API assumes a trusted controller
has independently validated its evidence. Limit state and verification access
to that controller. Keep private files under the existing work retention policy.
This feature does not delete evidence.

## Continuation and Fabric operation

For a managed run, reserve its `run_id` at registration and include the
current `worker_id` on every report. The observer reads existing worker
heartbeats and checks both leases, task attempt and owner. Fabric performs
recovery. After a reclaim, the coordinator must rebind the assignment before
accepting more reports. A new run whose attempt counter resets needs a new
assignment ID. Manual assignments use snapshots without a Fabric lease.

```sh
assignment_doctor revise <<'JSON'
{"assignment_id":"log-test","expected_revision":1,"coordinator":"lead",
 "changes":{"host":"other-lab","thread":"t2"}}
JSON
```

Steering appends a revision. Changing host, thread, provider or run also
increments the attempt. Old observations and attestations cannot transfer.
A supervisor outage leaves the last durable history intact. Check the
current authority and freshness on recovery. Do not start a second observer
against an independent copy of the state.

## Rollout and rollback

The existing `runtime supervise` command reads `config/agentic-doctor.json`
under the selected OS root. A missing file disables scheduled observation.
For a synthetic installation only, preview with the following commands.

```sh
mkdir -p "$ROOT/config"
printf '%s\n' '{"enabled":true,"interval_seconds":300,"stale_seconds":900}' > "$ROOT/config/agentic-doctor.json"
agentic-os runtime supervise --root "$ROOT" --dry-run
```

The interval is a minimum between reviews on existing ticks. Enabling
observation does not install a timer. Applied ticks also execute other
runtime operations, so preview first and retain normal operational approvals.
Compare observed alerts against labeled cases before enabling a live pilot.
Track false alarms separately for active work, planned waits and unavailable
hosts. Automatic correction, escalation delivery and evidence expiry require
separate policy decisions. Host hook configuration, trust and memory delivery
must be verified independently.

Disable scheduled reviews by setting `enabled` to false. Preserve the state
database, including the additive assignment tables. No data migration or
queue rollback is required. Session-specific logs keep their date prefix.
Historical files remain readable. If no matching transcript is available, the
finalizer labels its observed start explicitly instead of claiming a session
start it did not see.

## Verification

The focused tests cover the Python evaluator, independent evidence gate,
transactional intent history, concurrent observers, actual synthetic Fabric
leases, CLI and finalizer. Run `python -m pytest -q tests/test_assignment*.py
tests/test_thread_closeout.py tests/test_conversation_logging.py
tests/test_runtime_supervise.py` from the source checkout.
