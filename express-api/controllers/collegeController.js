const Schedule = require('../models/Schedule');
const AuditLog = require('../models/AuditLog');
const User = require('../models/User');
const college = require('../services/college');
const { together } = require('../utils/transaction');
const { generateAccessCode } = require('../services/accessCode');

const isOwner = (req) => req.schedule.members.some((m) => m.userId.equals(req.user._id) && m.role === 'owner');

// Names appearing both here and in a linked timetable.
function common(mine, others) {
  const collect = (entries) => {
    const found = new Map();
    for (const e of entries) {
      for (const name of college.teacherNames(college.meta(e, 'faculty'))) {
        const id = `t:${college.teacherKey(name)}`;
        const spellings = found.get(id)?.spellings || new Set();
        found.set(id, { name, kind: 'Teacher', spellings: spellings.add(name) });
      }
      if (e.venue) found.set(`r:${college.roomKey(e.venue)}`, { name: e.venue, kind: 'Room', lab: /lab/i.test(`${e.title} ${e.venue}`) });
    }
    return found;
  };
  const theirs = collect(others);
  const plain = (n) => n.toLowerCase().replace(/[^a-z0-9]/g, '');
  return [...collect(mine)].flatMap(([key, { spellings, ...value }]) => {
    const other = theirs.get(key);
    if (!other) return [];
    // For teachers, find a pair of spellings that can be one person.
    let pair = [value.name, other.name];
    if (spellings) {
      pair = [...spellings].flatMap((a) => [...other.spellings].map((b) => [a, b])).find(([a, b]) => college.samePerson(a, b));
      if (!pair) return [];
    }
    const name = plain(pair[0]) === plain(pair[1]) ? pair[0] : `${pair[0]} / ${pair[1]}`;
    return [{ key, ...value, name, lab: value.lab || other.lab }];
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
    const far = (await college.connected([scheduleId])).filter((id) => id !== String(scheduleId) && !linked.includes(id));
    const farEntries = far.length ? await college.weekly({ $in: far }) : [];
    const through = far.length ? await Schedule.find({ _id: { $in: far }, status: { $ne: 'archived' } }).select('name').lean() : [];
    const sharedNames = [...new Map([
      ...common(entries, farEntries).filter((c) => c.kind === 'Teacher' || c.lab),
      ...common(entries, partnerEntries),
    ].map((c) => [c.key, c])).values()];

    const taken = (await college.committedElsewhere(req.schedule)).map((b) => ({
      ...college.slot({ weekday: b.day, startTime: b.start, endTime: b.end, venue: b.venue, metadata: [`faculty: ${b.faculty}`] }), dept: b.dept,
    }));
    const clashes = new Set();
    for (const e of entries) {
      const own = college.slot(e);
      for (const other of taken.filter((t) => college.clash(own, t))) {
        const who = college.teacherNames(college.meta(e, 'faculty')).filter((n) => other.teachers.some((m) => college.samePerson(n, m)));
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
      shared: sharedNames.map((c) => ({ ...c, on: !skip.has(c.key) })),
      through: through.map((s) => s.name),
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

  const theirs = wanted.length ? common(mine, await college.weekly({ $in: wanted })) : [];
  const shared = theirs.filter((c) => !skip.has(c.key)).map((c) => c.key);
  await together(async (session) => {
    const opts = session ? { session } : {};
    // Without transactions the order still matters: this side shows as connected only at the end.
    if (wanted.length) {
      const partners = { _id: { $in: wanted } };
      await Schedule.updateMany(partners, { $addToSet: { linkedIds: schedule._id } }, opts);
      await Schedule.updateMany(partners, { $pull: { notShared: { $in: shared } } }, opts);
      await Schedule.updateMany(partners, { $addToSet: { notShared: { $each: [...skip] } } }, opts);
    }
    if (removed.length) await Schedule.updateMany({ _id: { $in: removed } }, { $pull: { linkedIds: schedule._id } }, opts);
    schedule.linkedIds = [...kept, ...wanted];
    schedule.notShared = [...skip];
    await schedule.save(opts);
  });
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
