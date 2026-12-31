import { describe, expect, it } from "vitest";
import { generateKeyPairSync, sign } from "node:crypto";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SqliteWitnessStore } from "../src/sqlite-store.js";
import type { WitnessConfig } from "../src/config.js";
import { buildServer } from "../src/server.js";
import { InMemoryWitnessStore } from "../src/store.js";
import { LeadershipWitness } from "../src/witness.js";

const signingKeys = generateKeyPairSync("ed25519");
const config: WitnessConfig = {
  host: "127.0.0.1",
  port: 3195,
  witnessHostId: "witness-1",
  clusterId: "test-fabric",
  stateFile: "/tmp/test-witness.sqlite3",
  bootstrapOnce: false,
  processLeaseSeconds: 30,
  initialLeader: "genomesbox",
  initialTimelineId: 1,
  initialConfigDigest: "a".repeat(64),
  maxReplicaLagBytes: 100,
  candidateFreshnessSeconds: 90,
  leaderBaselineMaxAgeSeconds: 300,
  planTtlSeconds: 900,
  maxReportSkewSeconds: 30,
  readerToken: "reader-token-000000000000000000000",
  candidateTokens: {
    genomesbox: "genomesbox-token-000000000000000000",
    bigmac: "bigmac-token-0000000000000000000000",
  },
  adminToken: "admin-token-0000000000000000000000",
  signingPrivateKey: signingKeys.privateKey
    .export({
      type: "pkcs8",
      format: "pem",
    })
    .toString(),
  logLevel: "silent",
};

async function fixture() {
  const witness = new LeadershipWitness(config, new InMemoryWitnessStore());
  await witness.initialize();
  return buildServer(config, witness);
}

