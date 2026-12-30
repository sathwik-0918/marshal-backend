const mlFailure = require('../utils/mlFailure');
const ReferenceEntry = require('../models/ReferenceEntry');
const Schedule = require('../models/Schedule');
const AuditLog = require('../models/AuditLog');
const AssistantTurn = require('../models/AssistantTurn');
const DayChange = require('../models/DayChange');
const { notifyPeople } = require('../services/notify');
const readML = require('../utils/readML');
const college = require('../services/college');
const mongoose = require('mongoose');
const { hasTransactions } = require('../utils/transaction');

const STALE = 'The timetable has changed since this preview. Please ask again.';
const mine = (req) => ({ scheduleId: req.schedule._id, userId: req.user._id });
const lastChange = (scheduleId) => AuditLog
  .findOne({ scheduleId, action: { $in: ['timetable_changed', 'timetable_undone'] } })
  .sort({ _id: -1 }).lean();
const notifyMembers = (req, message, items = []) => notifyPeople(req.schedule, req.user._id, message, items.map((i) => i.section));
function summary(items = [], date) {
  const line = (i) => {
    const what = `${i.title}${i.section ? ` (Section ${i.section})` : ''}`;
    if (i.kind === 'moved') return `${what} moved from ${i.from} to ${i.to}`;
    if (i.kind === 'removed') return `${what} on ${i.from} is cancelled`;
    if (i.kind === 'added') return `${what} added on ${i.to}`;
    return `${what} on ${i.to || i.from}: ${[].concat(i.detail || []).join(', ') || 'updated'}`;
  };
  const more = items.length > 3 ? ` (and ${items.length - 3} more)` : '';
  return `${date ? `Only for ${date}: ` : ''}${items.slice(0, 3).map(line).join('; ')}${more}`;
}

async function history(req, res, next) {
  try {
    const turns = await AssistantTurn.find(mine(req)).sort({ _id: -1 }).limit(30).lean();
    const last = await lastChange(req.schedule._id);
    res.json({
      turns: turns.reverse(),
      version: req.schedule.currentVersion,
      canUndo: last?.action === 'timetable_changed' && last.newVersion === req.schedule.currentVersion,
    });
  } catch (err) {
    next(err);
  }
}

const isDate = (v) => /^\d{4}-\d{2}-\d{2}$/.test(v || '');
const WEEKDAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

// The dates of a temporary change: one day, or up to a week, skipping days without classes.
function datesBetween(from, to, weekdays) {
  const out = [];
  const day = new Date(`${from}T00:00:00Z`);
  for (let i = 0; i < 7; i += 1, day.setUTCDate(day.getUTCDate() + 1)) {
    const iso = day.toISOString().slice(0, 10);
    if (i > 0 && !(to && iso <= to)) break;
    if (!to || to === from || weekdays.has(WEEKDAYS[day.getUTCDay()])) out.push(iso);
  }
  return out;
}

