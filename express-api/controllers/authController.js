const { createHash, createHmac, randomInt, timingSafeEqual } = require('crypto');
const RateCount = require('../models/RateCount');
const AuthCode = require('../models/AuthCode');
const User = require('../models/User');
const Session = require('../models/Session');
const session = require('../services/session');
const passwords = require('../services/password');
const google = require('../services/google');
const { accountFor, adopt, proveEmail } = require('../services/accounts');
const { emailReady, sendOne } = require('../services/notify');

const CODE_MINUTES = 10;
const WRONG = 'Email or password is not correct.';
const view = (user) => user && {
  id: String(user._id), name: user.name, email: user.email, avatarUrl: user.avatarUrl || '',
  hasPassword: Boolean(user.passwordHash),
};
const cleanEmail = (v) => String(v || '').trim().toLowerCase();
const isEmail = (v) => v.length <= 254 && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(v);
const cleanName = (v) => String(v || '').replace(/[\u0000-\u001f<>]/g, '').trim().slice(0, 80);

// Counted in the database, so a restart or a second server does not reset the limits.
const windowOf = (key, minutes) => `${key.slice(0, 400)}|${Math.floor(Date.now() / (minutes * 60000))}`;
async function tooMany(key, max, minutes) {
  const span = minutes * 60000;
  const row = await RateCount.findOneAndUpdate(
    { _id: windowOf(key, minutes) },
    { $inc: { n: 1 }, $setOnInsert: { expiresAt: new Date((Math.floor(Date.now() / span) + 1) * span) } },
    { upsert: true, returnDocument: 'after' },
  ).lean();
  return row.n > max;
}
// The website's host tells us the visitor's address, but someone calling this server directly
// can type any address. With ORIGIN_SECRET set (here and on Vercel) the address is believed only
// when the request came through the website; all direct callers share one small limit.
const digest = (v) => createHash('sha256').update(v).digest();
if (!process.env.ORIGIN_SECRET) {
  console.warn('[auth] WARNING: ORIGIN_SECRET is not set, so sign-in limits can be dodged by calling this server directly. '
    + 'Set the same value on Vercel and here.');
}
let secretSeen = false; // one log line, so the setup can be checked on Render
function visitor(req) {
  const secret = process.env.ORIGIN_SECRET;
  if (secret && !timingSafeEqual(digest(String(req.get('x-origin-secret') || '')), digest(secret))) return 'direct';
  if (secret && !secretSeen) {
    secretSeen = true;
    console.log('[auth] The website secret (ORIGIN_SECRET) matches.');
  }
  return String(req.get('x-vercel-forwarded-for') || req.ip).split(',')[0].trim();
}
const slow = (res) => res.status(429).json({ error: 'Too many tries. Please wait a few minutes and try again.' });

// Limits for asking for a code: per address being emailed, and per person asking.
async function tooManyCodes(req, email) {
  const who = visitor(req);
  return await tooMany(`code:${email}`, 5, 60) || await tooMany(`code-day:${email}`, 12, 1440)
    || await tooMany(`codes:${who}`, 15, 60) || tooMany(`codes-day:${who}`, 40, 1440);
}

// The free mail plan sends 300 a day; stopping short of it avoids codes that arrive too late.
const MAIL_DAY = 250;
const mailSpent = async () => ((await RateCount.findById(windowOf('mail', 1440)).lean())?.n || 0) >= MAIL_DAY;
const countMail = () => tooMany('mail', MAIL_DAY, 1440);
const NO_MORE = 'No more codes can be emailed today. Please try again tomorrow.';

// Keyed with a server secret: a copy of the database alone cannot be used to guess the 6 digits.
const codeHash = (email, code) => createHmac('sha256', process.env.AUTH_SECRET || process.env.MONGO_URI)
  .update(`code:${email}:${code}`).digest('hex');

async function newCode(email, purpose, extra = {}) {
  const code = String(randomInt(1000000)).padStart(6, '0');
  await AuthCode.findOneAndUpdate(
    { email, purpose },
    { $set: { ...extra, codeHash: codeHash(email, code), attempts: 0, expiresAt: new Date(Date.now() + CODE_MINUTES * 60000) } },
    { upsert: true },
  );
  return code;
}

// Five guesses per code; a correct code works once.
async function useCode(email, purpose, code) {
  const found = await AuthCode.findOneAndUpdate(
    { email, purpose, expiresAt: { $gt: new Date() }, attempts: { $lt: 5 } },
    { $inc: { attempts: 1 } },
  );
  if (!found) return null;
  return AuthCode.findOneAndDelete({ _id: found._id, codeHash: codeHash(email, String(code || '').replace(/\D/g, '')) });
}

