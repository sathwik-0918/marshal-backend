const User = require('../models/User');
const Schedule = require('../models/Schedule');
const { ANY_CASE } = require('../services/notify');

// All AI calls share one free quota. When CREATOR_EMAILS is set, only those people and the
// managers of their timetables may use it. Everyone else can still view, search and download.
async function approvedCreator(req, res, next) {
  try {
    const emails = String(process.env.CREATOR_EMAILS || '').toLowerCase().split(/[,\s]+/).filter(Boolean);
    if (!emails.length || emails.includes(String(req.user.email).toLowerCase())) return next();
    const owners = (await User.find({ email: { $in: emails } }).collation(ANY_CASE).select('_id').lean()).map((u) => u._id);
    const allowed = req.schedule
      ? owners.some((id) => id.equals(req.schedule.ownerId))
      : await Schedule.exists({ ownerId: { $in: owners }, members: { $elemMatch: { userId: req.user._id, role: 'manager' } } });
    if (allowed) return next();
    return res.status(403).json({ error: 'Creating and changing timetables with AI is limited to approved staff here. Ask the organiser to add your email.' });
  } catch (err) {
    return next(err);
  }
}

module.exports = approvedCreator;