async function message(req, res, next) {
  try {
    const { turnId, option } = req.body;
    let text = String(req.body.text || '').trim();
    let ops;
    let previous = '';
    // What the user chose before typing: just ask, a temporary change, or a permanent one.
    let scopeChoice = {
      mode: ['ask', 'day', 'week'].includes(req.body.mode) ? req.body.mode : '',
      date: isDate(req.body.date) ? req.body.date : '',
      until: isDate(req.body.until) ? req.body.until : '',
    };

    if (turnId) {
      const source = await AssistantTurn.findOne({ _id: turnId, ...mine(req) }).lean();
      const picked = source?.reply?.options?.[option];
      if (!picked) return res.status(404).json({ error: 'That choice is no longer available. Please ask again.' });
      text = picked.label;
      ops = picked.ops;
      scopeChoice = source.reply.scope || scopeChoice;
    } else {
      if (!text || text.length > 500) return res.status(400).json({ error: 'Please write up to 500 characters.' });
      const last = await AssistantTurn.findOne(mine(req)).sort({ _id: -1 }).lean();
      if (last?.reply?.status === 'ask') previous = `User: ${last.text}\nAssistant asked: ${last.reply.message}`;
    }

    const readAt = new Date();
    const today = /^\d{4}-\d{2}-\d{2}$/.test(req.body.today) ? req.body.today : new Date().toLocaleDateString('en-CA');
    const saved = await DayChange.find({ scheduleId: req.schedule._id, date: { $gte: today } }).sort({ _id: 1 }).lean();
    const docs = await ReferenceEntry.find({ scheduleId: req.schedule._id, entryType: 'recurring_weekly' }).lean();
    const scope = college.editableYears(req);
    const entries = docs.map((d) => ({
      id: String(d._id), title: d.title, weekday: d.weekday, startTime: d.startTime,
      endTime: d.endTime, venue: d.venue,
      metadata: college.withinScope(scope, [college.meta(d, 'section')]) ? d.metadata : [...(d.metadata || []), 'locked: yes'],
    }));
    const { mode, date, until } = scopeChoice;
    if (mode === 'day' && (!date || date < today || (until && until < date))) {
      return res.status(400).json({ error: 'Pick the date (today or later) for this temporary change.' });
    }
    const dates = mode === 'day' ? datesBetween(date, until, new Set(docs.map((d) => d.weekday))) : [];
    if (mode === 'day' && !dates.length) return res.status(400).json({ error: 'There are no classes on those dates.' });
    const busy = await college.committedElsewhere(req.schedule);
    const busyDates = await college.busyByDate(req.schedule, today);

    let data;
    try {
      const mlRes = await fetch(`${process.env.ML_SERVICE_URL}/timetable/change`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ entries, busy, busy_dates: busyDates, request: text, ops, previous, today, mode, dates, overrides: saved.map(({ date, changes }) => ({ date, changes })) }),
        signal: AbortSignal.timeout(150000),
      });
      data = await readML(mlRes);
    } catch (err) {
      console.error('[assistant] planning service failed:', err.message);
      return res.status(503).json({ error: mlFailure(err) });
    }

    const { success, error, days, ...single } = data;
    // A request covering several dates comes back as one preview per date.
    let turn;
    for (const answer of days || [single]) {
      // A weekly change can still collide on a date that already has a one-day change.
      if (!answer.date) {
        for (const plan of answer.plans || []) {
          plan.warnings = await college.dateWarnings(req.schedule, docs, plan.changes || [], today);
        }
      }
      turn = await AssistantTurn.create({
        ...mine(req), text, version: req.schedule.currentVersion, readAt,
        reply: success ? { ...answer, scope: answer.date ? { mode: 'day', date: answer.date, until: '' } : scopeChoice } : { status: 'error', message: error || 'I could not work that out.' },
      });
    }
    res.json({ turn });
  } catch (err) {
    next(err);
  }
}

const restoreWrites = (before, addedIds) => [
  ...addedIds.map((_id) => ({ deleteOne: { filter: { _id } } })),
  ...before.map((doc) => ({ replaceOne: { filter: { _id: doc._id }, replacement: doc, upsert: true, timestamps: false } })),
];

// Version, entries and history are saved together, or not at all.
async function commit({ scheduleId, from, writes, rollback, log }) {
  const run = async (session) => {
    const opts = session ? { session } : {};
    const schedule = await Schedule.findOneAndUpdate(
      { _id: scheduleId, currentVersion: from }, { $inc: { currentVersion: 1 } }, { returnDocument: 'after', ...opts });
    if (!schedule) throw Object.assign(new Error(STALE), { stale: true });
    try {
      await ReferenceEntry.bulkWrite(writes, opts);
      await AuditLog.create([{ ...log, scheduleId, oldVersion: from, newVersion: schedule.currentVersion }], opts);
    } catch (err) {
      if (!session) {
        if (rollback.length) await ReferenceEntry.bulkWrite(rollback);
        await Schedule.updateOne({ _id: scheduleId, currentVersion: schedule.currentVersion }, { currentVersion: from });
      }
      throw err;
    }
    return schedule.currentVersion;
  };
  if (!(await hasTransactions())) return run(null);
  const session = await mongoose.startSession();
  try {
    let version;
    await session.withTransaction(async () => { version = await run(session); });
    return version;
  } finally {
    await session.endSession();
  }
}

