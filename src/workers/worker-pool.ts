import { LensAutomationError, ServiceError } from '../domain/errors.js';
import type { JobError, JobRecord, SerpApiResponse } from '../domain/types.js';
import type { LensAdapter } from '../adapters/lens-adapter.js';
import type { LensParser } from '../parser/lens-parser.js';
import type { ResultCache } from '../services/cache.js';
import { Metrics } from '../services/metrics.js';
import { JobStore } from '../storage/job-store.js';
import type { ImageStoreContract } from '../storage/image-store.js';
import type { JobQueue, QueueTask } from '../queue/types.js';

export class WorkerPool {
  private static readonly MAX_CHALLENGE_COOLDOWNS = 1_000;
  private static readonly MAX_DEQUEUE_BACKOFF_MS = 1_000;
  private readonly workers: Promise<void>[] = [];
  private running = 0;
  private started = false;
  private stopping = false;
  private readonly retryTimers = new Set<ReturnType<typeof setTimeout>>();
  private readonly inFlight = new Map<string, Promise<SerpApiResponse>>();
  private readonly challengeCooldowns = new Map<string, { expiresAt: number }>();
  private startPromise?: Promise<void>;

  public constructor(
    private readonly concurrency: number,
    private readonly queue: JobQueue,
    private readonly store: JobStore,
    private readonly adapter: LensAdapter,
    private readonly parser: LensParser,
    private readonly cache: ResultCache<SerpApiResponse>,
    private readonly metrics: Metrics,
    private readonly maxAttempts = 2,
    private readonly retryBaseMs = 250,
    private readonly imageStore?: ImageStoreContract,
    private readonly challengeCooldownMs = 10 * 60 * 1000,
  ) {}

  public async start(): Promise<void> {
    if (this.startPromise) return this.startPromise;
    this.startPromise = (async () => {
      if (this.started) return;
      await this.adapter.start?.();
      this.started = true;
      for (let index = 0; index < this.concurrency; index += 1) {
        this.workers.push(this.workerLoop());
      }
    })();
    return this.startPromise;
  }

  public async submit(jobId: string): Promise<void> {
    await this.start();
    await this.enqueueJob(jobId);
  }

  public async stop(): Promise<void> {
    if (this.stopping) return;
    this.stopping = true;
    for (const timer of this.retryTimers) clearTimeout(timer);
    this.retryTimers.clear();
    await this.queue.close();
    await Promise.all(this.workers);
    await this.adapter.close?.();
  }

  public queueDepth(): number {
    return this.queue.size();
  }

  public runningCount(): number {
    return this.running;
  }

  private async workerLoop(): Promise<void> {
    // One bad task or a transient queue error must not end this loop: nothing
    // restarts it, so the pool would silently lose capacity.
    while (!this.stopping) {
      let task: QueueTask | undefined;
      try {
        task = await this.queue.dequeue();
      } catch {
        if (this.stopping) return;
        this.metrics.increment('worker_loop_errors');
        await sleep(Math.min(Math.max(1, this.retryBaseMs), WorkerPool.MAX_DEQUEUE_BACKOFF_MS));
        continue;
      }
      if (!task) return;
      this.running += 1;
      try {
        await this.process(task.jobId, task);
      } catch (error) {
        this.metrics.increment('worker_loop_errors');
        this.failUnprocessed(task.jobId, error);
      }
      try {
        await this.queue.ack?.(task);
      } catch {
        // The job is already settled or scheduled for retry, so a failed ack
        // must not change its state; a redelivered task is skipped.
        this.metrics.increment('worker_loop_errors');
      } finally {
        this.running -= 1;
      }
    }
  }

  private failUnprocessed(jobId: string, error: unknown): void {
    const job = this.store.getJob(jobId);
    if (!job || job.state === 'cancelled' || job.state === 'succeeded' || job.state === 'failed') return;
    this.store.fail(jobId, this.toJobError(error));
    this.metrics.increment('jobs_failed');
  }

