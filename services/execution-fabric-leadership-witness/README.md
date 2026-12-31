# Execution Fabric Leadership Witness

This service is the independent arbiter for Execution Fabric leadership. Its
canonical runtime is a digest-pinned OCI image on a declared host outside both
leadership candidates. The default durable store is local SQLite in a mounted
volume. The release artifact contains no cloud-provider runtime or deployment
adapter.

Two candidate hosts cannot safely decide which one should lead after a
partition. If no independent witness host exists, configure
`WITNESS_MODE=manual_fail_closed`: no witness starts, automatic promotion stays
disabled, and the topology makes no split-brain-safety claim.

## Safety guarantees

- The service binds to the exact `WITNESS_TAILSCALE_IP`; there is no wildcard
  bind default. The portable runner uses the host network and verifies the
  address belongs to the declared witness host before activation.
- `WITNESS_HOST_ID` must differ from every candidate identity. Candidate-token
  configuration must name at least two unique candidates and exclude the
  witness host.
- Status uses the read-only bearer token in `WITNESS_READER_TOKEN_FILE`.
  Candidate reports use the exact host-scoped token from
  `WITNESS_CANDIDATE_TOKENS_FILE`. Promotion, failback, and audit use the
  operator token in `WITNESS_ADMIN_TOKEN_FILE`.
- Reader, candidate, admin, and Ed25519 signing credentials are distinct and
  file-backed. The private signing key exists only in the independent witness;
  control planes and gateways receive only the public key.
- Promotion requires the expected leader and epoch, expiry of the current
  leader's complete proof-lease window, and a fresh healthy candidate inside
  the configured replica-lag, timeline, WAL, and config-digest bounds.
- Each promotion uses a caller-owned `promotionId`, increments the epoch exactly
  once, and atomically stores an identity-bound signed fence receipt. Exact
  replays and receipt lookup recover a lost API response without a second CAS.
- Failback is always manual. Its short-lived one-use plan is bound to a
  separately recorded operator approval and consumed atomically.
- Policy rotation is prepare/commit and fail-closed. A fresh, healthy,
  non-leader streaming candidate must prove the candidate digest was replayed
  from PostgreSQL on the prepared timeline and upstream system.
- SQLite mutations commit the complete state and immutable audit stream under
  `BEGIN IMMEDIATE`, WAL, and `synchronous=FULL` before an API mutation returns.
  The numeric container identity alone can access the mounted state and copied
  secrets. A renewable storage lease fences duplicate or paused processes.
- First startup requires `WITNESS_BOOTSTRAP_ONCE=true`. Initialization writes a
  cluster-bound sentinel and verified recovery backup. A missing database,
  sentinel, backup, corrupt file, or stale local version fails readiness closed.

## Storage

The provider-neutral default is:

```text
WITNESS_STATE_FILE=/var/lib/execution-fabric-witness/witness.sqlite3
WITNESS_BOOTSTRAP_ONCE=true
```

Mount `/var/lib/execution-fabric-witness` on durable host storage and back up
the database, `.initialized` sentinel, and `.backup` recovery copy as one
authority set. Restore never becomes authoritative merely
because a file exists: verify the last leader, epoch, audit tail, candidate
configuration, public key, and drill receipt before reconnecting candidates.

## API

| Method | Route | Credential | Purpose |
| --- | --- | --- | --- |
| `GET` | `/healthz` | none | Process liveness only |
| `GET` | `/readyz` | none | Durable-store readback readiness |
| `GET` | `/openapi.json` | none | Versioned contract |
| `GET` | `/api/v1/admin/leadership/status` | Reader | Leader, epoch, candidates, promotion gate |
| `PUT` | `/api/v1/admin/leadership/candidates/{candidate}` | Matching candidate | Measured replication and config observation |
| `POST` | `/api/v1/admin/leadership/recovery-preflight` | Admin | Check disconnected recovery evidence and persist the result with no authority transfer |
| `POST` | `/api/v1/admin/leadership/promote` | Admin | Idempotent conditional promotion |
| `GET` | `/api/v1/admin/leadership/promotions/{promotionId}` | Admin | Crash/retry receipt lookup |
| `POST` | `/api/v1/admin/leadership/config-digest-rotations/prepare` | Admin | Prepare fenced policy rotation |
| `POST` | `/api/v1/admin/leadership/config-digest-rotations/commit` | Admin | Commit from causal standby proof |
| `POST` | `/api/v1/admin/leadership/config-digest-rotations/abort` | Admin | Resolve expired pre-database preparation |
| `POST` | `/api/v1/admin/leadership/failback-plan` | Admin | Create short-lived manual plan |
| `POST` | `/api/v1/admin/leadership/failback-commit` | Admin | Consume approval-bound failback |
| `GET` | `/api/v1/admin/leadership/audit` | Admin | Durable audit history |

