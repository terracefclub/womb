// Offline check of the packaged job queue libraries against a local server.
// It makes the calls Documenso's BullMQ provider and dashboard make.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import path from 'node:path';
import { createBullBoard } from '@bull-board/api';
import { BullMQAdapter } from '@bull-board/api/bullMQAdapter';
import { HonoAdapter } from '@bull-board/hono';
import { serveStatic } from '@hono/node-server/serve-static';
import { Queue, Worker } from 'bullmq';
import { Hono } from 'hono';
import IORedis from 'ioredis';

const connection = new IORedis({ path: process.argv[2], maxRetriesPerRequest: null });
const options = { connection, prefix: 'documenso' };
const queue = new Queue('documenso-jobs', options);
const seen = new Set();
let done;
const finished = new Promise((resolve) => (done = resolve));
const worker = new Worker(
  'documenso-jobs',
  async (job) => {
    seen.add(job.name);
    if (seen.has('scheduled') && seen.has('triggered')) done();
  },
  options,
);
worker.on('failed', (_job, error) => assert.fail(error));

// A six-field pattern runs every second, so the schedule fires during the check.
await queue.upsertJobScheduler(
  'scheduled',
  { pattern: '* * * * * *' },
  { name: 'scheduled', data: {}, opts: { attempts: 3, backoff: { type: 'exponential', delay: 1000 } } },
);
assert.equal((await queue.getJobSchedulers()).length, 1);
await queue.add('triggered', {}, { attempts: 3, backoff: { type: 'exponential', delay: 1000 } });
await finished;

const require = createRequire(import.meta.url);
const serverAdapter = new HonoAdapter(serveStatic);
createBullBoard({
  queues: [new BullMQAdapter(queue)],
  serverAdapter,
  options: { uiBasePath: path.dirname(require.resolve('@bull-board/ui/package.json')) },
});
serverAdapter.setBasePath('/api/jobs/board');
const app = new Hono();
app.route('/api/jobs/board', serverAdapter.registerPlugin());
const body = async (suffix) => {
  const response = await app.request('/api/jobs/board' + suffix);
  assert.equal(response.status, 200, suffix);
  return response.text();
};
assert.match(await body(''), /<html/i);
assert.match(await body('/api/queues'), /documenso-jobs/);
assert.match(await body('/api/redis/stats'), /version/i);

await queue.removeJobScheduler('scheduled');
await worker.close();
await queue.close();
await connection.quit();
console.log('Job queue scheduling, processing and dashboard passed.');