  private async process(jobId: string, task?: { dispatchId?: string; dispatchPublished?: boolean }): Promise<void> {
    let job: JobRecord;
    try {
      job = this.store.markRunning(jobId);
    } catch {
      return;
    }
    if (job.state === 'cancelled' || job.state === 'succeeded' || job.state === 'failed') return;
    const startedAt = Date.now();
    this.metrics.observe('queue_wait_ms', Math.max(0, Date.now() - Date.parse(job.createdAt)));
    const cached = job.options.noCache ? undefined : this.cache.get(job.cacheKey);
    if (cached) {
      this.metrics.increment('cache_hits');
      this.store.succeed(job.id, this.withCachedMetadata(cached, job.id));
      this.metrics.increment('jobs_succeeded');
      this.metrics.observe('job_latency_ms', Date.now() - startedAt);
      return;
    }

    const recentChallenge = job.options.noCache ? false : this.getRecentChallenge(job.cacheKey);
    if (job.options.noCache) {
      this.challengeCooldowns.delete(job.cacheKey);
    }
    if (recentChallenge) {
      this.store.fail(job.id, {
        code: 'lens_challenge',
        message: 'Google requested human verification for this image recently. Repeated searches are paused temporarily; try again later or select a model manually.',
        retryable: false,
        failure_kind: 'challenge',
      });
      this.metrics.increment('challenge_suppressions');
      this.metrics.increment('jobs_failed');
      this.metrics.observe('job_latency_ms', Date.now() - startedAt);
      return;
    }

    const sharedWork = !job.options.noCache && job.cacheKey ? this.inFlight.get(job.cacheKey) : undefined;
    let ownedWork: Promise<SerpApiResponse> | undefined;
    try {
      if (sharedWork) {
        const result = await sharedWork;
        this.metrics.increment('cache_hits');
        this.store.succeed(job.id, this.withCachedMetadata(result, job.id));
        this.metrics.increment('jobs_succeeded');
        this.metrics.observe('job_latency_ms', Date.now() - startedAt);
        return;
      }

      ownedWork = this.runAdapter(job, startedAt, task);
      if (!job.options.noCache && job.cacheKey) this.inFlight.set(job.cacheKey, ownedWork);
      const result = await ownedWork;
      this.store.succeed(job.id, result);
      this.metrics.increment('jobs_succeeded');
      this.metrics.observe('job_latency_ms', Date.now() - startedAt);
      this.metrics.observe('adapter_latency_ms', Date.now() - startedAt);
    } catch (error) {
      const jobError = this.toJobError(error);
      if (jobError.failure_kind === 'challenge' && job.cacheKey) {
        this.rememberChallenge(job.cacheKey);
      }
      if (error instanceof LensAutomationError) this.metrics.increment(`failures_${error.kind}`);
      if (jobError.retryable && job.attempts < this.maxAttempts && !this.stopping) {
        this.store.requeue(job.id);
        this.metrics.increment('jobs_retried');
        const delay = this.retryDelay(job.attempts);
        const timer = setTimeout(() => {
          this.retryTimers.delete(timer);
          void this.enqueueJob(job.id).catch((retryError) => {
            this.store.fail(job.id, this.toJobError(retryError));
            this.metrics.increment('jobs_failed');
          });
        }, delay);
        this.retryTimers.add(timer);
      } else {
        this.store.fail(job.id, {
          ...jobError,
          ...(jobError.retryable ? { dead_letter: true } : {}),
        });
        this.metrics.increment('jobs_failed');
        if (jobError.retryable) this.metrics.increment('jobs_dead_lettered');
      }
      this.metrics.observe('job_latency_ms', Date.now() - startedAt);
    } finally {
      if (ownedWork && job.cacheKey && this.inFlight.get(job.cacheKey) === ownedWork) {
        this.inFlight.delete(job.cacheKey);
      }
    }
  }

