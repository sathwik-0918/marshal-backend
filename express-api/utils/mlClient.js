// Every call to the ML service goes through here. It adds the shared key and,
// on a free host that sleeps, waits for the service to wake before the real
// request, so a request that changes something is never sent twice.
const jobs = require('./jobs');

const AWAKE_FOR = 8 * 60 * 1000;
const WAKE_LIMIT = 240 * 1000;
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

function installMlClient() {
  const base = process.env.ML_SERVICE_URL;
  if (!base) return { wake: async () => false, check: async () => true, progress: async () => ({}), wakeUrl: '' };
  const send = global.fetch;
  const health = `${base.replace(/\/+$/, '')}/health`;
  const remote = !/\/\/(localhost|127\.0\.0\.1)/.test(base); // a local service never sleeps
  let lastSeen = 0;
  let waking = null;
  let refused = 0; // when the host last turned a knock away

  async function ping(timeout) {
    const res = await send(health, { signal: AbortSignal.timeout(timeout) });
    if (res.status === 429) refused = Date.now();
    if ((await res.json()).status !== 'ok') throw new Error('not ready');
    lastSeen = Date.now();
  }

  function wake() {
    if (!remote || Date.now() - lastSeen < AWAKE_FOR) return Promise.resolve(false);
    waking ||= (async () => {
      const until = Date.now() + WAKE_LIMIT;
      for (let tries = 0; ; tries += 1) {
        try {
          await ping(20000);
          return true;
        } catch { /* still starting */ }
        if (Date.now() > until) {
          throw new Error('The scheduling engine is still starting. Please try again in a minute.');
        }
        // Asking too often gets refused; once it has been, wait longer.
        await sleep(Date.now() - refused < 15000 ? 15000 : Math.min(10000, 3000 + tries * 1000));
      }
    })().finally(() => { waking = null; });
    return waking;
  }

  // One quick look, shared by everyone asking in the same moment.
  let look = null;
  function check() {
    // Every open page asks every few seconds; passing each on would keep us turned away.
    if (Date.now() - refused < 15000) return Promise.resolve(false);
    look ||= ping(6000)
      .then(() => true, () => { lastSeen = 0; return false; })
      .finally(() => setTimeout(() => { look = null; }, 3000));
    return look;
  }

  async function progress(id) {
    const headers = process.env.ML_SHARED_KEY ? { 'x-ml-key': process.env.ML_SHARED_KEY } : {};
    const res = await send(health.replace(/health$/, `progress/${id}`), { headers, signal: AbortSignal.timeout(5000) });
    return res.ok ? res.json() : {};
  }

  global.fetch = async (url, options = {}) => {
    if (!String(url).startsWith(base)) return send(url, options);
    const waited = await wake();
    const headers = new Headers(options.headers);
    if (process.env.ML_SHARED_KEY) headers.set('x-ml-key', process.env.ML_SHARED_KEY);
    if (jobs.current()) headers.set('x-job-id', jobs.current());
    const next = { ...options, headers };
    // The caller's time limit started before the wake-up, so give the work its full time.
    if (waited && options.signal) next.signal = AbortSignal.timeout(150000);
    try {
      const res = await send(url, next);
      lastSeen = res.status < 500 && res.status !== 429 ? Date.now() : 0; // 429: the host refused it
      return res;
    } catch (error) {
      lastSeen = 0;
      throw error;
    }
  };

  return { wake, check, progress, wakeUrl: remote ? health : '' };
}

module.exports = installMlClient;
