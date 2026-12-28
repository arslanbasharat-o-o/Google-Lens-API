import { createHash } from 'node:crypto';

import { afterEach, describe, expect, it } from 'vitest';

import { MockLensAdapter } from '../src/adapters/mock-lens-adapter.js';
import type { ImagePayload, SearchOptions, SerpApiResponse } from '../src/domain/types.js';
import { DefaultLensParser } from '../src/parser/lens-parser.js';
import { InMemoryJobQueue } from '../src/queue/in-memory-queue.js';
import type { QueueTask } from '../src/queue/types.js';
import { MemoryResultCache } from '../src/services/cache.js';
import { Metrics } from '../src/services/metrics.js';
import { SearchService } from '../src/services/search-service.js';
import { ImageStore } from '../src/storage/image-store.js';
import { JobStore, type JobPersistence } from '../src/storage/job-store.js';
import { WorkerPool } from '../src/workers/worker-pool.js';

const options: SearchOptions = { engine: 'google_lens', type: 'all' };

function payload(text: string): ImagePayload {
  const bytes = Buffer.from(text);
  return {
    bytes,
    mimeType: 'image/png',
    sha256: createHash('sha256').update(bytes).digest('hex'),
    size: bytes.length,
  };
}

/** Queue whose next enqueue, dequeue or ack can be made to reject once. */
class FlakyQueue extends InMemoryJobQueue {
  public failNextEnqueue = false;
  public failNextDequeue = false;
  public failNextAck = false;
  public readonly acked: string[] = [];

  public override async enqueue(task: QueueTask): Promise<void> {
    if (this.failNextEnqueue) {
      this.failNextEnqueue = false;
      throw new Error('redis XADD failed at 10.0.0.5:6379');
    }
    return super.enqueue(task);
  }

  public override async dequeue(): Promise<QueueTask | undefined> {
    if (this.failNextDequeue) {
      this.failNextDequeue = false;
      throw new Error('redis connection lost');
    }
    return super.dequeue();
  }

  public async ack(task: QueueTask): Promise<void> {
    if (this.failNextAck) {
      this.failNextAck = false;
      throw new Error('redis XACK failed');
    }
    this.acked.push(task.jobId);
  }
}

/** Cache whose next lookup can be made to throw once. */
class FlakyCache extends MemoryResultCache<SerpApiResponse> {
  public failNextGet = false;

  public override get(key: string): SerpApiResponse | undefined {
    if (this.failNextGet) {
      this.failNextGet = false;
      throw new Error('cache backend exploded');
    }
    return super.get(key);
  }
}

class FullDiskImageStore extends ImageStore {
  public failNextRelease = false;

  public override release(imageId: string): void {
    if (this.failNextRelease) {
      this.failNextRelease = false;
      throw new Error('ENOSPC: no space left on device, write');
    }
    super.release(imageId);
  }
}

interface Harness {
  queue: FlakyQueue;
  cache: FlakyCache;
  images: ImageStore;
  store: JobStore;
  metrics: Metrics;
  pool: WorkerPool;
  service: SearchService;
  advanceClock(ms: number): void;
}

function harness(overrides: { queue?: FlakyQueue; images?: ImageStore; adapter?: MockLensAdapter } = {}): Harness {
  let clockOffset = 0;
  const queue = overrides.queue ?? new FlakyQueue(10);
  const images = overrides.images ?? new ImageStore(60_000, 100, () => Date.now() + clockOffset);
  const store = new JobStore(100, 60_000, Date.now, undefined, images);
  const metrics = new Metrics();
  const cache = new FlakyCache(60_000, 10);
  const adapter = overrides.adapter ?? new MockLensAdapter();
  const pool = new WorkerPool(1, queue, store, adapter, new DefaultLensParser(), cache, metrics, 2, 1, images, 0);
  const service = new SearchService(store, pool, metrics, images, cache);
  return { queue, cache, images, store, metrics, pool, service, advanceClock: (ms) => { clockOffset += ms; } };
}

describe('job admission', () => {
  const pools: WorkerPool[] = [];

  afterEach(async () => {
    await Promise.all(pools.splice(0).map((pool) => pool.stop()));
  });

  it('fails the job instead of leaving it queued when dispatch rejects with a non-capacity error', async () => {
    const { queue, images, store, pool, service, advanceClock } = harness();
    pools.push(pool);
    const batch = store.createBatch();
    const admitted = await service.submit(payload('admitted'), options, batch.id);

    queue.failNextEnqueue = true;
    await expect(service.submit(payload('rejected'), options, batch.id)).rejects.toThrow('redis XADD failed');
    await store.waitForTerminal(admitted.id, 1_000);

    const publicBatch = store.toPublicBatch(batch);
    const rejected = publicBatch.jobs.find((job) => job.id !== admitted.id);
    expect(rejected).toMatchObject({
      status: 'failed',
      error: { code: 'admission_failed', retryable: true },
    });
    expect(rejected?.error?.message).not.toContain('10.0.0.5');
    expect(publicBatch.status).toBe('completed_with_errors');
    // Restart recovery must not re-run a request the caller saw fail.
    expect(store.recoverableJobs()).toEqual([]);
    // Both leases are released, so retention can reclaim both images.
    advanceClock(60_001);
    expect(images.size()).toBe(0);
  });

  it('does not record a job whose image lease cannot be taken', () => {
    const { store, pool } = harness();
    pools.push(pool);
    expect(() => store.createJob(payload('gone'), options, undefined, 'missing-image')).toThrow('was not found');
    expect(store.size()).toBe(0);
  });
});

