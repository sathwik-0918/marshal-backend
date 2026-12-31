// Sign-in sessions: an unreadable cookie in the browser, the record in our database.
const { randomBytes, createHash, timingSafeEqual } = require('crypto');
const Session = require('../models/Session');
const User = require('../models/User');

const DAY = 86400000;
const IDLE = 30 * DAY; // unused this long: signed out
const LONGEST = 180 * DAY; // signed out after this even if used daily

const siteUrl = () => String(process.env.CLIENT_ORIGIN || 'http://localhost:5173').split(',')[0].trim().replace(/\/+$/, '');
const secure = () => siteUrl().startsWith('https://');
// The __Host- prefix makes the browser refuse the cookie unless it is HTTPS and only for this site.
const cookieName = (base) => (secure() ? `__Host-${base}` : base);

function readCookie(req, base) {
  const name = `${cookieName(base)}=`;
  const found = String(req.headers.cookie || '').split(';').map((c) => c.trim()).find((c) => c.startsWith(name));
  return found ? found.slice(name.length) : '';
}

function setCookie(res, base, value, maxAgeSeconds) {
  res.append('Set-Cookie', `${cookieName(base)}=${value}; Path=/; HttpOnly; SameSite=Lax; Max-Age=${maxAgeSeconds}${secure() ? '; Secure' : ''}`);
}

const sha = (text) => createHash('sha256').update(text).digest('hex');

const agentOf = (req) => String(req.headers['user-agent'] || '').slice(0, 300);

async function start(req, res, userId) {
  await end(req, res); // never reuse a session that existed before signing in
  const id = randomBytes(16).toString('hex');
  const secret = randomBytes(32).toString('base64url');
  await Session.create({ _id: id, userId, secretHash: sha(secret), agent: agentOf(req), expiresAt: new Date(Date.now() + IDLE) });
  setCookie(res, 'sid', `${id}.${secret}`, LONGEST / 1000);
}

async function find(req) {
  const [id, secret] = readCookie(req, 'sid').split('.');
  if (!id || !secret) return null;
  const session = await Session.findById(id);
  const now = Date.now();
  if (!session || session.expiresAt.getTime() <= now || session.createdAt.getTime() + LONGEST <= now) return null;
  if (!timingSafeEqual(Buffer.from(sha(secret)), Buffer.from(session.secretHash))) return null;
  // One write an hour is enough; sessions made before devices were listed get named at once.
  const agent = agentOf(req);
  if (now - session.seenAt.getTime() > 3600000 || (!session.agent && agent)) {
    await Session.updateOne({ _id: id }, { seenAt: new Date(now), expiresAt: new Date(now + IDLE), ...(agent && { agent }) });
  }
  return session;
}

async function userOf(req) {
  const session = await find(req);
  if (!session) return null;
  const user = await User.findById(session.userId);
  if (user) req.sessionId = session._id;
  return user;
}

async function end(req, res) {
  const session = await find(req);
  if (session) await Session.deleteOne({ _id: session._id });
  if (readCookie(req, 'sid')) setCookie(res, 'sid', '', 0);
}

const endAll = (userId, except) => Session.deleteMany({ userId, ...(except && { _id: { $ne: except } }) });

module.exports = { start, end, endAll, userOf, readCookie, setCookie, siteUrl };
