# Scheduled monitor admission

The runtime scheduler owns admission. Use one host and one schedule per logical
lane. Run a deterministic collector through the existing governed watcher
route. Combine checks, findings and local changes before publishing one snapshot.
Keep the collector independent of model capacity. A local fix takes precedence
over waiting on an unrelated service.

## Enable one lane

Start with a disabled, approved script schedule in the runtime registry.
Use a host-local route with the same upgraded runtime on producer and worker.
Drain older entries before changing the command. An older worker can ignore
new queue fields, so the adapter must reject missing flags. Confirm the script
has no effects on its own during preview. Example schedule fragment:

```yaml
execution_target: script
command: python3 harness/bin/agentic-harness-run --harness claude --model sonnet --monitor-lane review
interim_timeout_sec: 90
cadence: every_15_minutes
wake_guard:
  lane: review
  model: sonnet
  limits:
    wakes: 4
    cached: 500000
    uncached: 64000
    output: 16000
    tools: 32
    responses: 16
    context_bytes: 16384
    failures: 3
```

Atomically replace
`state/monitor-inputs/review.json` below the installation root. Include only
stable references and the smallest resumable checkpoint:

```json
{"kind":"fix","head":"rev-b","delta":"finding-2","available":true,"approved":true}
```

### Packaged read-only triage

Use the Python interpreter with this release installed. From the installed root,
run the example command directly to preview only the event kind and fingerprint.
No model is called. Scheduled execution requires an approved active Claude
target and a one-use claim issued by the local worker. The adapter consumes the
claim atomically, checks the lane, model, budget, deadline and current fingerprint,
then sends only kind, head and delta as untrusted input. Use sanitized deltas.
Select an approved model and use the same label in both places.

The adapter asks Claude for one suggestion with a single turn, no tools,
no MCP servers, no skills and no session persistence. Keep the target disabled
unless the installed CLI supports these controls. It saves a bounded suggestion
under `state/monitor-results/<lane>/<fingerprint>.json` for local review.
Treat the suggestion as untrusted data. No follow-on command runs. Cache writes
count as uncached input. A token overrun fails the action and counts against
the next admission. The CLI supplies token counts only after completion.
Direct Codex tasks, raw shell wrappers and external chat timers need their own
integration. No provider configuration or existing schedule is switched on.

### Snapshot and custom adapter contract

Use `review`, `fix`, `test` or `resume` for work. Change the delta when relevant
inputs or the next action change. Exclude timestamps, poll counters and owner
IDs. Reuse the review or test receipt when head, scope and inputs match.
The last 128 successful identities per lane suppress replays. A heartbeat
waits 15 minutes and waiting or duplicate work waits 30. A fresh actionable
snapshot can break idle backoff at the next supervisor tick. A pending queue
reservation lasts 15 minutes. Dispatch rechecks the registry, host and input
under a local SQLite claim. Fabric retains its normal gates and effect leases.
Never schedule the same lane independently on multiple roots.

The approved adapter receives two additional arguments, `--monitor-fingerprint`
and `--monitor-budget`. Read the snapshot once, verify the former against
`sha256(json.dumps([kind, head, delta]).encode()).hexdigest()` using Python
defaults, and use only that snapshot. The latter is JSON with remaining hourly
token, tool and response allowances. Enforce these inside the provider loop
and checkpoint before exhaustion. The scheduler can enforce admission and
timeout only. It cannot interrupt an individual provider turn at a token limit.
Emit just one compact final stdout line with nonnegative integer counts:

```json
{"monitor_usage":{"cached":120,"uncached":35,"output":9,"tools":1,"responses":1}}
```

Use disjoint cached and uncached input counts. Keep logs and prompts out of
stdout. Existing queue receipts retain normal command evidence. The separate
local ledger stores counters, host and configured labels, hashes and claim
metadata. Events expire on writes after 30 days. A report covers 24 hours.
Missing measurements are unknown. Compare matched workloads and completion
outcomes before drawing cost conclusions.

## Verify and recover

Enable the prepared schedule, preview with `agentic-os schedule run-due --dry-run`
and inspect the next normal supervisor tick and `agentic-os schedule wake-report`.
Check the run receipt as well as the admission decision. Manual queue-now
is disabled for guarded entries. Test both local queue modes with
`python -m pytest tests/test_wake_guard.py` in a temporary test environment.

- Invalid or oversized input holds this lane. The absolute snapshot maximum
  is 64 KiB. False availability or approval flags hold until cleared. These
  optional flags can only restrict existing authorization.
- Limits are rolling per lane over one hour. Missing usage pauses for an hour.
  Three consecutive measured failures pause for 30 minutes by default.
  Inspect an expired owner and reconcile effects before retrying.
- A human can add an `override` mapping under `wake_guard` with a unique
  `id`, the exact `fingerprint` from the skip receipt and a nonempty `reason`.
  Keep the reason in the private registry. Remove the mapping after use.
  This grants one new budget, including for a reconciled expired owner.
  It cannot bypass a live owner, approval, unavailable capacity or idle input.
- Roll back by disabling the schedule, draining outstanding work and restoring
  the previous registry entry and adapter together. Retain the ledger for audit.
  Existing unguarded schedules and external chat timers are unchanged.