All state-changing receipts use
`apiVersion: execution-fabric-leadership/v1`. Status responses carry a
short-lived signed leadership proof. Consumers verify cluster, leader, epoch,
receipt ID, expiry, policy digest, and Ed25519 signature before admitting work.

## Disconnected standby recovery

A status poll cannot extend the last leader observation. The signed proof
expires at the earliest of the observation deadline, the signing lifetime,
and any degraded authority deadline. With no leader report or a stale report,
multi-host status remains readable with an expired proof. Standalone primary
status rejects renewal with HTTP 409. Consumers must verify expiry on every
mutation. A lost witness storage lease stops proof issuance.
Do not shorten the configured freshness interval on a running cluster. During
an upgrade or rollback, hold writers until all prior proofs have expired.

Promotion and manual failback require **more than 30 seconds** left on the
signed proof immediately before the store commit. Both installers use
`fabric_api_post` in `installers/execution-fabric/bin/_lib.sh` with a 30-second
request timeout. The reserve allows for response delivery and local verification.
`verify-leadership-receipt.mjs` rejects equality at expiry. The reserve never
shortens the old leader's lease or extends the new proof. If time runs short,
the witness rejects the transfer before changing the epoch or consuming the
plan. Obtain a fresh streaming report and recheck the plan and approval.
A freshness interval of 30 seconds or less prevents transfers.

The reserve cannot cover arbitrary delays or clock skew. Promotion replay
returns the original receipt even after restart. If verification fails, keep
writers held and reconcile the witness epoch and database roles before recovery.

The recovery preflight is an optional diagnostic for a disconnected replica.
It never changes the epoch, releases work, or substitutes for streaming
replication. Without independent evidence, hold the writers. Restore streaming
and repeat eligibility checks before considering a transfer. For a returning
host, use the existing authorized reseed, fresh eligibility report, failback
plan and explicit approval sequence.

### Evidence contract

An independent verifier outside both candidates must check the old writer's
hard fence, the final durable PostgreSQL checkpoint, the artifact manifests
and previous external effect receipts. Quarantine unresolved effects. Sign
only after those checks pass. The witness checks the attestation and local
measurements. It cannot inspect the physical fence itself. This service ships
no external verifier and generates no credentials. Its optional
`WITNESS_RECOVERY_ATTESTOR_PUBLIC_KEY_FILE` must contain the verifier's PEM
Ed25519 public key, distinct from the witness key. Leave it unset to refuse
all recovery checks. The existing installer does not provision this mount.

Send an admin-authenticated JSON object containing unpadded base64url
`payload` and `signature`. Sign the original UTF-8 JSON bytes with Ed25519
before encoding. The strict payload in `src/recovery.ts` contains these fields.

- `type` equals `execution-fabric-recovery-evidence/v1`. Bind `clusterId`,
  `leader`, `candidate`, `epoch`, `timelineId`, `upstreamSystemId` and `configDigest`
  to the current witness state.
- Supply UTC `fencedAt`, `issuedAt` and `expiresAt`. The fence must follow the
  last leader observation. Collect the disconnected replica measurement after
  fencing and before signing. Both the fence age and signed lifetime must fit
  the configured freshness window. The old lease must have expired.
- Supply SHA-256 digests of `hardFenceReceipt`, `checkpointReceipt`,
  `reconciledEffectsReceipt`, `sourceManifest` and `restoredManifest`.
  The manifests must match. Set `checkpointWalPosition` to the final byte
  position, at least the accepted fresh leader baseline and equal to the
  replica's receive and replay positions, including both LSN strings.

HTTP 200 means the evidence matched. HTTP 409 returns the reason for refusal.
Both outcomes record a redacted audit receipt and return `decision=held`,
`promotionAllowed=false`. The optional SQLite snapshot field `recoveryAnchor`
binds one recovery to the epoch. Replays and conflicting targets are refused
across restarts. A newer signature can confirm only the same facts.
To withdraw this feature, keep producers held, preserve the database,
sentinel and backup together, and remove the optional key from the next
approved configuration. Do not roll back the witness database or epoch.
The default one-hour degraded cap remains in force unless explicitly changed.
The test-only two-hour policy does not authorize live degraded operation.

## Development

```bash
npm ci
npm run typecheck
npm test
npm run build
npm audit --audit-level=moderate
```

The portable installer, preflight, health monitor, alert path, and operations
runbook live under `deploy/execution-fabric/witness/`.
