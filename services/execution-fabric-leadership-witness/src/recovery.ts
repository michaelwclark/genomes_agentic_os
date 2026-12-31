import { createHash, verify } from "node:crypto";
import { z } from "zod";
import { digestSchema, hostIdSchema } from "./contracts.js";
import type { CandidateRecord, LeadershipState } from "./contracts.js";
import type { WitnessConfig } from "./config.js";

// Admin access alone cannot vouch for the old writer or the restored files.
// The attestor verifies the actual external fence and both manifests off-host.
export const recoveryCheckSchema = z
  .object({
    payload: z
      .string()
      .max(8192)
      .regex(/^[A-Za-z0-9_-]+$/),
    signature: z.string().regex(/^[A-Za-z0-9_-]{86}$/),
  })
  .strict();

const evidenceSchema = z
  .object({
    type: z.literal("execution-fabric-recovery-evidence/v1"),
    clusterId: hostIdSchema,
    leader: hostIdSchema,
    candidate: hostIdSchema,
    epoch: z.number().int().positive().safe(),
    timelineId: z.number().int().positive().safe(),
    upstreamSystemId: z.string().regex(/^[0-9]{1,32}$/),
    configDigest: digestSchema,
    fencedAt: z.string().datetime(),
    issuedAt: z.string().datetime(),
    expiresAt: z.string().datetime(),
    hardFenceReceipt: digestSchema,
    checkpointReceipt: digestSchema,
    checkpointWalPosition: z.number().int().nonnegative().safe(),
    sourceManifest: digestSchema,
    restoredManifest: digestSchema,
    reconciledEffectsReceipt: digestSchema,
  })
  .strict();

export type RecoveryCheck = z.infer<typeof recoveryCheckSchema>;

export type RecoveryAnchor = {
  epoch: number;
  binding: string;
  issuedAt: number;
};

/** Reject inconsistent numeric and textual positions even when local lag is zero. */
function matchesLsn(value: string, checkpoint: number): boolean {
  if (!/^[0-9A-F]{1,8}\/[0-9A-F]{1,8}$/.test(value)) return false;
  const [high, low] = value.split("/");
  return (
    (BigInt("0x" + high) << 32n) + BigInt("0x" + low) === BigInt(checkpoint)
  );
}

/** Evaluate independent recovery evidence only. This path cannot issue authority. */
export function evaluateRecovery(
  config: WitnessConfig,
  state: LeadershipState,
  candidates: CandidateRecord[],
  request: RecoveryCheck,
  now: number,
): { blockers: string[]; anchor?: RecoveryAnchor } {
  const key = config.recoveryAttestorPublicKey;
  if (!key) return { blockers: ["independent_attestor_unconfigured"] };
  if (
    config.standalonePrimaryHostId ||
    state.authorityMode === "standalone_primary"
  ) {
    return { blockers: ["standalone_authority"] };
  }
  const bytes = Buffer.from(request.payload, "base64url");
  if (!verify(null, bytes, key, Buffer.from(request.signature, "base64url"))) {
    return { blockers: ["untrusted_recovery_evidence"] };
  }
  let decoded: unknown;
  try {
    decoded = JSON.parse(bytes.toString("utf8"));
  } catch {
    return { blockers: ["malformed_recovery_evidence"] };
  }
  const parsed = evidenceSchema.safeParse(decoded);
  if (!parsed.success) return { blockers: ["malformed_recovery_evidence"] };
  const evidence = parsed.data;
  const leader = candidates.find((c) => c.candidate === state.currentLeader);
  const replica = candidates.find((c) => c.candidate === evidence.candidate);
  if (
    !leader ||
    !replica ||
    leader === replica ||
    !Object.hasOwn(config.candidateTokens, evidence.candidate) ||
    evidence.clusterId !== config.clusterId ||
    evidence.leader !== state.currentLeader ||
    evidence.epoch !== state.fabricEpoch ||
    evidence.timelineId !== state.timelineId ||
    evidence.upstreamSystemId !== state.upstreamSystemId ||
    evidence.configDigest !== state.configDigest
  ) {
    return { blockers: ["recovery_identity_mismatch"] };
  }

  const blockers: string[] = [];
  const fence = Date.parse(evidence.fencedAt);
  const issued = Date.parse(evidence.issuedAt);
  const expires = Date.parse(evidence.expiresAt);
  const ttl = config.candidateFreshnessSeconds * 1000;
  if (
    !Number.isFinite(Date.parse(leader.observedAt)) ||
    !Number.isFinite(Date.parse(state.updatedAt)) ||
    fence <= Date.parse(leader.observedAt) ||
    fence < Date.parse(state.updatedAt) ||
    now - fence >= ttl ||
    fence > issued ||
    issued > now ||
    expires <= now ||
    expires - issued > ttl
  ) {
    blockers.push("recovery_evidence_out_of_window");
  }
  if (
    leader.observedAtEpoch >=
    Math.floor(now / 1000) - config.candidateFreshnessSeconds
  ) {
    blockers.push("leader_lease_active");
  }
  if (
    !state.leaderBaselineAt ||
    state.leaderWalPosition === null ||
    !Number.isFinite(Date.parse(state.leaderBaselineAt)) ||
    Date.parse(state.leaderBaselineAt) > fence ||
    now - Date.parse(state.leaderBaselineAt) >
      config.leaderBaselineMaxAgeSeconds * 1000 ||
    evidence.checkpointWalPosition < state.leaderWalPosition
  ) {
    blockers.push("checkpoint_not_anchored");
  }
  if (
    !replica.healthy ||
    !replica.inRecovery ||
    replica.receiverState !== "disconnected" ||
    replica.upstreamSystemId !== evidence.upstreamSystemId ||
    replica.timelineId !== evidence.timelineId ||
    replica.configDigest !== evidence.configDigest ||
    replica.replicaLagBytes !== 0 ||
    !matchesLsn(replica.receiveLsn, evidence.checkpointWalPosition) ||
    !matchesLsn(replica.replayLsn, evidence.checkpointWalPosition) ||
    replica.receiveWalPosition !== evidence.checkpointWalPosition ||
    replica.replayWalPosition !== evidence.checkpointWalPosition ||
    [replica.observedAt, replica.lagMeasuredAt].some((value) => {
      const time = Date.parse(value);
      return (
        !Number.isFinite(time) ||
        time < fence ||
        time > issued ||
        now - time >= ttl
      );
    })
  ) {
    blockers.push("replica_checkpoint_mismatch");
  }
  if (evidence.sourceManifest !== evidence.restoredManifest) {
    blockers.push("artifact_manifest_mismatch");
  }
  // One incident per authority epoch. A later, freshly verified observation
  // may renew the same facts but must never authorize a competing recovery.
  const { issuedAt: _, expiresAt: __, ...binding } = evidence;
  return {
    blockers,
    anchor: {
      epoch: evidence.epoch,
      binding: createHash("sha256")
        .update(JSON.stringify(binding))
        .digest("hex"),
      issuedAt: issued,
    },
  };
}
