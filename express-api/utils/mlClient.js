// Every call to the ML service goes through here. It adds the shared key and,
// on a free host that sleeps, waits for the service to wake before the real
// request, so a request that changes something is never sent twice.
const AWAKE_FOR = 8 * 60 * 1000;
const WAKE_LIMIT = 150 * 1000;
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

function installMlClient() {
  const base = process.env.ML_SERVICE_URL;
  if (!base) return { wake: async () => false };
  const send = global.fetch;
  const health = `${base.replace(/\/+$/, '')}/health`;
  const remote = !/\/\/(localhost|127\.0\.0\.1)/.test(base); // a local service never sleeps
  let lastSeen = 0;
  let waking = null;

  function wake() {
    if (!remote || Date.now() - lastSeen < AWAKE_FOR) return Promise.resolve(false);
    waking ||= (async () => {
      const until = Date.now() + WAKE_LIMIT;
      for (;;) {
        try {
          const res = await send(health, { signal: AbortSignal.timeout(20000) });
          if ((await res.json()).status === 'ok') { lastSeen = Date.now(); return true; }
        } catch { /* still starting */ }
        if (Date.now() > until) {
          throw new Error('The scheduling engine is still starting. Please try again in a minute.');
        }
        await sleep(3000);
      }
    })().finally(() => { waking = null; });
    return waking;
  }

  global.fetch = async (url, options = {}) => {
    if (!String(url).startsWith(base)) return send(url, options);
    const waited = await wake();
    const headers = new Headers(options.headers);
    if (process.env.ML_SHARED_KEY) headers.set('x-ml-key', process.env.ML_SHARED_KEY);
    const next = { ...options, headers };
    // The caller's time limit started before the wake-up, so give the work its full time.
    if (waited && options.signal) next.signal = AbortSignal.timeout(120000);
    try {
      const res = await send(url, next);
      lastSeen = res.status < 500 ? Date.now() : 0;
      return res;
    } catch (error) {
      lastSeen = 0;
      throw error;
    }
  };

  return { wake };
}

module.exports = installMlClient;
