// Remembers which progress bar a request belongs to, and keeps the answer for a
// while, so a phone that lost the connection can still collect it.
const { AsyncLocalStorage } = require('async_hooks');

const KEEP = 15 * 60 * 1000;
const store = new AsyncLocalStorage();
const jobs = new Map(); // oldest first
const valid = (id) => /^[\w-]{8,64}$/.test(id || '');

function remember(id, req, res) {
  for (const [old, job] of jobs) {
    if (jobs.size < 30 && Date.now() - job.at < KEEP) break;
    jobs.delete(old);
  }
  const job = { state: 'running', at: Date.now() };
  jobs.set(id, job);
  const send = res.json.bind(res);
  res.json = (body) => {
    Object.assign(job, { state: 'done', status: res.statusCode, body, owner: String(req.user?._id || ''), at: Date.now() });
    return send(body);
  };
}

function track(req, res, next) {
  const id = valid(req.headers['x-job-id']) ? req.headers['x-job-id'] : '';
  // An upload counts as received only once it has been read completely.
  if (id && req.method === 'POST' && !req.jobKept && (req.file || !req.is('multipart/form-data'))) {
    req.jobKept = true;
    remember(id, req, res);
  }
  store.run(id, next);
}

function lookup(id, userId) {
  const job = jobs.get(id);
  if (!job) return { state: 'unknown' };
  if (job.state === 'running') return { state: 'running' };
  if (job.owner !== String(userId)) return { state: 'unknown' }; // only its owner may read it
  return { state: 'done', status: job.status, body: job.body };
}

module.exports = { track, valid, lookup, current: () => store.getStore(), finished: (id) => jobs.get(id)?.state === 'done' };
