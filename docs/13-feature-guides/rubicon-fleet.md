# Offline fleet dashboard

Use this view to check a specific assignment or compare work across hosts. The viewer reads one explicitly selected file. It does not discover sessions, poll Git or Linear, run a server, or publish to Notion. Run the module with a Python interpreter that has this source wheel installed. Both Claude and Codex use this same entry point.

## Pin the project

Set these values in the designated operator environment, using the trusted project registry. Never copy them from an incoming report. For example, a synthetic project uses the following settings.

```sh
export AGENTIC_OS_FLEET_PROJECT=example:app
export AGENTIC_OS_FLEET_REPOSITORY=example/app
```

Use lowercase registry names with underscores. The first value is the exact domain and project pair for canonical Auto-Dev task IDs. The second is the GitHub owner and repository for pull requests. Missing or malformed pins disable the corresponding task adapter or PR links. The Notion writer accepts reviewed short AGE IDs without a project prefix, rejects unpinned canonical aliases and holds writes with unapproved PR links.

## Read a report

Use a private directory with owner-only permissions. Choose a new output filename and keep the input file intact.

```sh
umask 077
python -m genomes_agentic_os.fleet --snapshot fleet.json --format html > overview.html
python -m genomes_agentic_os.fleet --snapshot fleet.json --work-id demo-01
```

Open the HTML locally in a browser. Search by work ID, assignment, agent, host, or branch. Choose a filter to see recent reports, missing or stale heartbeats, or blocked tasks. Expand the checkout to see artifact labels and revision details. The report calculates ages locally every minute while open. Rebuild it after receiving an updated snapshot. With JavaScript disabled, read the original timestamps and regenerate the report to update freshness.

For an authorized session, omit `--format html` to get JSON and supply an exact `--work-id`. Local file permissions govern access. Only grant access to reviewed snapshots. This command provides no remote authentication or authorization service. A missing work ID, conflicting report, invalid input, or unreadable file exits with status 2 and returns no report.

## Capture one existing Auto-Dev assignment

```sh
python -m genomes_agentic_os.fleet --task state.json --version 4 --host worker-a --assignment "Check replay" --next-action "Review receipts" > assignment.json
```

Use a single `development-task/v1` from the personal Agentic OS portfolio. Provide the monotonic integer version assigned by the reporting producer and the verified host label. The optional assignment and next action must be reviewed public labels. This adapter does not allocate versions. It accepts only matching canonical Agentic OS work IDs and AGE tickets. It reads lease ownership, heartbeat, stage, worktree name and branch. Failure detail becomes a generic review flag. It does not visit referenced receipts or expose raw task narratives, provider credentials or checkout paths. A lease without a known future expiry is treated as stale. An assigned host does not establish a live worker.

## Reviewed input

The viewer marks rows with rejected links as `links_rejected` and omits the URL. The writer holds those rows to prevent silently clearing a published link. Correct the trusted pins or the approved input, then regenerate the export from that input.

A report producer can combine bounded rows in this shape. All example values are synthetic.

```json
{
  "schema": "fleet/v1",
  "captured_at": "2026-12-30T16:00:00Z",
  "items": [{
    "work_id": "demo-01",
    "version": 4,
    "agent": "Aster",
    "host": "Worker A",
    "assignment": "Check replay position",
    "stage": "Validation",
    "completed": 2,
    "total": 3,
    "heartbeat_at": "2026-12-30T15:56:00Z",
    "last_sync_at": "2026-12-30T15:54:00Z",
    "next_action": "Compare the next receipt",
    "artifacts": ["Replay summary"],
    "worktree": "demo-01",
    "branch": "feature/replay",
    "commit": "abcdef0"
  }]
}
```

- Limit input to one regular UTF-8 JSON file, at most 512 KiB and 100 rows before deduplication. Require a timezone-aware capture time. Files ending in a symlink are refused.
- Each row requires a stable `work_id` of up to 160 identifier characters and a positive integer `version` up to 9007199254740991. The highest version per work ID wins within this snapshot. Conflicting public fields at the same version fail closed. The producer owns ordering across files.
- All other display fields are optional. Additional keys include `blocker`, `tracker_id`, `tracker_state`, `tracker_url`, `pr_state`, `pr_url`, and `stale`. A true stale flag is conservative. Missing, future or at least 45-minute-old heartbeats cannot appear recent. Last sync is distinct from worker heartbeat. Progress is only calculated from consistent nonnegative counts and a known positive total.
- Only use reviewed, audience-safe labels. The viewer suppresses unrecognized fields, private-looking paths, common credential patterns and invalid links. These checks cannot identify every confidential phrase. Never include task prompts, private session data, secrets or personal details. Artifact labels are limited to the first twelve entries. Links are restricted to Genomes AGE issues and the configured repository's pull requests. Clicking a link leaves the offline report.

## Verification and rollback

The Python package owns this read-only projection. The work registry, queue, Auto-Dev receipts and tracker remain authoritative. Run `python -m pytest tests/test_fleet.py -q` and verify the wheel from an isolated installation with the commands above. Check both desktop and phone layouts, stale and missing records, filter behavior and blocked network requests. No service activation, scheduler migration or database upgrade is necessary. To roll back, stop distributing this viewer and restore the previous package through the normal release process. Preserve source receipts.