describe("leadership HTTP contract", () => {
  it("keeps liveness and readiness unauthenticated", async () => {
    const server = await fixture();
    expect(
      (await server.inject({ method: "GET", url: "/healthz" })).statusCode,
    ).toBe(200);
    expect(
      (await server.inject({ method: "GET", url: "/readyz" })).statusCode,
    ).toBe(200);
    await server.close();
  });

  it("publishes the config-digest prepare/commit contract", async () => {
    const server = await fixture();
    const response = await server.inject({
      method: "GET",
      url: "/openapi.json",
    });
    expect(response.statusCode).toBe(200);
    const document = response.json();
    expect(
      document.paths[
        "/api/v1/admin/leadership/config-digest-rotations/prepare"
      ].post,
    ).toMatchObject({
      operationId: "prepareLeadershipConfigDigestRotation",
      requestBody: {
        required: true,
        content: {
          "application/json": {
            schema: {
              $ref: "#/components/schemas/ConfigDigestRotationRequest",
            },
          },
        },
      },
    });
    expect(
      document.paths[
        "/api/v1/admin/leadership/config-digest-rotations/commit"
      ].post.requestBody.content["application/json"].schema.$ref,
    ).toBe("#/components/schemas/ConfigDigestRotationCommitRequest");
    expect(
      document.paths[
        "/api/v1/admin/leadership/config-digest-rotations/abort"
      ].post.requestBody.content["application/json"].schema.$ref,
    ).toBe("#/components/schemas/ConfigDigestRotationAbortRequest");
    expect(
      document.paths[
        "/api/v1/admin/leadership/config-digest-rotations/{rotationId}/abort"
      ].get.responses["200"].content["application/json"].schema.$ref,
    ).toBe("#/components/schemas/ConfigDigestRotationAbortReceipt");
    expect(
      document.paths[
        "/api/v1/admin/leadership/config-digest-rotations/{rotationId}"
      ].get.responses["200"].content["application/json"].schema.$ref,
    ).toBe("#/components/schemas/ConfigDigestRotationReceipt");
    expect(
      document.components.schemas.ConfigDigestRotationRequest.required,
    ).toEqual([
      "rotationId",
      "expectedLeader",
      "expectedEpoch",
      "expectedCurrentDigest",
      "candidateDigest",
    ]);
    expect(
      document.components.schemas.CandidateUpdate.properties,
    ).toHaveProperty("policyCandidateDigest");
    expect(
      document.components.schemas.ConfigDigestRotationOperatorOverride.properties.actor.pattern,
    ).toBe("^[a-zA-Z0-9._:-]{1,128}$");
    await server.close();
  });

  it("fails closed for every leadership API route", async () => {
    const server = await fixture();
    const response = await server.inject({
      method: "GET",
      url: "/api/v1/admin/leadership/status",
    });
    expect(response.statusCode).toBe(401);
    expect(response.headers["www-authenticate"]).toContain('scope="reader"');
    await server.close();
  });

  it("accepts the exact admin bearer and validates candidate reports", async () => {
    const server = await fixture();
    const status = await server.inject({
      method: "GET",
      url: "/api/v1/admin/leadership/status",
      headers: { authorization: `Bearer ${config.readerToken}` },
    });
    expect(status.statusCode).toBe(200);
    expect(status.json().fabricEpoch).toBe(1);

    const invalid = await server.inject({
      method: "PUT",
      url: "/api/v1/admin/leadership/candidates/bigmac",
      headers: {
        authorization: `Bearer ${config.candidateTokens.bigmac}`,
      },
      payload: {
        healthy: true,
        replicaLagBytes: -1,
        configDigest: config.initialConfigDigest,
      },
    });
    expect(invalid.statusCode).toBe(400);
    await server.close();
  });

  it("does not let readers, admins, or another host impersonate a candidate", async () => {
    const server = await fixture();
    for (const token of [
      config.readerToken,
      config.adminToken,
      config.candidateTokens.genomesbox,
    ]) {
      const response = await server.inject({
        method: "PUT",
        url: "/api/v1/admin/leadership/candidates/bigmac",
        headers: { authorization: `Bearer ${token}` },
        payload: {},
      });
      expect(response.statusCode).toBe(401);
      expect(response.headers["www-authenticate"]).toContain(
        'scope="candidate:bigmac"',
      );
    }
    const promotedWithReader = await server.inject({
      method: "POST",
      url: "/api/v1/admin/leadership/promote",
      headers: { authorization: `Bearer ${config.readerToken}` },
      payload: {},
    });
    expect(promotedWithReader.statusCode).toBe(401);
    await server.close();
  });

  it("exposes admin-only prepare/commit with discovery and durable receipt readback", async () => {
    const server = await fixture();
    const observedAt = new Date().toISOString();
    const report = (
      candidate: "genomesbox" | "bigmac",
      configDigest: string,
      policyCandidateDigest?: string,
    ) => ({
      healthy: true,
      inRecovery: candidate !== "genomesbox",
      timelineId: 1,
      receiveLsn: "0/100",
      replayLsn: "0/100",
      receiveWalPosition: 1_000,
      replayWalPosition: 1_000,
      replicaLagBytes: 0,
      lagMeasuredAt: observedAt,
      upstreamSystemId: "7600000000000000000",
      receiverState:
        candidate === "genomesbox" ? "not_applicable" : "streaming",
      lastMessageAt: observedAt,
      configDigest,
      ...(policyCandidateDigest ? { policyCandidateDigest } : {}),
      observedAt,
    });
    const publish = async (
      candidate: "genomesbox" | "bigmac",
      configDigest: string,
      policyCandidateDigest?: string,
    ) =>
      server.inject({
        method: "PUT",
        url: `/api/v1/admin/leadership/candidates/${candidate}`,
        headers: {
          authorization: `Bearer ${config.candidateTokens[candidate]}`,
        },
        payload: report(candidate, configDigest, policyCandidateDigest),
      });

    expect(
      (await publish("genomesbox", config.initialConfigDigest)).statusCode,
    ).toBe(200);
    const candidateDigest = "b".repeat(64);
    expect(
      (
        await publish(
          "genomesbox",
          config.initialConfigDigest,
          candidateDigest,
        )
      ).statusCode,
    ).toBe(200);
    expect(
      (
        await publish("bigmac", config.initialConfigDigest, candidateDigest)
      ).statusCode,
    ).toBe(200);

    const rotationId = "00000000-0000-4000-8000-000000000201";
    const payload = {
      rotationId,
      expectedLeader: "genomesbox",
      expectedEpoch: 1,
      expectedCurrentDigest: config.initialConfigDigest,
      candidateDigest,
    };
    const unauthorized = await server.inject({
      method: "POST",
      url: "/api/v1/admin/leadership/config-digest-rotations/prepare",
      headers: { authorization: `Bearer ${config.readerToken}` },
      payload,
    });
    expect(unauthorized.statusCode).toBe(401);
    const invalid = await server.inject({
      method: "POST",
      url: "/api/v1/admin/leadership/config-digest-rotations/prepare",
      headers: { authorization: `Bearer ${config.adminToken}` },
      payload: {
        ...payload,
        candidateDigest: config.initialConfigDigest,
      },
    });
    expect(invalid.statusCode).toBe(400);

    const removedUnsafeEndpoint = await server.inject({
      method: "POST",
      url: "/api/v1/admin/leadership/config-digest-rotations",
      headers: { authorization: `Bearer ${config.adminToken}` },
      payload,
    });
    expect(removedUnsafeEndpoint.statusCode).toBe(404);

    const prepared = await server.inject({
      method: "POST",
      url: "/api/v1/admin/leadership/config-digest-rotations/prepare",
      headers: { authorization: `Bearer ${config.adminToken}` },
      payload,
    });
    expect(prepared.statusCode).toBe(200);
    expect(prepared.json()).toMatchObject({
      rotationId,
      decision: "config_digest_rotation_prepared",
      expectedLeader: "genomesbox",
      expectedEpoch: 1,
      candidateDigest,
    });
    const prepareReplay = await server.inject({
      method: "POST",
      url: "/api/v1/admin/leadership/config-digest-rotations/prepare",
      headers: { authorization: `Bearer ${config.adminToken}` },
      payload,
    });
    expect(prepareReplay.statusCode).toBe(200);
    expect(prepareReplay.json()).toEqual(prepared.json());

    const preparationReadback = await server.inject({
      method: "GET",
      url: `/api/v1/admin/leadership/config-digest-rotations/${rotationId}/preparation`,
      headers: { authorization: `Bearer ${config.adminToken}` },
    });
    expect(preparationReadback.statusCode).toBe(200);
    expect(preparationReadback.json()).toEqual(prepared.json());
    const discover = await server.inject({
      method: "GET",
      url: "/api/v1/admin/leadership/status",
      headers: { authorization: `Bearer ${config.readerToken}` },
    });
    expect(discover.json().pendingConfigDigestRotations).toEqual([
      { ...prepared.json(), expired: false },
    ]);

    const commitPayload = {
      rotationId,
      preparationToken: prepared.json().preparationToken,
    };
    const prematureCommit = await server.inject({
      method: "POST",
      url: "/api/v1/admin/leadership/config-digest-rotations/commit",
      headers: { authorization: `Bearer ${config.adminToken}` },
      payload: commitPayload,
    });
    expect(prematureCommit.statusCode).toBe(409);
    expect(
      (await publish("bigmac", candidateDigest)).statusCode,
    ).toBe(200);
    const rotated = await server.inject({
      method: "POST",
      url: "/api/v1/admin/leadership/config-digest-rotations/commit",
      headers: { authorization: `Bearer ${config.adminToken}` },
      payload: commitPayload,
    });
    expect(rotated.statusCode).toBe(200);
    expect(rotated.json()).toMatchObject({
      rotationId,
      currentLeader: "genomesbox",
      fabricEpoch: 1,
      configDigest: candidateDigest,
      preparationTokenHash: prepared.json().preparationTokenHash,
    });
    const commitReplay = await server.inject({
      method: "POST",
      url: "/api/v1/admin/leadership/config-digest-rotations/commit",
      headers: { authorization: `Bearer ${config.adminToken}` },
      payload: commitPayload,
    });
    expect(commitReplay.statusCode).toBe(200);
    expect(commitReplay.json()).toEqual(rotated.json());

    const readback = await server.inject({
      method: "GET",
      url: `/api/v1/admin/leadership/config-digest-rotations/${rotationId}`,
      headers: { authorization: `Bearer ${config.adminToken}` },
    });
    expect(readback.statusCode).toBe(200);
    expect(readback.json()).toEqual(rotated.json());
    const consumedPreparation = await server.inject({
      method: "GET",
      url: `/api/v1/admin/leadership/config-digest-rotations/${rotationId}/preparation`,
      headers: { authorization: `Bearer ${config.adminToken}` },
    });
    expect(consumedPreparation.statusCode).toBe(404);
    const missing = await server.inject({
      method: "GET",
      url: "/api/v1/admin/leadership/config-digest-rotations/00000000-0000-4000-8000-000000000999",
      headers: { authorization: `Bearer ${config.adminToken}` },
    });
    expect(missing.statusCode).toBe(404);
    await server.close();
  });
});

