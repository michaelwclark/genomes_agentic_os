# Rubicon work status

A single operator on one designated host publishes reviewed work status.
The writer has no job submission, scheduling, lease or lifecycle APIs. The
standard Auto-Dev projector continues to render local Markdown independently.
The status writer reads the viewer's versioned JSON contract, never raw
session history or an arbitrary Markdown document.

## Prepare a snapshot

Export an approved fleet/v1 snapshot from the [fleet viewer](rubicon-fleet.md)
or prepare the same format from reviewed operator evidence. Supply only safe
labels. The writer rejects free-form paths, credential patterns and unrelated
URLs, but human review remains necessary for the meaning of short labels.
Use the same trusted [project pins](rubicon-fleet.md#pin-the-project) as the viewer. A missing pin refuses canonical aliases or pull request links, respectively. Use an integer version per work item. Increment it only when evidence changes.
The short AGE identifier and the canonical project ID resolve to one row.
Use the actual worker heartbeat, never the projection time. Mark a missing or
expired lease stale. Never infer execution from the presence of a worktree.

```json
{"schema":"fleet/v1","items":[{"work_id":"AGE-999","version":1,"assignment":"Verify second host checkout","host":"test-host","stage":"Checking","stale":true,"next_action":"Wait for a worker heartbeat","tracker_url":"https://linear.app/genomes/issue/AGE-999"}]}
```

## Preview, apply and read back

Use the [reviewed Notion bridge](../23-configuration-surfaces.md#notion-bridge-call-sites)
with the expected private workspace. Pin the approved parent page and its
single-source status database separately. Do not target a work intake table.
Use these fields in the dedicated status table.

| Property | Type |
|---|---|
| Work ID | Title |
| Version | Number |
| Assignment, Stage, Host, Blocker, Next action | Text |
| Heartbeat, Last sync | Date with time |
| Tracker, PR | URL |

```sh
python -m genomes_agentic_os.fleet_notion --snapshot reviewed.json \
  --parent "$APPROVED_PARENT" --database "$STATUS_DATABASE" --receipts "$RECEIPTS"
```

Review the proposed creates, updates and unchanged rows. Repeat with
`--apply` only for the approved destination. The source must contain 1–100
distinct records and stay within 512 KiB. Each confirmed record writes a
private receipt after readback. UTC dates use minute precision. Readers
should look up the exact Work ID using an authorized Notion connection and
verify version, blocker, next action and sync time. A missing heartbeat,
expired lease or age of 45 minutes or more means stale. Last sync describes
delivery, never worker activity.

## Recovery and rollback

Use one private persistent receipts directory per destination. The local lock
prevents overlapping runs using that directory. Notion has no atomic
cross-machine compare-and-swap. Never run independent writers on two hosts.
Before changing the writer host, stop the old writer, transfer its receipts
and reconcile the current rows. If the provider is offline, preserve the
approved snapshot. Run the same command after connectivity returns. A
newer version supersedes an older one. Identical deliveries read back without
writing. A lost acknowledgement triggers a fresh read, never a blind create.
Conflicting versions, missing pending writes, moved rows, wrong parent or
duplicate IDs require operator reconciliation. Stop publication to roll back.
Keep the provider rows and receipts for verification. Execution continues
independently.