describe('worker loop resilience', () => {
  const pools: WorkerPool[] = [];

  afterEach(async () => {
    await Promise.all(pools.splice(0).map((pool) => pool.stop()));
  });

  it('keeps consuming after the queue rejects a dequeue', async () => {
    const queue = new FlakyQueue(10);
    queue.failNextDequeue = true;
    const { store, metrics, pool, service } = harness({ queue });
    pools.push(pool);

    const job = await service.submit(payload('after-dequeue-error'), options);

    expect((await store.waitForTerminal(job.id, 1_000))?.state).toBe('succeeded');
    expect(metrics.get('worker_loop_errors')).toBe(1);
  });

  it('fails the job and keeps the worker when processing throws unexpectedly', async () => {
    const { cache, store, metrics, pool } = harness();
    pools.push(pool);
    const broken = store.createJob(payload('broken'), options);
    const next = store.createJob(payload('next'), options);
    store.setCacheKey(broken.id, 'broken-key');
    store.setCacheKey(next.id, 'next-key');

    cache.failNextGet = true;
    await pool.submit(broken.id);
    await pool.submit(next.id);

    expect(await store.waitForTerminal(broken.id, 1_000)).toMatchObject({
      state: 'failed',
      error: { code: 'worker_error', message: 'cache backend exploded' },
    });
    expect((await store.waitForTerminal(next.id, 1_000))?.state).toBe('succeeded');
    expect(metrics.get('worker_loop_errors')).toBe(1);
    expect(metrics.get('jobs_failed')).toBe(1);
  });

  it('counts a failed ack without changing the finished job and keeps consuming', async () => {
    const { queue, store, metrics, pool, service } = harness();
    pools.push(pool);

    queue.failNextAck = true;
    const first = await service.submit(payload('ack-fails'), options);
    expect((await store.waitForTerminal(first.id, 1_000))?.state).toBe('succeeded');
    const second = await service.submit(payload('ack-works'), options);
    expect((await store.waitForTerminal(second.id, 1_000))?.state).toBe('succeeded');
    await pool.stop();

    expect(store.requireJob(first.id).state).toBe('succeeded');
    expect(queue.acked).toEqual([second.id]);
    expect(metrics.get('worker_loop_errors')).toBe(1);
    expect(metrics.get('jobs_failed')).toBe(0);
    expect(metrics.render(0, 0, 0)).toContain('lens_worker_loop_errors_total 1\n');
  });

  it('still retries a job whose ack failed after a retryable attempt', async () => {
    const adapter = new MockLensAdapter({ scenario: 'browser' });
    const { queue, store, metrics, pool, service } = harness({ adapter });
    pools.push(pool);

    queue.failNextAck = true;
    const job = await service.submit(payload('retry-after-ack-failure'), options);

    expect(await store.waitForTerminal(job.id, 1_000)).toMatchObject({
      state: 'failed',
      attempts: 2,
      error: { code: 'lens_browser', dead_letter: true },
    });
    expect(adapter.calls).toBe(2);
    expect(metrics.get('jobs_retried')).toBe(1);
    expect(metrics.get('worker_loop_errors')).toBe(1);
  });

  it('announces and persists a terminal state even when releasing the image lease throws', async () => {
    const saved: string[] = [];
    const persistence: JobPersistence = {
      hydrate: async () => ({ jobs: [], batches: [] }),
      saveJob: async (job) => { saved.push(job.state); },
      saveBatch: async () => undefined,
      deleteJob: async () => undefined,
      deleteBatch: async () => undefined,
      flush: async () => undefined,
      close: async () => undefined,
    };
    const images = new FullDiskImageStore(60_000, 100);
    const store = new JobStore(100, 60_000, Date.now, persistence, images);
    const stored = images.put(payload('leased'));
    const job = store.createJob(payload('leased'), options, undefined, stored.imageId);
    const waiter = store.waitForTerminal(job.id, 1_000);

    images.failNextRelease = true;
    expect(store.fail(job.id, { code: 'lens_challenge', message: 'challenge', retryable: false }).state).toBe('failed');

    expect((await waiter)?.state).toBe('failed');
    await store.flush();
    expect(saved.at(-1)).toBe('failed');
  });
});

describe('job persistence ordering', () => {
  it('still writes a terminal state queued behind a failed write for the same job', async () => {
    const saved: string[] = [];
    const reported: unknown[] = [];
    let failNextSave = false;
    const persistence: JobPersistence = {
      hydrate: async () => ({ jobs: [], batches: [] }),
      saveJob: async (job) => {
        await new Promise((resolve) => setTimeout(resolve, 1));
        if (failNextSave) {
          failNextSave = false;
          throw new Error('redis blip');
        }
        saved.push(job.state);
      },
      saveBatch: async () => undefined,
      deleteJob: async () => undefined,
      deleteBatch: async () => undefined,
      flush: async () => undefined,
      close: async () => undefined,
    };
    const store = new JobStore(10, 60_000, Date.now, persistence, undefined, (error) => reported.push(error));
    const job = store.createJob(payload('persisted'), options);
    await store.flush();
    saved.length = 0;

    failNextSave = true;
    store.markRunning(job.id);
    store.cancel(job.id);

    await expect(store.flush()).rejects.toThrow('redis blip');
    await store.flush();
    expect(saved).toEqual(['cancelled']);
    expect(reported).toHaveLength(1);
    expect(reported[0]).toMatchObject({ message: 'redis blip' });
  });
});
