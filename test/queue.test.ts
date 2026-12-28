import { describe, expect, it, vi } from 'vitest';

import { QueueFullError } from '../src/domain/errors.js';
import { InMemoryJobQueue } from '../src/queue/in-memory-queue.js';
import { RedisJobQueue } from '../src/queue/redis-queue.js';

const redisLists = vi.hoisted(() => new Map<string, string[]>());

vi.mock('ioredis', () => {
  class FakeRedis {
    public async connect(): Promise<void> {}

    public duplicate(): FakeRedis {
      return new FakeRedis();
    }

    public async llen(key: string): Promise<number> {
      return redisLists.get(key)?.length ?? 0;
    }

    public async lpush(key: string, value: string): Promise<number> {
      const list = redisLists.get(key) ?? [];
      list.unshift(value);
      redisLists.set(key, list);
      return list.length;
    }

    public async brpop(key: string): Promise<[string, string] | null> {
      const value = redisLists.get(key)?.pop();
      if (value !== undefined) return [key, value];
      await new Promise((resolve) => setTimeout(resolve, 1));
      return null;
    }

    public async quit(): Promise<void> {}
  }
  return { Redis: FakeRedis };
});

describe('InMemoryJobQueue', () => {
  it('enforces capacity and wakes a waiting worker', async () => {
    const queue = new InMemoryJobQueue(1);
    await queue.enqueue({ jobId: 'one' });
    await expect(queue.enqueue({ jobId: 'two' })).rejects.toBeInstanceOf(QueueFullError);
    expect(queue.size()).toBe(1);
    await expect(queue.dequeue()).resolves.toEqual({ jobId: 'one' });

    const waiting = queue.dequeue();
    await queue.enqueue({ jobId: 'three' });
    await expect(waiting).resolves.toEqual({ jobId: 'three' });
    await queue.close();
    await expect(queue.enqueue({ jobId: 'four' })).rejects.toThrow('closed');
  });
});

describe('RedisJobQueue', () => {
  it('skips malformed entries instead of rejecting the dequeue', async () => {
    const key = 'test:jobs';
    redisLists.set(key, ['null', '{"notAJob":true}', 'not json']);
    const queue = new RedisJobQueue('redis://unused', 10, key);
    await queue.enqueue({ jobId: 'good' });

    await expect(queue.dequeue()).resolves.toEqual({ jobId: 'good' });
    expect(redisLists.get(key)).toEqual([]);
    await queue.close();
  });
});