  private async runAdapter(
    job: JobRecord,
    startedAt: number,
    task?: { dispatchId?: string; dispatchPublished?: boolean },
  ): Promise<SerpApiResponse> {
    const storedImage = this.imageStore && job.imageId
      ? this.imageStore.get(job.imageId, job.principal)
      : undefined;
    const snapshot = await this.adapter.search({
      image: storedImage?.bytes ?? job.image.bytes,
      mimeType: storedImage?.mimeType ?? job.image.mimeType,
      ...(job.image.originalName ? { originalName: job.image.originalName } : {}),
      ...(job.imageId ? { imageId: job.imageId } : {}),
      attempt: job.attempts,
      dispatchId: task?.dispatchId ?? `${job.id}:${job.attempts}`,
      dispatchPublished: task?.dispatchPublished ?? false,
      jobId: job.id,
      options: job.options,
    });
    const processedAt = Date.now();
    const result = this.parser.parse(snapshot, {
      jobId: job.id,
      options: job.options,
      startedAt,
      processedAt,
      source: this.adapter.name,
    });
    if (!job.options.noCache) this.cache.set(job.cacheKey, result);
    for (const [name, value] of Object.entries(snapshot.timings ?? {})) {
      const metricName = name.replace(/[A-Z]/g, (letter) => `_${letter.toLowerCase()}`);
      this.metrics.observe(metricName, value);
    }
    return result;
  }

  private async enqueueJob(jobId: string): Promise<void> {
    const job = this.store.requireJob(jobId);
    const attempt = job.state === 'running' ? Math.max(1, job.attempts) : job.attempts + 1;
    await this.queue.enqueue({
      jobId,
      ...(job.imageId ? { imageId: job.imageId } : {}),
      options: { ...job.options },
      attempt,
      dispatchId: `${job.id}:${attempt}`,
    });
  }

  private retryDelay(attempt: number): number {
    const jitter = Math.floor(Math.random() * Math.max(1, this.retryBaseMs));
    return this.retryBaseMs * 2 ** Math.max(0, attempt - 1) + jitter;
  }

  private getRecentChallenge(cacheKey: string): boolean {
    if (this.challengeCooldownMs <= 0) return false;
    const cooldown = this.challengeCooldowns.get(cacheKey);
    if (!cooldown) return false;
    if (cooldown.expiresAt <= Date.now()) {
      this.challengeCooldowns.delete(cacheKey);
      return false;
    }
    // Refresh insertion order so the map evicts the least recently used key.
    this.challengeCooldowns.delete(cacheKey);
    this.challengeCooldowns.set(cacheKey, cooldown);
    return true;
  }

  private rememberChallenge(cacheKey: string): void {
    if (this.challengeCooldownMs <= 0) return;
    this.challengeCooldowns.delete(cacheKey);
    this.challengeCooldowns.set(cacheKey, { expiresAt: Date.now() + this.challengeCooldownMs });
    while (this.challengeCooldowns.size > WorkerPool.MAX_CHALLENGE_COOLDOWNS) {
      const oldest = this.challengeCooldowns.keys().next().value;
      if (oldest === undefined) break;
      this.challengeCooldowns.delete(oldest);
    }
  }

  private withCachedMetadata(result: SerpApiResponse, jobId: string): SerpApiResponse {
    return {
      ...result,
      search_metadata: {
        ...result.search_metadata,
        id: jobId,
        json_endpoint: `/v1/jobs/${jobId}`,
        cached: true,
        processed_at: new Date().toISOString(),
      },
    };
  }

  private toJobError(error: unknown): JobError {
    if (error instanceof LensAutomationError) {
      return {
        code: error.code,
        message: error.message,
        retryable: error.retryable,
        failure_kind: error.kind,
      };
    }
    if (error instanceof ServiceError) {
      return { code: error.code, message: error.message, retryable: error.retryable };
    }
    return {
      code: 'worker_error',
      message: error instanceof Error ? error.message : 'Unknown worker error',
      retryable: true,
    };
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
