// Rules that span timetables: departments sharing teachers and rooms, and year coordinators.
const Schedule = require('../models/Schedule');
const ReferenceEntry = require('../models/ReferenceEntry');
const DayChange = require('../models/DayChange');

const TITLES = new Set(['mr', 'mrs', 'ms', 'dr', 'prof', 'sir', 'madam', 'miss', 'smt']);
const meta = (e, name) => (e.metadata || []).map((m) => new RegExp(`^\\s*${name}\\s*:\\s*(.*)`, 'i').exec(m)?.[1]).find(Boolean)?.trim() || '';
const yearOf = (section) => /^([1-4])-/.exec(section)?.[1] || '';
// Same rule as the planner: a second teacher is never missed, and "(Asst)" is not part of a name.
const teacherNames = (value) => String(value || '')
  .replace(/\((?:[^)]*\b(?:asst|assistant|co-?faculty|in-?charge|coordinator)\b[^)]*)\)/gi, '')
  .split(/[,;/&+]|\band\b/i).map((n) => n.trim()).filter(Boolean);
// The planner's rule: "Mrs.aparna" and "Mrs.M.Aparna" are one teacher; "R.Kiran" and "S.Kiran" are two.
const GENDER = { mr: 'm', sir: 'm', mrs: 'f', ms: 'f', miss: 'f', smt: 'f', madam: 'f' };
function nameParts(name) {
  const words = String(name).toLowerCase().split(/[\s.]+/).filter(Boolean);
  const bare = words.filter((w) => !TITLES.has(w));
  return {
    core: bare.filter((w) => w.length > 1).join(' ') || String(name).trim().toLowerCase(),
    initials: bare.filter((w) => w.length === 1).join(''),
    gender: words.map((w) => GENDER[w]).find(Boolean) || '',
  };
}
const differs = (x, y) => Boolean(x && y && x !== y);
function samePerson(a, b) {
  const p = nameParts(a);
  const q = nameParts(b);
  return p.core === q.core && !differs(p.initials, q.initials) && !differs(p.gender, q.gender);
}
const teacherKey = (name) => nameParts(name).core;
const roomKey = (room) => String(room || '').toLowerCase().replace(/[^a-z0-9]/g, '');
const pad = (t) => String(t || '').padStart(5, '0');
const slot = (e) => ({
  title: e.title, day: e.weekday, start: pad(e.startTime), end: pad(e.endTime),
  room: roomKey(e.venue), teachers: teacherNames(meta(e, 'faculty')),
});
const overlaps = (a, b) => a.day === b.day && a.start < b.end && b.start < a.end;
const clash = (a, b) => overlaps(a, b)
  && ((a.room && a.room === b.room) || a.teachers.some((n) => b.teachers.some((m) => samePerson(n, m))));
const busySlot = (b) => ({
  ...slot({ weekday: b.day, startTime: b.start, endTime: b.end, venue: b.venue, metadata: [`faculty: ${b.faculty}`] }), dept: b.dept,
});

const weekly = (scheduleId) => ReferenceEntry.find({ scheduleId, entryType: 'recurring_weekly', startTime: { $ne: null } }).lean();

// Timetables this person may connect: owner, or a manager who is not limited to certain years.
async function manageable(userId) {
  const list = await Schedule.find({ 'members.userId': userId, status: { $ne: 'archived' } }).select('name members linkedIds notShared');
  return list.filter((s) => s.members.some((m) => m.userId.equals(userId)
    && (m.role === 'owner' || (m.role === 'manager' && !m.years?.length))));
}

const WEEKDAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

// One timetable's classes on one date, after its one-day changes (the same steps the planner follows).
function onDate(entries, saved, day) {
  let list = entries.filter((e) => e.weekday === day).map((e) => ({ ...e, key: String(e._id) }));
  saved.forEach((change, n) => {
    const before = new Set(list.map((e) => e.key));
    const touched = new Set(change.changes.filter((c) => c.id).map((c) => c.id));
    list = list.filter((e) => !touched.has(e.key));
    change.changes.forEach((c, i) => {
      if (!c.to || (c.id && !before.has(c.id))) return;
      list.push({
        key: c.id || `extra-${n}-${i}`, scheduleId: change.scheduleId, title: c.to.title, weekday: day,
        startTime: c.to.start, endTime: c.to.end, venue: c.to.venue, metadata: [`faculty: ${c.to.faculty}`],
      });
    });
  });
  return list;
}

