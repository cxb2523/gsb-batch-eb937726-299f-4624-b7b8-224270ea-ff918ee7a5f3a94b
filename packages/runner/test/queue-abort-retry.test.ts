/**
 * Regression tests for the abort-must-kill-the-chain contract (queue.ts).
 *
 * The bug: an operator abort (run:abort) marks the run in-memory and the
 * API commits ABORTED on the row, but when the killed container then
 * exits non-zero the failure path still called maybeRetryRun — and if the
 * abort mark had already been cleared (or the row raced into a FAILED
 * read), a fresh READY clone was inserted and run:new published, silently
 * resurrecting the chain the operator had just stopped.
 *
 * These tests pin, independently of Docker/Postgres/Redis:
 *  1. The abort mark survives the ENTIRE run lifecycle and is cleared
 *     only after the run processor (and its finalization) settles.
 *  2. maybeRetryRun hard-gates an aborted run: no DB work, no clone
 *     INSERT, no run:new publish — even when the caller claims FAILED.
 *  3. An un-aborted FAILED run still retries under the actor policy, the
 *     clone inherits the full execution context and bumps retry_count,
 *     and the per-chain active-clone uniqueness constraint still runs.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import type pg from 'pg';
import type { Redis } from 'ioredis';
import { config } from '../src/config.js';
import {
  maybeRetryRun,
  markRunAborted,
  isRunAborted,
  resetAbortedRunsForTests,
  createAbortHandler,
  processNextRun,
  getActiveRunCount,
  type RunJob,
} from '../src/queue.js';

const RUN: RunJob = {
  id: 'run-1',
  actor_id: 'actor-1',
  user_id: 'user-1',
  status: 'FAILED',
  default_dataset_id: 'ds-1',
  default_key_value_store_id: 'kv-1',
  default_request_queue_id: 'rq-1',
  timeout_secs: 300,
  memory_mbytes: 2048,
  retry_count: 0,
  origin_run_id: null,
  run_after: null,
};

/**
 * Pool double mirroring webhook-retry.test.ts: BEGIN/COMMIT/ROLLBACK are
 * swallowed as transaction control, everything else goes through the
 * ordered `query` mock; connect() returns a client sharing that mock.
 */
function mockPool(...results: { rows: unknown[] }[]) {
  const query = vi.fn();
  for (const r of results) query.mockResolvedValueOnce(r);
  query.mockResolvedValue({ rows: [] });
  const txStatements: string[] = [];
  const release = vi.fn();
  const client = {
    query: (...args: unknown[]) => {
      const sql = String(args[0]).trim().toUpperCase();
      if (sql === 'BEGIN' || sql === 'COMMIT' || sql === 'ROLLBACK') {
        txStatements.push(sql);
        return Promise.resolve({ rows: [] });
      }
      return query(...args);
    },
    release,
  };
  return {
    query,
    connect: vi.fn().mockResolvedValue(client),
    txStatements,
    release,
  } as unknown as pg.Pool & {
    query: ReturnType<typeof vi.fn>;
    connect: ReturnType<typeof vi.fn>;
    txStatements: string[];
    release: ReturnType<typeof vi.fn>;
  };
}

function fakeRedis() {
  return { publish: vi.fn().mockResolvedValue(1) } as unknown as Redis & {
    publish: ReturnType<typeof vi.fn>;
  };
}

function findCall(
  db: { query: ReturnType<typeof vi.fn> },
  fragment: string | RegExp
): [string, unknown[]] | undefined {
  return db.query.mock.calls.find((c) =>
    typeof fragment === 'string'
      ? String(c[0]).includes(fragment)
      : fragment.test(String(c[0]))
  ) as [string, unknown[]] | undefined;
}

/** findCall that throws with the fragment named instead of yielding an
 *  opaque undefined-destructure failure. */
function mustFindCall(
  db: { query: ReturnType<typeof vi.fn> },
  fragment: string | RegExp
): [string, unknown[]] {
  const match = findCall(db, fragment);
  if (!match) throw new Error(`No query matching ${String(fragment)} was issued`);
  return match;
}