async function apply(req, res, next) {
  try {
    const { turnId, plan } = req.body;
    const scheduleId = req.schedule._id;
    const turn = await AssistantTurn.findOne({ _id: turnId, ...mine(req) });
    const changes = turn?.reply?.plans?.[plan]?.changes;
    if (!changes?.length) return res.status(404).json({ error: 'That preview is no longer available.' });
    if (turn.appliedVersion) return res.status(409).json({ error: 'This change was already applied.' });
    if (turn.version !== req.schedule.currentVersion) return res.status(409).json({ error: STALE });
    const { date } = turn.reply;
    if (!college.withinScope(college.editableYears(req), changes.map((c) => c.section))) {
      return res.status(403).json({ error: 'This change touches a year you are not allowed to edit.' });
    }
    // Another department may have booked the same teacher or room since the preview.
    const moved = changes.filter((c) => c.to && (!c.from || ['day', 'start', 'venue', 'faculty'].some((f) => c.to[f] !== c.from[f])));
    const problem = college.clashElsewhere(await college.committedElsewhere(req.schedule, date), moved.map((c) => college.slot({
      title: c.to.title, weekday: c.to.day, startTime: c.to.start, endTime: c.to.end, venue: c.to.venue, metadata: [`faculty: ${c.to.faculty}`],
    })));
    if (problem) return res.status(409).json({ error: `${problem} Please ask again.` });
    if (date) {
      if (await DayChange.exists({ scheduleId, date, createdAt: { $gt: turn.readAt } })) {
        return res.status(409).json({ error: STALE });
      }
      await DayChange.create({ scheduleId, date, changes, items: turn.reply.plans[plan].items, createdBy: req.user._id });
      turn.appliedVersion = -1; // saved for one day, so weekly Undo must not touch it
      await turn.save().catch(console.error);
      await notifyMembers(req, summary(turn.reply.plans[plan].items, date), turn.reply.plans[plan].items);
      return res.json({ version: req.schedule.currentVersion });
    }

    const before = await ReferenceEntry.find({ _id: { $in: changes.filter((c) => c.id).map((c) => c.id) }, scheduleId }).lean();
    const byId = new Map(before.map((d) => [String(d._id), d]));
    if (changes.some((c) => c.id && !(byId.get(c.id)?.updatedAt <= turn.readAt))) {
      return res.status(409).json({ error: STALE });
    }

    const addedIds = [];
    const writes = [];
    const appliedChanges = [];
    for (const c of changes) {
      let { id } = c;
      const to = c.to && { title: c.to.title, weekday: c.to.day, startTime: c.to.start, endTime: c.to.end };
      if (!id) {
        const _id = new mongoose.Types.ObjectId();
        addedIds.push(_id);
        id = String(_id);
        writes.push({ insertOne: { document: {
          _id, scheduleId, ...to, entryType: 'recurring_weekly', venue: c.to.venue || '',
          metadata: [c.section && `section: ${c.section}`, c.to.faculty && `faculty: ${c.to.faculty}`].filter(Boolean),
        } } });
      } else if (!to) {
        writes.push({ deleteOne: { filter: { _id: id, scheduleId } } });
      } else {
        if (c.to.venue !== c.from.venue) to.venue = c.to.venue;
        if (c.to.faculty !== c.from.faculty) {
          const others = (byId.get(id).metadata || []).filter((m) => !/^\s*faculty\s*:/i.test(m));
          to.metadata = [...others, `faculty: ${c.to.faculty}`];
        }
        writes.push({ updateOne: { filter: { _id: id, scheduleId }, update: { $set: to }, runValidators: true } });
      }
      appliedChanges.push({ activityId: id, targetModel: 'ReferenceEntry', from: c.from, to: c.to });
    }

    turn.appliedVersion = await commit({
      scheduleId, from: turn.version, writes, rollback: restoreWrites(before, addedIds),
      log: { action: 'timetable_changed', performedBy: req.user._id, before: { entries: before, addedIds }, after: { appliedChanges }, reason: turn.text },
    });
    await turn.save().catch(console.error);
    await notifyMembers(req, summary(turn.reply.plans[plan].items), turn.reply.plans[plan].items);
    res.json({ version: turn.appliedVersion });
  } catch (err) {
    if (err.stale) return res.status(409).json({ error: STALE });
    next(err);
  }
}

