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

// Older records with the same email can never be signed into, so their timetables move across.
async function adopt(user) {
  const others = await User.find({ email: user.email, _id: { $ne: user._id }, passwordHash: null, googleId: null })
    .collation(ANY_CASE).select('_id').lean();
  for (const { _id: old } of others) {
    await Schedule.updateMany(
      { $and: [{ 'members.userId': old }, { 'members.userId': { $ne: user._id } }] },
      { $set: { 'members.$[m].userId': user._id } },
      { arrayFilters: [{ 'm.userId': old }] },
    );
    await Schedule.updateMany({ ownerId: old }, { $set: { ownerId: user._id } });
  }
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
  await adopt(user);
  await resolvePendingInvitesForUser(user);
  return user;
}

module.exports = { accountFor, adopt, proveEmail };
