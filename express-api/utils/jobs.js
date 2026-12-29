// Remembers which progress bar a request belongs to, so the ML call can report to it.
const { AsyncLocalStorage } = require('async_hooks');

const store = new AsyncLocalStorage();
const valid = (id) => /^[\w-]{8,64}$/.test(id || '');
const track = (req, res, next) => store.run(valid(req.headers['x-job-id']) ? req.headers['x-job-id'] : '', next);

module.exports = { track, valid, current: () => store.getStore() };
