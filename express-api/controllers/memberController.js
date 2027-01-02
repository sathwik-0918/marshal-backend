const User = require('../models/User');
const Activity = require('../models/Activity');
const PendingInvite = require('../models/PendingInvite');
const { addPendingInvite } = require('../services/pendingInvites');
const { ROLE_RANK } = require('../middleware/scheduleAccess');
const Person = require('../models/Person');
const college = require('../services/college');
const { ANY_CASE } = require('../services/notify');

// A year coordinator may add, change or remove only students of their own years.
async function notMyStudent(req, email) {
  const scope = college.editableYears(req);
  if (!scope) return false;
  const person = email && await Person.findOne({ scheduleId: req.schedule._id, email: email.toLowerCase() }).lean();
  return !(person?.type === 'Student' && college.withinScope(scope, [person.section]));
}
async function outsideYears(req, userId) {
  if (!college.editableYears(req)) return false;
  const user = await User.findById(userId).select('email').lean();
  return notMyStudent(req, user?.email);
}
const NOT_YOURS = 'You can change or remove only students of the years you coordinate.';

async function listMembers(req, res, next) {
  try {
    // Email addresses and waiting invitations are only for those who run the timetable.
    const manages = ROLE_RANK[req.scheduleRole] >= ROLE_RANK.manager;
    await req.schedule.populate('members.userId', manages ? 'name email avatarUrl' : 'name avatarUrl');
    const pending = manages ? await PendingInvite.find({ scheduleId: req.schedule._id, activityIds: { $size: 0 } }) : [];
    res.json({ members: req.schedule.members.filter((m) => m.userId), pending });
  } catch (err) {
    next(err);
  }
}

async function addMember(req, res, next) {
  try {
    const { role } = req.body;
    const email = String(req.body.email || '').trim().toLowerCase();
    if (!email || !role) return res.status(400).json({ error: 'Enter an email address and choose a role.' });
    if (!Object.keys(ROLE_RANK).includes(role)) return res.status(400).json({ error: 'Invalid role' });
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) return res.status(400).json({ error: 'Enter a full email address, like name@example.com.' });

    const elevated = role === 'owner' || role === 'manager';
    const requesterRole = req.schedule.members.find((m) => m.userId.equals(req.user._id))?.role;
    if (elevated && requesterRole !== 'owner') {
      return res.status(403).json({ error: 'Only the owner can grant owner or manager access' });
    }

    const years = role === 'manager'
      ? [].concat(req.body.years || []).map(String).filter((y) => /^[1-4]$/.test(y)) : [];
    if (await notMyStudent(req, email)) {
      return res.status(403).json({ error: 'You can add only students of the years you coordinate. Add them first under "People and notifications".' });
    }
    const existingUser = await User.findOne({ email }).collation(ANY_CASE);

    if (existingUser) {
      const member = req.schedule.members.find((m) => m.userId.equals(existingUser._id));
      if (member) {
        // A teacher already on the timetable can be made a year coordinator.
        if (role !== 'manager' || req.body.years === undefined || member.role === 'owner') {
          return res.status(409).json({ error: 'Already a member of this schedule' });
        }
        Object.assign(member, { role, years });
      } else req.schedule.members.push({ userId: existingUser._id, role, years });
      await req.schedule.save();
      return res.status(201).json({ status: 'added', member: { userId: existingUser._id, role } });
    }

    const invite = await addPendingInvite(req.schedule._id, email, role, null, req.user._id, years);
    res.status(201).json({ status: 'pending', invite });
  } catch (err) {
    next(err);
  }
}

async function changeMemberRole(req, res, next) {
  try {
    const { role } = req.body;
    const targetUserId = req.params.userId;
    if (!['owner', 'manager', 'stakeholder', 'viewer'].includes(role)) {
      return res.status(400).json({ error: 'Invalid role' });
    }

    const requesterRole = req.schedule.members.find((m) => m.userId.equals(req.user._id))?.role;
    const targetMember = req.schedule.members.find((m) => m.userId.toString() === targetUserId);
    if (!targetMember) return res.status(404).json({ error: 'This user is not a member of this schedule' });

    // Touching owner/manager status in EITHER direction needs owner
    // authority - a manager can freely manage stakeholders/viewers,
    // but can't promote or demote another manager or the owner.
    const touchesElevated = ['owner', 'manager'].includes(role) || ['owner', 'manager'].includes(targetMember.role);
    if (touchesElevated && requesterRole !== 'owner') {
      return res.status(403).json({ error: 'Only the owner can change owner or manager access' });
    }

    if (targetMember.role === 'owner' && role !== 'owner') {
      const ownerCount = req.schedule.members.filter((m) => m.role === 'owner').length;
      if (ownerCount <= 1) {
        return res.status(400).json({ error: 'This schedule needs at least one owner - promote someone else first' });
      }
    }

    if (await outsideYears(req, targetUserId)) return res.status(403).json({ error: NOT_YOURS });

    targetMember.role = role;
    await req.schedule.save();
    res.json({ userId: targetUserId, role });
  } catch (err) {
    next(err);
  }
}

async function removeMember(req, res, next) {
  try {
    const targetUserId = req.params.userId;
    const requesterRole = req.schedule.members.find((m) => m.userId.equals(req.user._id))?.role;
    const targetMember = req.schedule.members.find((m) => m.userId.toString() === targetUserId);
    if (!targetMember) return res.status(404).json({ error: 'This user is not a member of this schedule' });

    const isSelf = req.user._id.toString() === targetUserId;
    if (!isSelf) {
      // No route-level role gate here on purpose - anyone must be able
      // to remove THEMSELVES (leave a schedule) regardless of their own
      // role, so the nuanced checks live here instead of in middleware.
      const requesterRank = ROLE_RANK[requesterRole] ?? -1;
      if (requesterRank < ROLE_RANK.manager) {
        return res.status(403).json({ error: 'Only a manager or owner can remove another member' });
      }
      if (['owner', 'manager'].includes(targetMember.role) && requesterRole !== 'owner') {
        return res.status(403).json({ error: 'Only the owner can remove an owner or manager' });
      }
      if (await outsideYears(req, targetUserId)) return res.status(403).json({ error: NOT_YOURS });
    }

    if (targetMember.role === 'owner') {
      const ownerCount = req.schedule.members.filter((m) => m.role === 'owner').length;
      if (ownerCount <= 1) {
        return res.status(400).json({ error: 'This schedule needs at least one owner - promote someone else before removing the last one' });
      }
    }

    req.schedule.members = req.schedule.members.filter((m) => m.userId.toString() !== targetUserId);
    await req.schedule.save();

    // A removed member shouldn't linger as a stakeholder on activities
    // they no longer have any access to.
    await Activity.updateMany(
      { scheduleId: req.schedule._id },
      { $pull: { stakeholders: { userId: targetUserId } } }
    );

    res.json({ removed: targetUserId });
  } catch (err) {
    next(err);
  }
}

module.exports = { listMembers, addMember, changeMemberRole, removeMember };