#!/usr/bin/env bash
# harness-emit-trace.sh <agent>
# Reads a Stop hook JSON payload from stdin and emits a non-blocking AGENT_TRACE
# to the local losmon-memory MCP HTTP endpoint. Failures are logged and never
# block hook completion.
set -uo pipefail

MCP_URL="${GENOMES_BRAIN_MCP_URL:-${LOSMON_MEMORY_MCP_URL:-http://127.0.0.1:3155/mcp}}"
LOG_DIR="${HOME}/.local/state/harness"
LOG_FILE="${LOG_DIR}/emit-trace.log"
AGENT="${1:-unknown}"
HOST="$(hostname -s 2>/dev/null || echo "unknown")"
TS="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"

mkdir -p "${LOG_DIR}" 2>/dev/null || true
PAYLOAD="$(cat 2>/dev/null || true)"

SESSION_ID="$(printf '%s' "${PAYLOAD}" | jq -r '.session_id // .sessionId // empty' 2>/dev/null || true)"
TRANSCRIPT="$(printf '%s' "${PAYLOAD}" | jq -r '.transcript_path // .transcriptPath // empty' 2>/dev/null || true)"
CWD="$(printf '%s' "${PAYLOAD}" | jq -r '.cwd // empty' 2>/dev/null || true)"

SESSION_ID="${SESSION_ID:-unknown}"
TRANSCRIPT="${TRANSCRIPT:-}"
CWD="${CWD:-unknown}"

N_TURNS=0
if [[ -n "${TRANSCRIPT}" && "${TRANSCRIPT}" == *.jsonl && -f "${TRANSCRIPT}" ]]; then
  N_TURNS="$(wc -l < "${TRANSCRIPT}" 2>/dev/null | tr -d ' ' || echo 0)"
fi

