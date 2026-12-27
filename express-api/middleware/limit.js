// Keeps one person from using up the AI quota. In memory, so it is per server instance.
const hits = new Map();

module.exports = (max, windowMs = 60000) => (req, res, next) => {
  const key = `${req.user?._id || req.ip}:${req.route?.path}`;
  const now = Date.now();
  const recent = (hits.get(key) || []).filter((t) => now - t < windowMs);
  if (recent.length >= max) return res.status(429).json({ error: 'That was a lot of requests in a short time. Please wait a minute and try again.' });
  if (hits.size > 5000) hits.clear();
  hits.set(key, [...recent, now]);
  next();
};