// Classes booked in other timetables: the weekly ones, or what really happens on a date.
// Names listed in notShared are different people or rooms.
async function committed(ids, notShared = [], date = '') {
  if (!ids?.length) return [];
  const others = await Schedule.find({ _id: { $in: ids }, status: { $ne: 'archived' } }).select('name').lean();
  const names = new Map(others.map((s) => [String(s._id), s.name]));
  const skip = new Set(notShared);
  let entries = await weekly({ $in: [...names.keys()] });
  const isLab = (e) => /\blab|lab(s|oratory)?\b/i.test(`${e.title} ${e.venue}`);
  const labs = new Set(entries.filter(isLab).map((e) => roomKey(e.venue)));
  if (date) {
    const day = WEEKDAYS[new Date(`${date}T00:00:00Z`).getUTCDay()];
    const saved = await DayChange.find({ scheduleId: { $in: [...names.keys()] }, date }).sort({ _id: 1 }).lean();
    const of = (list, id) => list.filter((e) => String(e.scheduleId) === id);
    entries = [...names.keys()].flatMap((id) => onDate(of(entries, id), of(saved, id), day));
  }
  return entries.map((e) => ({
    lab: labs.has(roomKey(e.venue)),
    day: e.weekday, start: pad(e.startTime), end: pad(e.endTime), dept: names.get(String(e.scheduleId)),
    venue: skip.has(`r:${roomKey(e.venue)}`) ? '' : e.venue || '',
    faculty: teacherNames(meta(e, 'faculty')).filter((n) => !skip.has(`t:${teacherKey(n)}`)).join(', '),
  })).filter((b) => b.venue || b.faculty);
}

// Every timetable connected to these, directly or through another (CSE - Common block - ECE).
// Links are followed both ways, so a half-saved link still protects both sides.
async function connected(ids) {
  const seen = new Set(ids.map(String));
  let frontier = [...seen];
  while (frontier.length && seen.size <= 40) {
    const found = await Schedule.find({
      status: { $ne: 'archived' }, $or: [{ _id: { $in: frontier } }, { linkedIds: { $in: frontier } }],
    }).select('linkedIds').lean();
    frontier = [...new Set(found.flatMap((s) => [s._id, ...(s.linkedIds || [])].map(String)))].filter((id) => !seen.has(id));
    frontier.forEach((id) => seen.add(id));
  }
  return [...seen];
}
const partnersOf = async (schedule) => (await connected([schedule._id])).filter((id) => id !== String(schedule._id));
// Teachers and labs travel between blocks; same-numbered classrooms in other blocks are different rooms.
const sharedOnly = (list) => list.map((b) => (b.lab ? b : { ...b, venue: '' })).filter((b) => b.venue || b.faculty);

async function committedElsewhere(schedule, date, ids) {
  const all = ids || await partnersOf(schedule);
  const direct = new Set((schedule.linkedIds || []).map(String));
  const near = await committed(all.filter((id) => direct.has(id)), schedule.notShared, date);
  const far = await committed(all.filter((id) => !direct.has(id)), schedule.notShared, date);
  return [...near, ...sharedOnly(far)];
}

// For each coming date on which a linked department changed something: what it has booked that day.
async function busyByDate(schedule, from) {
  const ids = await partnersOf(schedule);
  if (!ids.length) return {};
  const dates = await DayChange.distinct('date', { scheduleId: { $in: ids }, date: { $gte: from } });
  const list = dates.sort().slice(0, 30);
  return Object.fromEntries(await Promise.all(list.map(async (d) => [d, await committedElsewhere(schedule, d, ids)])));
}

const sayDate = (date) => new Date(`${date}T00:00:00Z`)
  .toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', timeZone: 'UTC' });