const letter = (code) => `Your MARSHAL code is ${code}\n\nIt works for ${CODE_MINUTES} minutes. If you did not ask for it, ignore this message.`;
const BAD_CODE = 'That code is not right or has expired. Check the latest email, or ask for a new code.';
const orGoogle = () => (google.enabled() ? ' You can also use "Continue with Google".' : '');
const noEmail = () => `This server cannot send codes yet. Please ask the organiser.${orGoogle()}`;
const SENT = 'If that address can receive it, a 6-digit code is on its way. Check spam too.';

const handle = (work) => async (req, res, next) => {
  try { await work(req, res); } catch (err) { next(err); }
};

const options = (req, res) => res.json({ google: google.enabled(), email: emailReady(), minPassword: passwords.MIN });

const me = handle(async (req, res) => {
  const user = req.user && await User.findById(req.user._id).select('+passwordHash');
  res.json({ user: view(user) || null });
});

const signupStart = handle(async (req, res) => {
  const email = cleanEmail(req.body.email);
  const name = cleanName(req.body.name);
  if (!emailReady()) return res.status(503).json({ error: noEmail() });
  if (!name) return res.status(400).json({ error: 'Please enter your name.' });
  if (!isEmail(email)) return res.status(400).json({ error: 'That email address does not look right.' });
  const problem = await passwords.problem(req.body.password, email);
  if (problem) return res.status(400).json({ error: problem });
  if (await tooManyCodes(req, email)) return slow(res);
  if (await mailSpent()) return res.status(429).json({ error: NO_MORE });
  const passwordHash = await passwords.hash(req.body.password);
  const existing = await accountFor(email);
  // Same reply either way, so nobody can find out who has an account here.
  const [subject, text] = existing?.passwordHash
    ? ['You already have a MARSHAL account', 'Someone tried to sign up with this email. You already have an account: sign in, or choose "Forgot password".']
    : ['Your MARSHAL code', letter(await newCode(email, 'signup', { name, passwordHash }))];
  try {
    await countMail();
    await sendOne(email, subject, text);
  } catch (err) {
    console.error('[email]', err.message);
    return res.status(503).json({ error: `We could not send the email just now. Try again in a minute.${orGoogle()}` });
  }
  res.json({ message: SENT });
});

const signupVerify = handle(async (req, res) => {
  const email = cleanEmail(req.body.email);
  if (await tooMany(`verify:${visitor(req)}`, 40, 15)) return slow(res);
  const used = await useCode(email, 'signup', req.body.code);
  if (!used) return res.status(400).json({ error: BAD_CODE });
  const user = await proveEmail(email, { name: used.name, passwordHash: used.passwordHash });
  await session.start(req, res, user._id);
  res.json({ user: view(user) });
});

const login = handle(async (req, res) => {
  const email = cleanEmail(req.body.email);
  const password = String(req.body.password || '');
  const near = `login:${email}:${visitor(req)}`;
  if (await tooMany(near, 8, 15) || await tooMany(`login:${email}`, 40, 60) || await tooMany(`logins:${visitor(req)}`, 60, 15)) return slow(res);
  if (!email || !password || password.length > 512) return res.status(401).json({ error: WRONG });
  const user = await accountFor(email);
  if (!await passwords.verify(password, user?.passwordHash)) return res.status(401).json({ error: WRONG });
  await RateCount.deleteOne({ _id: windowOf(near, 15) });
  await adopt(user).catch((err) => console.error(`[auth] could not move old timetables for ${user._id}: ${err.message}`));
  await session.start(req, res, user._id);
  res.json({ user: view(user) });
});

const resetStart = handle(async (req, res) => {
  const email = cleanEmail(req.body.email);
  if (!emailReady()) return res.status(503).json({ error: noEmail() });
  if (!isEmail(email)) return res.status(400).json({ error: 'That email address does not look right.' });
  if (await tooManyCodes(req, email)) return slow(res);
  if (await mailSpent()) return res.status(429).json({ error: NO_MORE });
  if (await accountFor(email)) {
    const code = await newCode(email, 'reset');
    await countMail();
    // Not awaited, so the reply takes the same time whether or not the account exists.
    sendOne(email, 'Your MARSHAL code', letter(code)).catch((err) => console.error('[email]', err.message));
  }
  res.json({ message: SENT });
});