describe("disconnected recovery evidence", () => {
  const attestor = generateKeyPairSync("ed25519");
  const url = "/api/v1/admin/leadership/recovery-preflight";
  const headers = { authorization: "Bearer " + config.adminToken };
  const start = Date.parse("2026-12-30T20:00:00.000Z");
  const at = (seconds: number) => new Date(start + seconds * 1000).toISOString();
  const options = {
    ...config,
    allowDegradedPrimary: true,
    recoveryAttestorPublicKey: attestor.publicKey,
    candidateTokens: { ...config.candidateTokens, third: "e".repeat(32) },
  };
  const evidence = {
    type: "execution-fabric-recovery-evidence/v1",
    clusterId: config.clusterId,
    leader: config.initialLeader,
    candidate: "bigmac",
    epoch: 1,
    timelineId: 1,
    upstreamSystemId: "7600000000000000000",
    configDigest: config.initialConfigDigest,
    fencedAt: at(92),
    issuedAt: at(95),
    expiresAt: at(145),
    hardFenceReceipt: "1".repeat(64),
    checkpointReceipt: "2".repeat(64),
    checkpointWalPosition: 1000,
    sourceManifest: "3".repeat(64),
    restoredManifest: "3".repeat(64),
    reconciledEffectsReceipt: "4".repeat(64),
  };
  function signed(overrides: Record<string, unknown> = {}, signer = attestor) {
    const bytes = Buffer.from(JSON.stringify({ ...evidence, ...overrides }));
    return {
      payload: bytes.toString("base64url"),
      signature: sign(null, bytes, signer.privateKey).toString("base64url"),
    };
  }

  async function setup(store = new InMemoryWitnessStore()) {
    let now = start;
    const witness = new LeadershipWitness(options, store, { now: () => new Date(now) });
    await witness.initialize();
    const fields = {
      healthy: true,
      timelineId: 1,
      receiveLsn: "0/3E8",
      replayLsn: "0/3E8",
      receiveWalPosition: 1000,
      replayWalPosition: 1000,
      replicaLagBytes: 0,
      upstreamSystemId: evidence.upstreamSystemId,
      lastMessageAt: at(0),
      configDigest: evidence.configDigest,
    };
    await witness.updateCandidate("genomesbox", {
      ...fields, inRecovery: false, receiverState: "not_applicable", lagMeasuredAt: at(0),
    });
    now = Date.parse(at(93));
    for (const candidate of ["bigmac", "third"]) {
      await witness.updateCandidate(candidate, {
        ...fields, inRecovery: true, receiverState: "disconnected", lagMeasuredAt: at(93),
      });
    }
    now = Date.parse(at(96));
    return { server: buildServer(options, witness), witness, store };
  }

  it("retains a hold after authenticated preflight and rejects a replay across restart", async () => {
    const file = join(mkdtempSync(join(tmpdir(), "witness-check-")), "test.sqlite3");
    const { server, store } = await setup(new SqliteWitnessStore(file, config.clusterId, {
      allowInitialBootstrap: true,
    }));
    const request = { method: "POST" as const, headers, url, payload: signed() };
    const before = await store.getState();
    try {
      const denied = await server.inject({ ...request, headers: { authorization: "Bearer " + config.readerToken } });
      expect(denied.statusCode).toBe(401);
      const malformed = await server.inject({ ...request, payload: { approval: true } });
      expect(malformed.statusCode).toBe(400);
      const accepted = await server.inject(request);
      expect(accepted.statusCode).toBe(200);
      expect(accepted.json()).toMatchObject({
        decision: "held", evidenceVerified: true, promotionAllowed: false, blockers: [],
      });
      expect(accepted.json()).not.toHaveProperty("fenceToken");
      const promote = await server.inject({
        method: "POST",
        url: "/api/v1/admin/leadership/promote",
        headers,
        payload: {
          promotionId: "00000000-0000-4000-8000-000000000201",
          candidate: "bigmac",
          expectedLeader: "genomesbox",
          expectedEpoch: 1,
          incidentDigest: "a".repeat(64),
          authorityMode: "degraded_primary",
          degradedDurationSeconds: 600,
        },
      });
      expect(promote.statusCode).toBe(409);
      expect(promote.json().message).toContain("wal_receiver_not_streaming");
      expect(await store.getState()).toEqual(before);
    } finally {
      await server.close();
      await store.close();
    }
    const reopened = new SqliteWitnessStore(file, config.clusterId);
    const restarted = new LeadershipWitness(options, reopened, { now: () => new Date(at(98)) });
    try {
      expect((await restarted.recoveryPreflight(request.payload)).blockers)
        .toEqual(["replayed_recovery_evidence"]);
      expect(await reopened.getState()).toEqual(before);
      const audit = await reopened.listAudit(2);
      expect(audit.map(a => a.eventType)).toEqual(["recovery_preflight", "recovery_preflight"]);
      expect(JSON.stringify(audit)).not.toContain(request.payload.payload);
    } finally {
      await reopened.close();
    }
  });

  it("rejects unsigned, self-issued, stale, mismatched and incomplete statements", async () => {
    const { server, store, witness } = await setup();
    const before = await store.getState();
    try {
      const unconfigured = new LeadershipWitness(config, store);
      expect((await unconfigured.recoveryPreflight(signed())).blockers)
        .toEqual(["independent_attestor_unconfigured"]);
      expect((await witness.recoveryPreflight(signed({}, signingKeys))).blockers)
        .toEqual(["untrusted_recovery_evidence"]);
      for (const overrides of [
        { hardFenceReceipt: undefined }, { checkpointReceipt: undefined },
        { reconciledEffectsReceipt: undefined }, { restoredManifest: "7".repeat(64) },
        { epoch: 2 }, { upstreamSystemId: "2" }, { timelineId: 2 }, { clusterId: "other" },
        { checkpointWalPosition: 1001 }, { checkpointWalPosition: 999 },
        { expiresAt: at(96) }, { fencedAt: at(1) }, { issuedAt: at(100) },
        { candidate: evidence.leader }, { configDigest: "6".repeat(64) },
      ]) {
        const result = await server.inject({ method: "POST", headers, url, payload: signed(overrides) });
        expect(result.statusCode).toBe(409);
        expect(result.json()).toMatchObject({ decision: "held", evidenceVerified: false });
      }
      expect(await store.getState()).toEqual(before);
    } finally {
      await server.close();
    }
  });

  it("refuses contradictory WAL data and a changed snapshot before the audit commits", async () => {
    const { server, store, witness } = await setup();
    try {
      const current = (await store.listCandidates()).find(c => c.candidate === "bigmac")!;
      const { candidate, observedAtEpoch: _, ...update } = current;
      const record = store.recordRecoveryCheck.bind(store);
      store.recordRecoveryCheck = async (...args) => {
        await witness.updateCandidate(candidate, { ...update, receiveLsn: "0/3E9" });
        return record(...args);
      };
      expect((await witness.recoveryPreflight(signed())).blockers)
        .toEqual(["recovery_snapshot_changed"]);
      expect((await witness.recoveryPreflight(signed())).blockers)
        .toEqual(["replica_checkpoint_mismatch"]);
    } finally {
      await server.close();
    }
  });

  it("serializes competing candidate evidence without authorizing either host", async () => {
    const { witness, server } = await setup();
    try {
      const replies = await Promise.all(["bigmac", "third"].map(candidate =>
        witness.recoveryPreflight(signed({ candidate })),
      ));
      expect(replies.filter(r => r.evidenceVerified)).toHaveLength(1);
      expect(replies.flatMap(r => r.blockers)).toEqual(["conflicting_recovery_evidence"]);
      expect(replies.every(r => !r.promotionAllowed)).toBe(true);
      expect(await witness.status()).toMatchObject({ currentLeader: "genomesbox", fabricEpoch: 1 });
    } finally {
      await server.close();
    }
  });
});
