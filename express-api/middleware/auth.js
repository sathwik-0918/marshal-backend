const session = require('../services/session');

// Blocks with a 401 when nobody is signed in.
async function requireAuthentication(req, res, next) {
  try {
    req.user = req.user || await session.userOf(req);
    if (!req.user) return res.status(401).json({ error: 'Please sign in to continue.' });
    return next();
  } catch (err) {
    return next(err);
  }
}

// Never blocks: public timetables can be viewed without signing in.
async function attachUserIfPresent(req, res, next) {
  try {
    req.user = req.user || await session.userOf(req) || undefined;
    next();
  } catch (err) {
    next(err);
  }
}

module.exports = { requireAuthentication, attachUserIfPresent };
