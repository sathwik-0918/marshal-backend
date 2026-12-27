const Schedule = require('../models/Schedule');
const AuditLog = require('../models/AuditLog');
const User = require('../models/User');
const college = require('../services/college');
const { generateAccessCode } = require('../services/accessCode');

const isOwner = (req) => req.schedule.members.some((m) => m.userId.equals(req.user._id) && m.role === 'owner');

// Names appearing both here and in a linked timetable.
function common(mine, others) {
  const collect = (entries) => {
    const found = new Map();
    for (const e of entries) {
      for (const name of college.teacherNames(college.meta(e, 'faculty'))) found.set(`t:${college.teacherKey(name)}`, { name, kind: 'Teacher' });
      if (e.venue) found.set(`r:${college.roomKey(e.venue)}`, { name: e.venue, kind: 'Room', lab: /lab/i.test(`${e.title} ${e.venue}`) });
    }
    return found;
  };
  const theirs = collect(others);
  const plain = (n) => n.toLowerCase().replace(/[^a-z0-9]/g, '');
  return [...collect(mine)].filter(([key]) => theirs.has(key)).map(([key, value]) => {
    const other = theirs.get(key);
    // Show both spellings, so "R.Kiran" and "S.Kiran" can be told apart and unticked.
    const name = plain(other.name) === plain(value.name) ? value.name : `${value.name} / ${other.name}`;
    return { key, ...value, name, lab: value.lab || other.lab };
  });
}

async function overview(req, res, next) {
  try {
    const scheduleId = req.schedule._id;
    const entries = await college.weekly(scheduleId);
    const linked = (req.schedule.linkedIds || []).map(String);
    const mine = (await college.manageable(req.user._id)).filter((s) => String(s._id) !== String(scheduleId));
    const timetables = await college.weekly({ $in: mine.map((s) => s._id) });
    const withClasses = new Set(timetables.map((e) => String(e.scheduleId)));
    const partnerEntries = linked.length ? await college.weekly({ $in: linked }) : [];
    const skip = new Set(req.schedule.notShared || []);

    const taken = (await college.committedElsewhere(req.schedule)).map((b) => ({
      ...college.slot({ weekday: b.day, startTime: b.start, endTime: b.end, venue: b.venue, metadata: [`faculty: ${b.faculty}`] }), dept: b.dept,
    }));
    const clashes = new Set();
    for (const e of entries) {
      const own = college.slot(e);
      for (const other of taken.filter((t) => college.clash(own, t))) {
        const who = college.teacherNames(college.meta(e, 'faculty')).filter((n) => other.teachers.includes(college.teacherKey(n)));
        clashes.add(`${who.join(', ') || e.venue}: ${own.day} ${own.start} is also booked in ${other.dept}.`);
      }
    }

    const users = await User.find({ _id: { $in: req.schedule.members.map((m) => m.userId) } }).select('name email').lean();
    const byId = new Map(users.map((u) => [String(u._id), u]));
    res.json({
      isOwner: isOwner(req),
      visibility: req.schedule.visibility,
      accessCode: req.schedule.accessCode || '',
      years: [...new Set(entries.map((e) => college.yearOf(college.meta(e, 'section'))).filter(Boolean))].sort(),
      members: req.schedule.members.filter((m) => m.role === 'owner' || m.role === 'manager').map((m) => ({
        userId: m.userId, role: m.role, years: m.years || [], name: byId.get(String(m.userId))?.name, email: byId.get(String(m.userId))?.email,
      })),
      timetables: mine.filter((s) => withClasses.has(String(s._id))).map((s) => ({ _id: s._id, name: s.name, linked: linked.includes(String(s._id)) })),
      shared: common(entries, partnerEntries).map((c) => ({ ...c, on: !skip.has(c.key) })),
      clashes: [...clashes].slice(0, 30),
    });
  } catch (err) {
    next(err);
  }
}

// Connects both sides. Ordinary rooms with the same number are usually in different blocks, so only labs start as shared.
async function link(schedule, userId, ids, notShared) {
  const allowed = new Map((await college.manageable(userId)).map((s) => [String(s._id), s]));
  const wanted = [...new Set(ids.map(String))].filter((id) => allowed.has(id) && id !== String(schedule._id));
  const before = (schedule.linkedIds || []).map(String);
  const added = wanted.filter((id) => !before.includes(id));
  const removed = before.filter((id) => allowed.has(id) && !wanted.includes(id));
  const kept = before.filter((id) => !allowed.has(id)); // links someone else made stay
  const mine = await college.weekly(schedule._id);
  const fresh = added.length ? common(mine, await college.weekly({ $in: added })) : [];
  const skip = new Set(notShared ?? schedule.notShared ?? []);
  fresh.filter((c) => c.kind === 'Room' && !c.lab).forEach((c) => skip.add(c.key));

  // The other departments are updated first: if that fails, this one does not show as connected.
  if (wanted.length) {
    const theirs = common(mine, await college.weekly({ $in: wanted }));
    const shared = theirs.filter((c) => !skip.has(c.key)).map((c) => c.key);
    await Schedule.updateMany({ _id: { $in: wanted } }, { $addToSet: { linkedIds: schedule._id } });
    await Schedule.updateMany({ _id: { $in: wanted } }, { $pull: { notShared: { $in: shared } } });
    await Schedule.updateMany({ _id: { $in: wanted } }, { $addToSet: { notShared: { $each: [...skip] } } });
  }
  if (removed.length) await Schedule.updateMany({ _id: { $in: removed } }, { $pull: { linkedIds: schedule._id } });
  schedule.linkedIds = [...kept, ...wanted];
  schedule.notShared = [...skip];
  await schedule.save();
}

async function setLinks(req, res, next) {
  try {
    if (!isOwner(req)) return res.status(403).json({ error: 'Only the owner can connect departments.' });
    const { ids, notShared } = req.body;
    if (!Array.isArray(ids) || ids.length > 30) return res.status(400).json({ error: 'Choose which timetables to connect.' });
    await link(req.schedule, req.user._id, ids, Array.isArray(notShared) ? notShared.map(String) : undefined);
    await AuditLog.create({ scheduleId: req.schedule._id, action: 'departments_linked', performedBy: req.user._id, after: { ids, notShared } });
    res.json({ ok: true });
  } catch (err) {
    next(err);
  }
}

async function setYears(req, res, next) {
  try {
    if (!isOwner(req)) return res.status(403).json({ error: 'Only the owner can choose who edits which year.' });
    const member = req.schedule.members.find((m) => String(m.userId) === req.params.userId);
    if (!member || member.role !== 'manager') return res.status(400).json({ error: 'Years can only be set for a manager.' });
    member.years = (req.body.years || []).map(String).filter((y) => /^[1-4]$/.test(y));
    await req.schedule.save();
    res.json({ years: member.years });
  } catch (err) {
    next(err);
  }
}

async function newCode(req, res, next) {
  try {
    if (!isOwner(req)) return res.status(403).json({ error: 'Only the owner can reset the link.' });
    req.schedule.accessCode = generateAccessCode();
    await req.schedule.save();
    res.json({ accessCode: req.schedule.accessCode });
  } catch (err) {
    next(err);
  }
}

module.exports = { overview, setLinks, setYears, newCode, link };