# CC-383: per-tool-call byte accounting, derived from the transcript we already
# have here. Backgrounded and fully best-effort — telemetry must never delay or
# fail a Stop hook, and stdout below must stay byte-identical.
#
# The interpreter is resolved rather than assumed: bare `python3` is usually the
# system one and cannot import the package, which would make this silently emit
# nothing. Probe candidates and use the first that can actually import it.
resolve_accounting_python() {
  local candidate
  for candidate in \
    "${AGENTIC_OS_PYTHON:-}" \
    python3 \
    "${HOME}/Library/Application Support/AgenticOS"/*/bin/python3 \
    "${HOME}/Library/Application Support/AgenticOS/releases"/*/runtime/bin/python3 \
    "${HOME}/.local/share/uv/tools"/*/bin/python3
  do
    [[ -n "${candidate}" ]] || continue
    command -v "${candidate}" >/dev/null 2>&1 || [[ -x "${candidate}" ]] || continue
    if "${candidate}" -c 'import genomes_agentic_os.tool_byte_accounting' 2>/dev/null; then
      printf '%s' "${candidate}"
      return 0
    fi
  done
  return 1
}

if [[ -n "${TRANSCRIPT}" && -f "${TRANSCRIPT}" ]]; then
  (
    ACCOUNTING_PY="$(resolve_accounting_python || true)"
    if [[ -n "${ACCOUNTING_PY}" ]]; then
      "${ACCOUNTING_PY}" -m genomes_agentic_os.tool_byte_accounting \
        --transcript "${TRANSCRIPT}" \
        --session-id "${SESSION_ID}" \
        --verified-at "${TS}" \
        >> "${LOG_FILE}" 2>&1 || true
    else
      printf '%s tool_byte_accounting skipped: no interpreter could import the package\n' \
        "${TS}" >> "${LOG_FILE}" 2>/dev/null || true
    fi
  ) </dev/null >/dev/null 2>&1 &
  disown 2>/dev/null || true
fi

CONTENT="${HOST}/${AGENT} session ${SESSION_ID} ended ${TS}: cwd=${CWD}, turns=${N_TURNS}, transcript=${TRANSCRIPT:-none}"
PERSONA="${AGENT}-${HOST}"
RPC_BODY="$(jq -n \
  --arg content "${CONTENT}" \
  --arg persona "${PERSONA}" \
  '{
    jsonrpc: "2.0",
    id: 1,
    method: "tools/call",
    params: {
      name: "memory_write",
      arguments: {
        content: $content,
        kindHint: "AGENT_TRACE",
        persona: $persona
      }
    }
  }' 2>/dev/null || true)"

# HTTP success alone says nothing about memory_write. Accept only one matching
# JSON-RPC reply and an explicit positive tool acknowledgement. Unknown success
# formats stay ambiguous. Even an acknowledgement does not prove persistence.
# Neither the response body nor parser diagnostics may enter the hook log.
classify_reply() {
  jq -sr '
    def tool_status:
      if type != "object" or (has("isError") and (.isError | type) != "boolean") then "malformed"
      elif .isError == true or .error != null or .ok == false or .success == false then "tool_error"
      elif (.content | type) != "array"
        or (has("structuredContent") and (.structuredContent | type) != "object")
        or any(.content[]; type != "object" or (.type | type) != "string"
               or (.type == "text" and (.text | type) != "string")) then "malformed"
      elif .structuredContent.ok == false or .structuredContent.success == false
        or .structuredContent.error != null then "tool_error"
      elif (.content | length) == 1 and .content[0].type == "text"
        and (.content[0].text | test("\\A\\s*ok\\s*\\z"; "i"))
        and ((has("structuredContent") | not) or .structuredContent == {"ok": true}) then "acknowledged"
      elif (.content | length) == 0 and .structuredContent == {"ok": true} then "acknowledged"
      else "ambiguous" end;
    if length != 1 or (.[0] | type) != "object" then "malformed"
    else .[0] |
      if .jsonrpc != "2.0" or (has("error") == has("result")) or (has("id") | not) then "malformed"
      elif .id != 1 then "ambiguous"
      elif has("error") then
        if (.error.code | type) == "number" and (.error.message | type) == "string"
        then "rpc_error" else "malformed" end
      else .result | tool_status end
    end
  ' "$1" 2>/dev/null || printf '%s' malformed
}

# Keep session correlation, but never allow metadata to inject status fields.
log_agent="${AGENT//[^a-zA-Z0-9_.:-]/_}"
log_session="${SESSION_ID//[^a-zA-Z0-9_.:-]/_}"
if [[ -n "${RPC_BODY}" ]]; then
  (
    http_status=000
    resp_len=0
    app_status=not_sent
    if tmpfile="$(mktemp 2>/dev/null)"; then
      trap 'rm -f -- "${tmpfile}"' EXIT
      curl_rc=0
      http_status="$(curl -s -m 60 -o "${tmpfile}" -w "%{http_code}" \
        -X POST "${MCP_URL}" \
        -H "Content-Type: application/json" \
        -d "${RPC_BODY}" 2>/dev/null)" || curl_rc=$?
      resp_len="$(wc -c < "${tmpfile}" | tr -d ' ')"
      if (( curl_rc != 0 )); then
        app_status=transport_error
      elif [[ "${http_status}" != 2?? ]]; then
        app_status=http_error
      elif (( resp_len > 65536 )); then
        app_status=ambiguous
      else
        app_status="$(classify_reply "${tmpfile}")"
      fi
    fi
    done_ts="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
    printf '%s agent=%s session=%s async_status=%s resp_bytes=%s application_status=%s\n' \
      "${done_ts}" "${log_agent}" "${log_session}" "${http_status:-000}" "${resp_len}" "${app_status}" \
      >> "${LOG_FILE}" 2>/dev/null || true
  ) </dev/null >/dev/null 2>&1 &
  disown 2>/dev/null || true
  printf '%s agent=%s session=%s dispatched\n' "${TS}" "${log_agent}" "${log_session}" \
    >> "${LOG_FILE}" 2>/dev/null || true
else
  printf '%s agent=%s session=%s async_status=jq_error resp_bytes=0 application_status=not_sent\n' \
    "${TS}" "${log_agent}" "${log_session}" >> "${LOG_FILE}" 2>/dev/null || true
fi

printf '{"hookSpecificOutput":{"hookEventName":"Stop","additionalContext":""}}\n'
exit 0

