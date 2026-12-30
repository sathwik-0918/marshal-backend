// One place that turns a proven email address into an account.
const User = require('../models/User');
const Schedule = require('../models/Schedule');
const { ANY_CASE } = require('./notify');
const { resolvePendingInvitesForUser } = require('./pendingInvites');

async function accountFor(email) {
  const users = await User.find({ email }).collation(ANY_CASE).select('+passwordHash');
  if (users.length < 2) return users[0] || null;
  // Old duplicates: keep the one already in use, else the one that belongs to a timetable.
  const used = users.find((u) => u.passwordHash || u.googleId);
  if (used) return used;
  const schedule = await Schedule.findOne({ 'members.userId': { $in: users.map((u) => u._id) } }).select('members').lean();
  return users.find((u) => schedule?.members.some((m) => String(m.userId) === String(u._id))) || users[users.length - 1];
}

// Call only after the person has shown the email is theirs.
async function proveEmail(email, { name, passwordHash, googleId, avatarUrl }) {
  let user = await accountFor(email);
  if (!user) user = new User({ email, name: name || email.split('@')[0] });
  if (user.name === 'Unnamed' && name) user.name = name;
  if (passwordHash) user.passwordHash = passwordHash;
  if (googleId) user.googleId = googleId;
  if (avatarUrl) user.avatarUrl = avatarUrl;
  await user.save();
  await resolvePendingInvitesForUser(user);
  return user;
}

module.exports = { accountFor, proveEmail };