const resetVerify = handle(async (req, res) => {
  const email = cleanEmail(req.body.email);
  if (await tooMany(`verify:${visitor(req)}`, 40, 15)) return slow(res);
  const problem = await passwords.problem(req.body.password, email); // before the code is spent
  if (problem) return res.status(400).json({ error: problem });
  if (!await useCode(email, 'reset', req.body.code)) return res.status(400).json({ error: BAD_CODE });
  const user = await proveEmail(email, { passwordHash: await passwords.hash(req.body.password) });
  await session.endAll(user._id);
  await session.start(req, res, user._id);
  res.json({ user: view(user) });
});

const logout = handle(async (req, res) => {
  await session.end(req, res);
  res.json({ ok: true });
});

const logoutEverywhere = handle(async (req, res) => {
  await session.end(req, res);
  await session.endAll(req.user._id);
  res.json({ ok: true });
});

const listSessions = handle(async (req, res) => {
  const rows = await Session.find({ userId: req.user._id, expiresAt: { $gt: new Date() } }).sort({ seenAt: -1 }).limit(50).lean();
  res.json({
    sessions: rows.map((s) => ({
      id: s._id, agent: s.agent || '', signedInAt: s.createdAt, lastSeenAt: s.seenAt, current: s._id === req.sessionId,
    })),
  });
});

const endSession = handle(async (req, res) => {
  const id = String(req.params.id);
  if (id === req.sessionId) await session.end(req, res);
  else await Session.deleteOne({ _id: id, userId: req.user._id }); // only your own devices
  res.json({ ok: true, current: id === req.sessionId });
});

const changePassword = handle(async (req, res) => {
  if (await tooMany(`change:${req.user._id}`, 8, 15)) return slow(res);
  const user = await User.findById(req.user._id).select('+passwordHash');
  if (!user.passwordHash || !await passwords.verify(String(req.body.current || ''), user.passwordHash)) {
    return res.status(400).json({ error: 'Your current password is not correct.' });
  }
  const problem = await passwords.problem(req.body.password, user.email);
  if (problem) return res.status(400).json({ error: problem });
  user.passwordHash = await passwords.hash(req.body.password);
  await user.save();
  await session.endAll(user._id, req.sessionId);
  res.json({ ok: true });
});

const rename = handle(async (req, res) => {
  const name = cleanName(req.body.name);
  if (!name) return res.status(400).json({ error: 'Please enter your name.' });
  const user = await User.findByIdAndUpdate(req.user._id, { name }, { new: true }).select('+passwordHash');
  res.json({ user: view(user) });
});

// Only paths inside this site, so sign-in can never forward someone elsewhere.
const safePath = (v) => (/^\/(?![/\\])[^\\\s]*$/.test(String(v || '')) ? String(v) : '/app');

const googleStart = handle(async (req, res) => {
  if (!google.enabled()) return res.redirect('/sign-in?error=google_off');
  const { flow, url } = google.begin();
  session.setCookie(res, 'oauth', Buffer.from(JSON.stringify({ ...flow, next: safePath(req.query.next) })).toString('base64url'), 600);
  return res.redirect(url);
});

const googleCallback = handle(async (req, res) => {
  const back = (error) => res.redirect(`${session.siteUrl()}/sign-in?error=${error}`);
  const saved = session.readCookie(req, 'oauth');
  session.setCookie(res, 'oauth', '', 0); // one use only
  try {
    const flow = saved ? JSON.parse(Buffer.from(saved, 'base64url').toString()) : null;
    if (req.query.error) return back('google_cancelled');
    if (!flow || !req.query.code || req.query.state !== flow.state) return back('google_expired');
    const claims = await google.finish(String(req.query.code), flow);
    let user = await User.findOne({ googleId: claims.sub });
    if (!user) {
      if (!google.ownsEmail(claims)) return back('google_email');
      const email = cleanEmail(claims.email);
      const existing = await accountFor(email);
      if (existing?.googleId && existing.googleId !== claims.sub) return back('google_other');
      user = await proveEmail(email, { name: cleanName(claims.name), googleId: claims.sub, avatarUrl: claims.picture });
    }
    await session.start(req, res, user._id);
    return res.redirect(`${session.siteUrl()}${safePath(flow.next)}`);
  } catch (err) {
    console.error('[google]', err.message);
    return back('google_failed');
  }
});

module.exports = {
  options, me, signupStart, signupVerify, login, resetStart, resetVerify, logout, logoutEverywhere,
  changePassword, rename, googleStart, googleCallback, listSessions, endSession,
};