// The planner checks a weekly change against the weekly timetables. This checks the dates that
// differ from them: one-day changes already saved here or in a connected department.
async function dateWarnings(schedule, entries, changes, from) {
  const moved = changes.map((c, i) => ({ ...c, key: c.id || `new-${i}` })).filter((c) => c.to);
  if (!moved.length) return [];
  const ids = await partnersOf(schedule);
  const dates = await DayChange.distinct('date', { scheduleId: { $in: [schedule._id, ...ids] }, date: { $gte: from } });
  if (!dates.length) return [];
  const touched = new Set(changes.map((c) => c.id).filter(Boolean));
  const after = [
    ...entries.filter((e) => !touched.has(String(e._id))),
    ...moved.map(({ key, to }) => ({
      _id: key, title: to.title, weekday: to.day, startTime: to.start, endTime: to.end, venue: to.venue,
      metadata: [`faculty: ${to.faculty}`],
    })),
  ];
  const mine = await DayChange.find({ scheduleId: schedule._id, date: { $in: dates } }).sort({ _id: 1 }).lean();
  const warnings = [];
  for (const date of dates.sort().slice(0, 30)) {
    const day = WEEKDAYS[new Date(`${date}T00:00:00Z`).getUTCDay()];
    const saved = mine.filter((d) => d.date === date);
    const overridden = new Set(saved.flatMap((d) => d.changes.map((c) => c.id)));
    const check = moved.filter((c) => c.to.day === day && !overridden.has(c.key));
    if (!check.length) continue;
    const checked = new Set(check.map((c) => c.key));
    const taken = [
      ...onDate(after, saved, day).filter((e) => !checked.has(e.key)).map((e) => ({ ...slot(e), dept: 'this timetable' })),
      ...(await committedElsewhere(schedule, date, ids)).map(busySlot),
    ];
    for (const { to } of check) {
      const item = slot({ title: to.title, weekday: to.day, startTime: to.start, endTime: to.end, venue: to.venue, metadata: [`faculty: ${to.faculty}`] });
      // The same subject, time and room is the same joint class, not a clash.
      const other = taken.find((t) => clash(item, t) && !(t.title === item.title && t.start === item.start && t.room === item.room));
      if (other) {
        warnings.push(`On ${sayDate(date)}, ${to.title} at ${to.start} would overlap a one-day change in ${other.dept}. `
          + 'The weekly change can still be saved; ask for a one-day change for that date.');
      }
    }
  }
  return [...new Set(warnings)].slice(0, 5);
}

// Teachers and labs already booked in the timetables the person chose to keep clear of.
// Same-numbered classrooms in different blocks are different rooms, so those are ignored.
async function bookedIn(userId, ids) {
  if (!Array.isArray(ids) || !ids.length) return [];
  const allowed = (await manageable(userId)).filter((s) => ids.includes(String(s._id)));
  return sharedOnly(await committed(await connected(allowed.map((s) => s._id))));
}

// Years present in a timetable, e.g. Set {'2', '3'}; empty for a single-year one.
const yearsIn = async (scheduleId) => new Set(
  (await weekly(scheduleId)).map((e) => yearOf(meta(e, 'section'))).filter(Boolean));

// Sentence describing the first clash between new classes and other departments, or ''.
function clashElsewhere(busy, mine) {
  const taken = busy.map(busySlot);
  for (const item of mine) {
    const other = taken.find((t) => clash(item, t));
    if (other) return `${item.title} on ${item.day} at ${item.start} needs a teacher or room that ${other.dept} is using then.`;
  }
  return '';
}

// null = may change everything.
function editableYears(req) {
  const me = req.schedule.members.find((m) => m.userId.equals(req.user._id));
  return me?.role === 'manager' && me.years?.length ? [...me.years] : null;
}

const withinScope = (years, sections) => !years
  || sections.every((s) => String(s || '').split(',').every((x) => years.includes(yearOf(x.trim()))));

module.exports = {
  meta, yearOf, teacherNames, teacherKey, roomKey, slot, clash, weekly, manageable,
  committed, committedElsewhere, clashElsewhere, editableYears, withinScope, bookedIn, yearsIn, busyByDate,
  samePerson, connected, dateWarnings,
};
