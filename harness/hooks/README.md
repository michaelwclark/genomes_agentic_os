# Agentic OS Hooks

These hooks are installed into the visible `hooks/` directory of an Agentic OS root.
Harness-specific config files may call them from Codex, Claude, or another agent
runtime, but the installed OS remains the source of truth for which hooks are
part of the operating contract.

Use `agentic-os hook sync --root ~/agentic_os --target all --apply --backup` to
point active Claude and Codex hook settings directly at this installed hook
directory. Do not copy hook scripts into `~/.claude/hooks` or `~/.codex/hooks`
as a separate source of truth.

## Installed Hooks

| Hook | Event | Purpose |
| --- | --- | --- |
| `session-prayer-start.sh` | `SessionStart` | Commit the session and work to Jesus before startup work begins. |
| `memory-session-start.sh` | `SessionStart` | Inject losmon-memory discipline before work starts. |
| `memory-stop.sh` | `Stop` | Remind agents to capture durable learnings before yielding. |
| `harness-emit-trace.sh` | `Stop` | Fire-and-forget an `AGENT_TRACE` memory record from hook payload metadata. |
| `conversation-auto-log.py` | `Stop` | Write redacted transcript and tool-call sidecars to the routed project or work item. |
| `context-mode-cache-heal.mjs` | `SessionStart` | Repair stale Claude context-mode plugin cache symlinks. |

## Checking trace delivery

The Stop hook returns before the memory request finishes. Inspect the matching
session entry in `~/.local/state/harness/emit-trace.log`. The `async_status`
field records transport status. HTTP 200 can carry a failed tool result.

| `application_status` | Meaning |
| --- | --- |
| `acknowledged` | The matching JSON-RPC response contained a recognized positive tool reply. Verify the marker independently before claiming persistence. |
| `rpc_error`, `tool_error` | The RPC layer or the tool reported an error. |
| `malformed`, `ambiguous` | The response could not establish success. Check the provider before considering any retry. |
| `http_error`, `transport_error`, `not_sent` | HTTP, transfer or local preparation failed. |

A closeout assertion alone cannot prove delivery. An ambiguous response must
not trigger automatic resubmission. The log excludes the request and reply bodies.