beforeEach(() => {
  vi.spyOn(console, 'log').mockImplementation(() => undefined);
  vi.spyOn(console, 'warn').mockImplementation(() => undefined);
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
});

afterEach(async () => {
  // Let any background runProcessor .finally() callbacks settle before
  // resetting the registry, then guarantee no mark leaks across files.
  await new Promise((resolve) => setImmediate(resolve));
  expect(getActiveRunCount()).toBe(0);
  resetAbortedRunsForTests();
  vi.restoreAllMocks();
});

describe('abort mark lifecycle', () => {
  it('is visible once marked and answers false for untouched runs', () => {
    expect(isRunAborted('run-1')).toBe(false);
    markRunAborted('run-1');
    expect(isRunAborted('run-1')).toBe(true);
    expect(isRunAborted('run-other')).toBe(false);
  });

  it('is recorded by the run:abort handler before/around the container stop', async () => {
    // The production wiring passes markRunAborted as the handler's
    // markAborted seam (initJobQueue). Drive the exported handler with it
    // so the registry and the pub-sub path are tested together.
    const stop = vi.fn().mockResolvedValue(undefined);
    const handler = createAbortHandler(() => new Set(['run-1']), stop, markRunAborted);

    await handler('run-1');

    expect(stop).toHaveBeenCalledWith('run-1');
    expect(isRunAborted('run-1')).toBe(true);
  });

  it('stays visible for the whole run processor and is cleared only in post-finalization cleanup', async () => {
    // processNextRun's .finally() — the only production clear site — must
    // run AFTER the run processor settles. If the mark were cleared on
    // container exit instead, the retry decision at the tail of processRun
    // would no longer see it. Assert visibility from inside the processor
    // (where maybeRetryRun is called in production) and removal after.
    const claimPool = {
      query: vi.fn().mockResolvedValue({ rows: [{ ...RUN, status: 'RUNNING' }] }),
    } as unknown as pg.Pool & { query: ReturnType<typeof vi.fn> };

    markRunAborted('run-1');
    let seenDuringProcessing: boolean | null = null;
    const processor = vi.fn(async () => {
      seenDuringProcessing = isRunAborted('run-1');
    });

    await processNextRun({
      db: claimPool,
      getDiskUsageRatio: () => 0,
      getAvailableMemory: () => config.memoryReserveMb + 10_000,
      runProcessor: processor,
    });

    expect(processor).toHaveBeenCalledTimes(1);
    expect(seenDuringProcessing).toBe(true); // still visible at finalization time
    await new Promise((resolve) => setImmediate(resolve)); // .finally() runs
    expect(isRunAborted('run-1')).toBe(false); // cleared exactly once, at the end
  });
});

describe('maybeRetryRun abort gate', () => {
  it('never touches the database or Redis for an operator-aborted run', async () => {
    markRunAborted('run-1');
    // Strict doubles: ANY query/connect/publish is a failure. The whole
    // point of the gate is that an aborted run costs no scheduling work.
    const db = {
      query: vi.fn(() => {
        throw new Error('no database access expected for an aborted run');
      }),
      connect: vi.fn(() => {
        throw new Error('no transaction expected for an aborted run');
      }),
    } as unknown as pg.Pool;
    const redis = {
      publish: vi.fn(() => {
        throw new Error('run:new must not be published for an aborted run');
      }),
    } as unknown as Redis;

    await expect(
      // Even the infra-failure flag must not override an operator abort.
      maybeRetryRun({ ...RUN, retry_count: 0 }, 'run-1', db, redis, { infraFailure: true })
    ).resolves.toBeUndefined();

    expect((db as { query: ReturnType<typeof vi.fn> }).query).not.toHaveBeenCalled();
    expect((db as { connect: ReturnType<typeof vi.fn> }).connect).not.toHaveBeenCalled();
    expect((redis as { publish: ReturnType<typeof vi.fn> }).publish).not.toHaveBeenCalled();
  });

  it('keeps the gate closed regardless of how many retries the actor would allow', async () => {
    // A generous policy (5 retries) must not resurrect an aborted chain.
    markRunAborted('run-1');
    const db = mockPool({ rows: [{ max_retries: 5, retry_delay_secs: 0 }] });
    const redis = fakeRedis();

    await maybeRetryRun({ ...RUN, retry_count: 0 }, 'run-1', db, redis);

    // The actor-policy lookup itself must be skipped — the gate is first.
    expect(db.query).not.toHaveBeenCalled();
    expect(findCall(db, 'INSERT INTO runs')).toBeUndefined();
    expect(redis.publish).not.toHaveBeenCalled();
  });
});

