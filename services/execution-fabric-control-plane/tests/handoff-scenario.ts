import { randomUUID } from "node:crypto";
import assert from "node:assert/strict";
import type pg from "pg";
import { handoffCapability, type Assignment } from "../src/contracts.js";
import type { DeliveryPort } from "../src/delivery.js";
import { ExecutionFabric } from "../src/fabric.js";
import { ConflictError, FencedError, PostgresLedger } from "../src/ledger.js";
import { createTestPolicy } from "./policy-fixture.js";

// Run only against the integration fixture's fresh, empty database.
export async function exerciseHandoff(pool: pg.Pool, delivery: DeliveryPort) {
  const { policy } = createTestPolicy(({ execution_fabric: config }) => {
    const route = config.task_routes[0];
    route.execution.allowed_host_ids = ["host-a", "host-b"];
    route.payload = {
      additional_properties: false, required: ["work_item_id"],
      properties: { work_item_id: { type: "string" } },
    };
    config.worker_pools[0].capabilities.push(handoffCapability);
  });
  const ledger = new PostgresLedger(pool, 45);
  const fabric = new ExecutionFabric(ledger, delivery, 120, 0, policy);
  await pool.query("UPDATE fabric_state SET policy_fingerprint=NULL WHERE singleton");
  await fabric.ready();
  const workId = "AGE-290";
  const capabilities = ["test.run", handoffCapability];
  const submit = (key: string) => fabric.admit({
    namespace: "handoff", queue: "code", taskType: "example.run", idempotencyKey: key,
    payload: { work_item_id: workId }, requiredCapabilities: capabilities, maxAttempts: 3,
  });
  const register = async (hostId: string) => {
    const workerId = randomUUID();
    const { registrationToken } = await fabric.registerWorker({
      bootstrapId: workerId, workerId, hostId, queues: ["code"], capabilities,
      maxConcurrency: 1, metadata: {},
    });
    return {
      claim: () => fabric.claim({ workerId, registrationToken, queues: ["code"], capabilities, waitMs: 0 }),
      proof: (assignment: Assignment) => ({
        workerId, leaseToken: assignment.leaseToken, fabricEpoch: assignment.fabricEpoch,
      }),
    };
  };
  const key = randomUUID();
  const admission = await submit(key);
  assert.equal((await submit(key)).admitted, false);
  const pinnedOut = await register("ineligible");
  assert.equal(await pinnedOut.claim(), null);
  assert.equal((await ledger.getTask(admission.task.id))?.attemptCount, 0);
  const a = await register("host-a");
  const first = await a.claim();
  assert(first);
  const checkpoint = {
    version: 1, workId, commit: "b".repeat(40), stage: "validation",
    planDigest: "c".repeat(64), effectState: "outbox_only" as const,
  };
  const save = (version: number, stage = checkpoint.stage) => fabric.checkpoint(first.attemptId, {
    ...a.proof(first), checkpoint: { ...checkpoint, version, stage },
  });
  const receipt = await save(1);
  assert.deepEqual(await save(1), receipt);
  await assert.rejects(save(1, "conflict"), ConflictError);
  await assert.rejects(save(3), ConflictError);
  await assert.rejects(fabric.checkpoint(first.attemptId, {
    ...a.proof(first), checkpoint: { ...checkpoint, version: 2, commit: "0".repeat(40) },
  }), ConflictError);
  await assert.rejects(fabric.checkpoint(first.attemptId, {
    ...a.proof(first), fabricEpoch: first.fabricEpoch + 1, checkpoint,
  }), FencedError);
  await assert.rejects(fabric.checkpoint(first.attemptId, {
    ...a.proof(first), checkpoint: { ...checkpoint, workId: "wrong" },
  }), ConflictError);
  await pool.query("UPDATE fabric_attempts SET lease_expires_at=now()-interval '1 second' WHERE id=$1",
    [first.attemptId]);
  await assert.rejects(save(2), FencedError);
  assert.equal((await ledger.reconcileExpired()).expiredRequeued, 1);
  await pool.query("UPDATE fabric_tasks SET available_at=now() WHERE id=$1", [first.task.id]);
  const b = await register("host-b");
  const second = await b.claim();
  assert(second);
  assert.equal(second.task.id, first.task.id);
  assert.deepEqual(second.checkpoint, receipt);
  const effects = [{
    effectKey: key, effectType: "example.effect", payload: {}, maxAttempts: 2, baseBackoffSeconds: 1,
  }];
  await assert.rejects(fabric.complete(first.attemptId, {
    ...a.proof(first), result: { checkpointVersion: 1 }, effects,
  }), FencedError);
  await assert.rejects(fabric.complete(second.attemptId, {
    ...b.proof(second), result: { checkpointVersion: 1 }, effects,
  }), ConflictError);
  await fabric.checkpoint(second.attemptId, {
    ...b.proof(second), checkpoint: { ...checkpoint, version: 2, stage: "validated" },
  });
  const finish = () => fabric.complete(second.attemptId, {
    ...b.proof(second), result: { checkpointVersion: 2 }, effects,
  });
  assert.equal((await finish()).status, "succeeded");
  await assert.rejects(finish(), FencedError);
  const counts = await pool.query(
    `SELECT (SELECT count(*)::int FROM fabric_effect_outbox WHERE task_id=$1::uuid) AS effects,
            (SELECT count(*)::int FROM fabric_events WHERE aggregate_id=$1::text
             AND event_type='task.succeeded') AS finished`,
    [first.task.id],
  );
  assert.deepEqual(counts.rows[0], { effects: 1, finished: 1 });

  // Simulate an inconsistent restore: an old completion was requeued but
  // provider evidence survived. No checkout or new effect may be started.
  await pool.query("UPDATE fabric_tasks SET status='queued', available_at=now() WHERE id=$1",
    [first.task.id]);
  const restored = await b.claim();
  assert(restored);
  const quarantined = await fabric.checkpoint(restored.attemptId, {
    ...b.proof(restored), checkpoint: { ...checkpoint, version: 3 },
  });
  assert.equal(quarantined.effectState, "uncertain");
  assert.equal((await ledger.getTask(first.task.id))?.status, "dead_lettered");
  assert.equal((await pool.query("SELECT id FROM fabric_effect_outbox WHERE task_id=$1", [first.task.id])).rowCount, 1);

  await submit(randomUUID());
  const unknown = await b.claim();
  assert(unknown);
  await fabric.checkpoint(unknown.attemptId, {
    ...b.proof(unknown), checkpoint: { ...checkpoint, effectState: "uncertain" },
  });
  const blocked = await ledger.getTask(unknown.task.id);
  assert.equal(blocked?.status, "dead_lettered");
  assert.equal(blocked?.lastErrorCode, "effect_reconciliation_required");
  assert.equal(await b.claim(), null);
}
