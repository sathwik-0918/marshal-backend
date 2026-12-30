// "Continue with Google" (OpenID Connect, code flow with PKCE). The secret never leaves the server.
const { randomBytes, createHash } = require('crypto');
const { siteUrl } = require('./session');

const enabled = () => Boolean(process.env.GOOGLE_CLIENT_ID && process.env.GOOGLE_CLIENT_SECRET);
const redirectUri = () => `${siteUrl()}/api/auth/google/callback`;
const random = () => randomBytes(32).toString('base64url');

function begin() {
  const flow = { state: random(), nonce: random(), verifier: random() };
  const url = `https://accounts.google.com/o/oauth2/v2/auth?${new URLSearchParams({
    client_id: process.env.GOOGLE_CLIENT_ID,
    redirect_uri: redirectUri(),
    response_type: 'code',
    scope: 'openid email profile',
    prompt: 'select_account',
    state: flow.state,
    nonce: flow.nonce,
    code_challenge: createHash('sha256').update(flow.verifier).digest('base64url'),
    code_challenge_method: 'S256',
  })}`;
  return { flow, url };
}

async function finish(code, flow) {
  const res = await fetch('https://oauth2.googleapis.com/token', {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({
      grant_type: 'authorization_code', code, redirect_uri: redirectUri(), code_verifier: flow.verifier,
      client_id: process.env.GOOGLE_CLIENT_ID, client_secret: process.env.GOOGLE_CLIENT_SECRET,
    }),
    signal: AbortSignal.timeout(10000),
  });
  if (!res.ok) throw new Error(`Google token exchange failed (${res.status})`);
  // The token comes straight from Google over HTTPS, so its claims can be read directly
  // (OpenID Connect Core 3.1.3.7); they are still checked one by one.
  const claims = JSON.parse(Buffer.from((await res.json()).id_token.split('.')[1], 'base64url').toString());
  const ok = ['https://accounts.google.com', 'accounts.google.com'].includes(claims.iss)
    && claims.aud === process.env.GOOGLE_CLIENT_ID
    && claims.exp * 1000 > Date.now()
    && claims.nonce === flow.nonce && claims.sub;
  if (!ok) throw new Error('Google sign-in reply did not pass the checks');
  return claims;
}

// Google vouches for an address only when it hosts it: Gmail, or a Workspace domain like a college's.
function ownsEmail(claims) {
  const domain = String(claims.email || '').split('@')[1]?.toLowerCase();
  return claims.email_verified === true && (['gmail.com', 'googlemail.com'].includes(domain) || claims.hd?.toLowerCase() === domain);
}

module.exports = { enabled, begin, finish, ownsEmail };
