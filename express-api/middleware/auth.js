// Full version: Clerk does the signing in.
const { clerkMiddleware, getAuth, clerkClient } = require('@clerk/express');
const User = require('../models/User');
const { proveEmail } = require('../services/accounts');

// Reads the Clerk session if there is one. Never blocks: public routes stay open.
const clerkAuth = clerkMiddleware();

async function linkUser(clerkId) {
  const known = await User.findOne({ clerkId });
  if (known) return known;

  const profile = await clerkClient.users.getUser(clerkId);
  const address = profile.emailAddresses.find((e) => e.id === profile.primaryEmailAddressId) || profile.emailAddresses[0];
  const email = address?.emailAddress || '';
  const name = `${profile.firstName ?? ''} ${profile.lastName ?? ''}`.trim() || email.split('@')[0] || 'Unnamed';

  // A verified address joins the account already made with it, with its timetables and invitations.
  const user = address?.verification?.status === 'verified'
    ? await proveEmail(email, { name, avatarUrl: profile.imageUrl })
    : new User({ name, email: email || `${clerkId}@unverified.local`, avatarUrl: profile.imageUrl });
  user.clerkId = clerkId;
  await user.save();
  return user;
}

// A new person's first page asks several things at once: make their account only once.
const linking = new Map();
function userFor(clerkId) {
  if (!linking.has(clerkId)) linking.set(clerkId, linkUser(clerkId).finally(() => linking.delete(clerkId)));
  return linking.get(clerkId);
}

async function requireAuthentication(req, res, next) {
  try {
    const { userId } = getAuth(req);
    if (!userId) return res.status(401).json({ error: 'Please sign in to continue.' });
    req.user = await userFor(userId);
    return next();
  } catch (err) {
    return next(err);
  }
}

async function attachUserIfPresent(req, res, next) {
  try {
    const { userId } = getAuth(req);
    if (userId) req.user = await userFor(userId);
    next();
  } catch (err) {
    next(err);
  }
}

module.exports = { clerkAuth, requireAuthentication, attachUserIfPresent };
