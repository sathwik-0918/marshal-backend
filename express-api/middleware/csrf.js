// Stops other websites from acting with a signed-in person's cookie. A change is accepted only
// with our own header (another site cannot add it) and, when the browser says, from our address.
const origins = () => String(process.env.CLIENT_ORIGIN || 'http://localhost:5173')
  .split(',').map((o) => o.trim().replace(/\/+$/, '')).filter(Boolean);

module.exports = (req, res, next) => {
  if (['GET', 'HEAD', 'OPTIONS'].includes(req.method)) return next();
  const origin = req.get('origin');
  if (req.get('x-marshal') === '1' && req.get('sec-fetch-site') !== 'cross-site' && (!origin || origins().includes(origin))) return next();
  return res.status(403).json({ error: 'This request did not come from the MARSHAL website. Refresh the page and try again.' });
};