async function undo(req, res, next) {
  try {
    const scheduleId = req.schedule._id;
    const last = await lastChange(scheduleId);
    if (last?.action !== 'timetable_changed' || last.newVersion !== req.schedule.currentVersion) {
      return res.status(409).json({ error: 'There is nothing to undo, or the timetable was edited after your last change.' });
    }
    if (college.editableYears(req) && String(last.performedBy) !== String(req.user._id)) {
      return res.status(403).json({ error: 'You can only undo a change that you made yourself.' });
    }
    const { entries: before, addedIds } = last.before;
    const current = await ReferenceEntry.find({ scheduleId, _id: { $in: [...before.map((d) => d._id), ...addedIds] } }).lean();
    const present = new Set(current.map((d) => String(d._id)));
    const missing = before.map((d) => d._id).filter((id) => !present.has(String(id)));
    const version = await commit({
      scheduleId, from: last.newVersion, writes: restoreWrites(before, addedIds),
      rollback: restoreWrites(current, missing),
      log: { action: 'timetable_undone', performedBy: req.user._id },
    });
    await AssistantTurn.updateMany({ scheduleId, appliedVersion: last.newVersion }, { undone: true }).catch(console.error);
    await notifyMembers(req, 'The last timetable change was undone.');
    res.json({ version });
  } catch (err) {
    if (err.stale) return res.status(409).json({ error: STALE });
    next(err);
  }
}

async function dayChanges(req, res, next) {
  try {
    const scheduleId = req.schedule._id;
    const from = new Date(Date.now() - 864e5).toISOString().slice(0, 10);
    const list = await DayChange.find({ scheduleId, date: { $gte: from } }).sort({ date: 1, _id: 1 }).lean();
    const entries = await ReferenceEntry.find({ scheduleId }).select('updatedAt').lean();
    const editedAt = new Map(entries.map((e) => [String(e._id), e.updatedAt]));
    res.json(list.map(({ _id, date, items, changes, createdAt }) => ({
      _id, date, items, changes,
      outdated: changes.some((c) => c.id && !c.id.startsWith('extra-') && !(editedAt.get(c.id) <= createdAt)),
    })));
  } catch (err) {
    next(err);
  }
}

async function removeDayChange(req, res, next) {
  try {
    const scheduleId = req.schedule._id;
    const found = await DayChange.findOne({ _id: req.params.changeId, scheduleId });
    // Later changes on that date were built on this one, so they go too.
    if (found) {
      const scope = college.editableYears(req);
      const affected = scope && await DayChange.find({ scheduleId, date: found.date, _id: { $gte: found._id } }).lean();
      if (affected && !college.withinScope(scope, affected.flatMap((d) => d.changes.map((c) => c.section)))) {
        return res.status(403).json({ error: 'That day also has changes for a year you are not allowed to edit.' });
      }
      await DayChange.deleteMany({ scheduleId, date: found.date, _id: { $gte: found._id } });
      await notifyMembers(req, 'A one-day change for ' + found.date + ' was removed.');
    }
    res.json({ removed: Boolean(found) });
  } catch (err) {
    next(err);
  }
}

async function clear(req, res, next) {
  try {
    await AssistantTurn.deleteMany(mine(req));
    res.status(204).send();
  } catch (err) {
    next(err);
  }
}

module.exports = { history, message, apply, undo, clear, dayChanges, removeDayChange };
