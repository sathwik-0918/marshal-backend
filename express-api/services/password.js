// Passwords are stored as scrypt hashes (OWASP settings, built into Node, no add-on needed).
const { randomBytes, scrypt, timingSafeEqual, createHash } = require('crypto');

const N = 2 ** 15;
const R = 8;
const P = 3;
const MIN = 15; // NIST SP 800-63B-4: a password used on its own needs 15
const MAX = 128;

const derive = (password, salt, n, r, p) => new Promise((resolve, reject) => {
  scrypt(password.normalize('NFC'), salt, 32, { N: n, r, p, maxmem: 256 * n * r }, (err, key) => (err ? reject(err) : resolve(key)));
});

async function hash(password) {
  const salt = randomBytes(16);
  const key = await derive(password, salt, N, R, P);
  return ['s1', N, R, P, salt.toString('base64url'), key.toString('base64url')].join('$');
}

// Checking an unknown email takes as long as a wrong password, so addresses cannot be probed.
const DUMMY = `s1$${N}$${R}$${P}$${'A'.repeat(22)}$${'A'.repeat(43)}`;

async function verify(password, stored) {
  const [, n, r, p, salt, key] = String(stored || DUMMY).split('$');
  const actual = await derive(password, Buffer.from(salt, 'base64url'), Number(n), Number(r), Number(p));
  const expected = Buffer.from(key, 'base64url');
  return Boolean(stored) && actual.length === expected.length && timingSafeEqual(actual, expected);
}

// Asks Have I Been Pwned with only the first 5 characters of a fingerprint, never the password.
async function breached(password) {
  const sha = createHash('sha1').update(password.normalize('NFC')).digest('hex').toUpperCase();
  try {
    const res = await fetch(`https://api.pwnedpasswords.com/range/${sha.slice(0, 5)}`, {
      headers: { 'Add-Padding': 'true', 'User-Agent': 'marshal-sign-in' },
      signal: AbortSignal.timeout(2500),
    });
    if (!res.ok) return false;
    return (await res.text()).split('\n').some((line) => {
      const [suffix, count] = line.trim().split(':');
      return suffix === sha.slice(5) && Number(count) > 0;
    });
  } catch {
    return false; // their outage must not stop people signing up
  }
}

// Returns why a new password is not acceptable, or '' when it is fine.
async function problem(password, email) {
  if (typeof password !== 'string') return 'Please choose a password.';
  const length = [...password.normalize('NFC')].length;
  if (length < MIN) return `Use at least ${MIN} characters. A short sentence works well.`;
  if (length > MAX) return `Use at most ${MAX} characters.`;
  const name = String(email).split('@')[0].toLowerCase();
  if (name.length > 3 && password.toLowerCase().includes(name)) return 'Do not put your email name inside the password.';
  if (await breached(password)) return 'This password has appeared in a known data leak, so others may try it. Please choose a different one.';
  return '';
}

module.exports = { hash, verify, problem, MIN };