describe('maybeRetryRun normal failure path (abort gate does not over-block)', () => {
  it('still schedules a retry for an un-aborted FAILED run with retry budget', async () => {
    const db = mockPool({ rows: [{ max_retries: 3, retry_delay_secs: 60 }] }, { rows: [] });
    const redis = fakeRedis();

    await maybeRetryRun(RUN, 'run-1', db, redis);

    const [sql, params] = mustFindCall(db, 'INSERT INTO runs');
    expect(sql).toContain("status, default_dataset_id");
    // The clone inherits the origin's actor, user, three storage ids,
    // timeout and memory; retry_count is bumped by one.
    expect(params[1]).toBe('actor-1'); // actor_id
    expect(params[2]).toBe('run-1'); // user_id subquery anchor (SELECT user_id FROM runs WHERE id = $3)
    expect(params[3]).toBe('ds-1'); // default_dataset_id
    expect(params[4]).toBe('kv-1'); // default_key_value_store_id
    expect(params[5]).toBe('rq-1'); // default_request_queue_id
    expect(params[6]).toBe(300); // timeout_secs
    expect(params[7]).toBe(2048); // memory_mbytes
    expect(params[8]).toBe(1); // retry_count = 0 + 1
    expect(params[9]).toBe('run-1'); // origin_run_id collapses to the chain root
    expect(params[10]).toBe(60); // actor retry delay
    expect(redis.publish).toHaveBeenCalledWith('run:new', params[0]);
    expect(db.txStatements).toEqual(['BEGIN', 'COMMIT']);
  });

  it('still runs the shared per-chain active-clone uniqueness constraint for normal retries', async () => {
    // KEEP-IN-SYNC with the API rerun endpoint: same advisory lock key
    // namespace and same active-clone check, so an auto-retry and a manual
    // rerun of one chain can never leave two active clones concurrently.
    const db = mockPool(
      { rows: [{ max_retries: 3, retry_delay_secs: 60 }] },
      { rows: [] }, // advisory lock
      { rows: [{ found: 1 }] } // an active clone already exists
    );
    const redis = fakeRedis();

    await maybeRetryRun({ ...RUN, origin_run_id: 'run-0' }, 'run-1', db, redis);

    const [lockSql, lockParams] = mustFindCall(db, 'pg_advisory_xact_lock');
    expect(lockSql).toContain("'rerun:'");
    expect(lockParams).toEqual(['run-0']);
    const [checkSql] = mustFindCall(db, /origin_run_id = \$1 OR id = \$1/);
    expect(checkSql).toContain("'READY', 'RUNNING', 'ABORTING'");
    expect(findCall(db, 'INSERT INTO runs')).toBeUndefined();
    expect(redis.publish).not.toHaveBeenCalled();
    expect(db.txStatements).toEqual(['BEGIN', 'ROLLBACK']);
  });

  it('respects the spent retry budget when not aborted', async () => {
    const db = mockPool({ rows: [{ max_retries: 2, retry_delay_secs: 60 }] });
    const redis = fakeRedis();

    await maybeRetryRun({ ...RUN, retry_count: 2 }, 'run-1', db, redis);

    expect(findCall(db, 'INSERT INTO runs')).toBeUndefined();
    expect(redis.publish).not.toHaveBeenCalled();
  });
});
