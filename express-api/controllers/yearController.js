const mongoose = require('mongoose');
const Schedule = require('../models/Schedule');
const ReferenceEntry = require('../models/ReferenceEntry');
const AuditLog = require('../models/AuditLog');
const Person = require('../models/Person');
const DayChange = require('../models/DayChange');
const { notifyPeople } = require('../services/notify');
const readML = require('../utils/readML');

const TITLES = new Set(['mr', 'mrs', 'ms', 'dr', 'prof', 'sir', 'madam', 'miss', 'smt']);
const meta = (e, name) => (e.metadata || []).map((m) => new RegExp(`^\\s*${name}\\s*:\\s*(.*)`, 'i').exec(m)?.[1]).find(Boolean)?.trim() || '';
const yearOf = (section) => /^([1-4])-/.exec(section)?.[1] || '';
const labelled = (section, year) => (yearOf(section) ? section : `${year}-${section || 'A'}`);
const withSection = (metadata, section) => [...(metadata || []).filter((m) => !/^\s*section\s*:/i.test(m)), `section: ${section}`];
const teacherKey = (name) => name.toLowerCase().split(/[\s.]+/).filter((w) => w.length > 1 && !TITLES.has(w)).join(' ') || name.trim().toLowerCase();
const slot = (e) => ({
  title: e.title, day: e.weekday, start: String(e.startTime).padStart(5, '0'), end: String(e.endTime).padStart(5, '0'),
  room: String(e.venue || '').toLowerCase().replace(/\s+/g, ''),
  teachers: meta(e, 'faculty').split(/[,/&]/).map((n) => n.trim()).filter(Boolean).map(teacherKey),
});
const weekly = (scheduleId) => ReferenceEntry.find({ scheduleId, entryType: 'recurring_weekly', startTime: { $ne: null } }).lean();
const bump = (scheduleId) => Schedule.updateOne({ _id: scheduleId }, { $inc: { currentVersion: 1 } });

async function check(req) {
  const entries = await weekly(req.schedule._id);
  const used = new Set(entries.map((e) => yearOf(meta(e, 'section'))).filter(Boolean));
  const year = String(req.body.year || '');
  const current = used.size ? '' : String(req.body.currentYear || '');
  const bad = !entries.length || !/^[1-4]$/.test(year) || used.has(year)
    || (!used.size && (!/^[1-4]$/.test(current) || current === year));
  return { entries, year, current, error: bad ? 'Choose a year that is not in this timetable yet.' : '' };
}

async function preview(req, res, next) {
  try {
    const { entries, year, current, error } = await check(req);
    if (error) return res.status(400).json({ error });
    if (!req.body.requirementText?.trim()) return res.status(400).json({ error: 'Describe the new year first.' });
    const busy = entries.map((e) => ({ day: e.weekday, start: e.startTime, end: e.endTime, venue: e.venue, faculty: meta(e, 'faculty') }));
    const mlRes = await fetch(`${process.env.ML_SERVICE_URL}/generate/timetable`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ requirement_text: req.body.requirementText, year, busy }),
    });
    const data = await readML(mlRes);
    if (!mlRes.ok || !data.success) return res.status(400).json({ error: data.error || 'Could not generate a timetable' });
    const context = entries.map((e) => ({
      title: e.title, entry_type: 'recurring_weekly', weekday: e.weekday, start_time: e.startTime, end_time: e.endTime, venue: e.venue,
      metadata: [...(current ? withSection(e.metadata, labelled(meta(e, 'section'), current)) : e.metadata || []), 'locked: yes'],
    }));
    res.json({ ...data, context });
  } catch (err) {
    next(err);
  }
}

async function tagYear(scheduleId, entries, year) {
  await ReferenceEntry.bulkWrite(entries.map((e) => ({ updateOne: {
    filter: { _id: e._id }, update: { $set: { metadata: withSection(e.metadata, labelled(meta(e, 'section'), year)) } }, timestamps: false,
  } })));
  const people = await Person.find({ scheduleId, section: { $ne: '' } });
  await Promise.all(people.filter((p) => !yearOf(p.section)).map((p) => { p.section = `${year}-${p.section}`; return p.save(); }));
  for (const day of await DayChange.find({ scheduleId })) {
    [...(day.changes || []), ...(day.items || [])].forEach((x) => {
      if (x.section) x.section = x.section.split(', ').map((s) => labelled(s, year)).join(', ');
    });
    day.markModified('changes');
    day.markModified('items');
    await day.save();
  }
}

async function confirm(req, res, next) {
  try {
    const scheduleId = req.schedule._id;
    const { entries, year, current, error } = await check(req);
    if (error) return res.status(400).json({ error });
    const docs = (req.body.referenceEntries || [])
      .filter((e) => e.title && e.weekday && e.start_time && e.end_time && yearOf(meta(e, 'section')) === year)
      .map((e) => ({ _id: new mongoose.Types.ObjectId(), scheduleId, title: e.title, entryType: 'recurring_weekly',
        weekday: e.weekday, startTime: e.start_time, endTime: e.end_time, venue: e.venue || '', metadata: e.metadata }));
    if (!docs.length) return res.status(400).json({ error: 'There are no classes to add.' });

    // Checked again here, because the timetable may have changed since the preview.
    const taken = entries.map(slot);
    for (const mine of docs.map(slot)) {
      const other = taken.find((t) => t.day === mine.day && t.start < mine.end && mine.start < t.end
        && ((mine.room && t.room === mine.room) || mine.teachers.some((n) => t.teachers.includes(n))));
      if (other) return res.status(409).json({ error: `${mine.title} on ${mine.day} at ${mine.start} needs the same teacher or room as ${other.title} in another year. Please generate again.` });
    }

    try {
      await ReferenceEntry.insertMany(docs);
    } catch (err) {
      await ReferenceEntry.deleteMany({ _id: { $in: docs.map((d) => d._id) } });
      throw err;
    }
    if (current) await tagYear(scheduleId, entries, current);
    await bump(scheduleId);
    await AuditLog.create({ scheduleId, action: 'year_added', performedBy: req.user._id, after: { year, count: docs.length } });
    await notifyPeople(req.schedule, req.user._id, `Year ${year} was added to the timetable.`);
    res.status(201).json({ schedule: { _id: scheduleId } });
  } catch (err) {
    next(err);
  }
}

async function remove(req, res, next) {
  try {
    const scheduleId = req.schedule._id;
    const owner = req.schedule.members.some((m) => String(m.userId) === String(req.user._id) && m.role === 'owner');
    if (!owner) return res.status(403).json({ error: 'Only the owner can remove a year.' });
    const entries = await weekly(scheduleId);
    const gone = entries.filter((e) => yearOf(meta(e, 'section')) === req.params.year);
    if (!gone.length || gone.length === entries.length) return res.status(400).json({ error: 'That year cannot be removed.' });
    await ReferenceEntry.deleteMany({ _id: { $in: gone.map((e) => e._id) } });
    await bump(scheduleId);
    await AuditLog.create({ scheduleId, action: 'year_removed', performedBy: req.user._id, before: { entries: gone } });
    await notifyPeople(req.schedule, req.user._id, `Year ${req.params.year} was removed from the timetable.`);
    res.json({ removed: gone.length });
  } catch (err) {
    next(err);
  }
}

module.exports = { preview, confirm, remove };