// Rules that span timetables: departments sharing teachers and rooms, and year coordinators.
const Schedule = require('../models/Schedule');
const ReferenceEntry = require('../models/ReferenceEntry');
const DayChange = require('../models/DayChange');

const TITLES = new Set(['mr', 'mrs', 'ms', 'dr', 'prof', 'sir', 'madam', 'miss', 'smt']);
const meta = (e, name) => (e.metadata || []).map((m) => new RegExp(`^\\s*${name}\\s*:\\s*(.*)`, 'i').exec(m)?.[1]).find(Boolean)?.trim() || '';
const yearOf = (section) => /^([1-4])-/.exec(section)?.[1] || '';
const teacherNames = (value) => String(value || '').split(/[,/&]/).map((n) => n.trim()).filter(Boolean);
const teacherKey = (name) => name.toLowerCase().split(/[\s.]+/).filter((w) => w.length > 1 && !TITLES.has(w)).join(' ') || name.trim().toLowerCase();
const roomKey = (room) => String(room || '').toLowerCase().replace(/[^a-z0-9]/g, '');
const pad = (t) => String(t || '').padStart(5, '0');
const slot = (e) => ({
  title: e.title, day: e.weekday, start: pad(e.startTime), end: pad(e.endTime),
  room: roomKey(e.venue), teachers: teacherNames(meta(e, 'faculty')).map(teacherKey),
});
const overlaps = (a, b) => a.day === b.day && a.start < b.end && b.start < a.end;
const clash = (a, b) => overlaps(a, b) && ((a.room && a.room === b.room) || a.teachers.some((n) => b.teachers.includes(n)));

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

const committedElsewhere = (schedule, date) => committed(schedule.linkedIds, schedule.notShared, date);

// For each coming date on which a linked department changed something: what it has booked that day.
async function busyByDate(schedule, from) {
  if (!schedule.linkedIds?.length) return {};
  const dates = await DayChange.distinct('date', { scheduleId: { $in: schedule.linkedIds }, date: { $gte: from } });
  const list = dates.sort().slice(0, 30);
  return Object.fromEntries(await Promise.all(list.map(async (d) => [d, await committedElsewhere(schedule, d)])));
}

// Teachers and labs already booked in the timetables the person chose to keep clear of.
// Same-numbered classrooms in different blocks are different rooms, so those are ignored.
async function bookedIn(userId, ids) {
  if (!Array.isArray(ids) || !ids.length) return [];
  const allowed = (await manageable(userId)).filter((s) => ids.includes(String(s._id)));
  return (await committed(allowed.map((s) => s._id))).map((b) => (b.lab ? b : { ...b, venue: '' }));
}

// Years present in a timetable, e.g. Set {'2', '3'}; empty for a single-year one.
const yearsIn = async (scheduleId) => new Set(
  (await weekly(scheduleId)).map((e) => yearOf(meta(e, 'section'))).filter(Boolean));

// Sentence describing the first clash between new classes and other departments, or ''.
function clashElsewhere(busy, mine) {
  const taken = busy.map((b) => ({ ...slot({ weekday: b.day, startTime: b.start, endTime: b.end, venue: b.venue, metadata: [`faculty: ${b.faculty}`] }), dept: b.dept }));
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
};
