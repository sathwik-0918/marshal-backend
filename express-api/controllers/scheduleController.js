const mongoose = require('mongoose');
const Schedule = require('../models/Schedule');
const Activity = require('../models/Activity');
const AssistantTurn = require('../models/AssistantTurn');
const AuditLog = require('../models/AuditLog');
const DayChange = require('../models/DayChange');
const Notification = require('../models/Notification');
const PendingInvite = require('../models/PendingInvite');
const Person = require('../models/Person');
const Proposal = require('../models/Proposal');
const ReferenceEntry = require('../models/ReferenceEntry');
const { serializeSchedule } = require('../utils/serialize');
const { generateAccessCode } = require('../services/accessCode');
const { getMembership } = require('../middleware/scheduleAccess');

async function createSchedule(req, res, next) {
  try {
    const { name, description, category, visibility, startDate, endDate, location } = req.body;
    if (!name) return res.status(400).json({ error: 'name is required' });

    const schedule = await Schedule.create({
      name, description, category,
      visibility: visibility || 'private',
      startDate, endDate, location,
      ownerId: req.user._id,
      members: [{ userId: req.user._id, role: 'owner' }],
      accessCode: visibility !== 'public' ? generateAccessCode() : undefined,
    });

    res.status(201).json(schedule); // full shape is correct — the creator is always the owner
  } catch (err) {
    next(err);
  }
}

async function listMySchedules(req, res, next) {
  try {
    const schedules = await Schedule.find({ 'members.userId': req.user._id }).sort({ updatedAt: -1 });
    res.json(schedules.map((s) => serializeSchedule(s, getMembership(s, req.user._id), req.user._id)));
  } catch (err) {
    next(err);
  }
}

async function discoverPublicSchedules(req, res, next) {
  try {
    const search = String(req.query.search || '').trim().slice(0, 80);
    const filter = { visibility: 'public', status: { $ne: 'archived' } };
    // Typed text is matched as it is, never run as a pattern.
    if (search) filter.name = { $regex: search.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), $options: 'i' };
    const schedules = await Schedule.find(filter).sort({ createdAt: -1 }).limit(100);
    res.json(schedules.map((s) => serializeSchedule(s, null))); // no auth on this route at all — always public shape
  } catch (err) {
    next(err);
  }
}

async function getSchedule(req, res) {
  res.json({
    schedule: serializeSchedule(req.schedule, req.scheduleRole, req.user?._id),
    viewerRole: req.scheduleRole,
    viewerId: req.user?._id ?? null, // the frontend's "My Schedule" filter needs this to match against stakeholders
  });
}

async function updateSchedule(req, res, next) {
  try {
    const allowedFields = ['name', 'description', 'category', 'visibility', 'startDate', 'endDate', 'location', 'status'];
    const before = req.schedule.toObject();
    const { visibility } = req.body;
    if (visibility !== undefined && visibility !== req.schedule.visibility && req.scheduleRole !== 'owner') {
      return res.status(403).json({ error: 'Only the owner can choose who sees this timetable.' });
    }

    const { status } = req.body;
    // Archiving hides a timetable from everyone, so it is the owner's decision, both ways.
    if (status !== undefined && status !== req.schedule.status && [status, req.schedule.status].includes('archived')
      && req.scheduleRole !== 'owner') {
      return res.status(403).json({ error: 'Only the owner can archive or restore this timetable.' });
    }

    allowedFields.forEach((field) => {
      if (req.body[field] !== undefined) req.schedule[field] = req.body[field];
    });
    // A timetable made public has no access code; it needs one once it is private again.
    if (req.schedule.visibility !== 'public' && !req.schedule.accessCode) req.schedule.accessCode = generateAccessCode();
    req.schedule.currentVersion += 1;
    await req.schedule.save();

    await AuditLog.create({
      scheduleId: req.schedule._id, action: 'schedule_updated', performedBy: req.user._id,
      oldVersion: before.currentVersion, newVersion: req.schedule.currentVersion, before, after: req.schedule.toObject(),
    });

    res.json(req.schedule);
  } catch (err) {
    next(err);
  }
}

// Everything stored for a timetable, by the schedule's id.
const BELONGINGS = [Activity, AssistantTurn, DayChange, Notification, PendingInvite, Person, Proposal, ReferenceEntry, AuditLog];

// Delete means delete. The timetable itself goes last, so if anything fails part way
// it is still listed and deleting it again finishes the job.
async function deleteSchedule(req, res, next) {
  try {
    const id = req.schedule._id;
    for (const Model of BELONGINGS) await Model.deleteMany({ scheduleId: id });
    await Schedule.updateMany({ linkedIds: id }, { $pull: { linkedIds: id } });
    await removeNotes(String(id)).catch((err) => console.error(`[delete] notes of ${id} stayed: ${err.message}`));
    await AuditLog.create({ scheduleId: id, action: 'schedule_deleted', performedBy: req.user._id, before: { name: req.schedule.name } });
    await Schedule.deleteOne({ _id: id });
    res.json({ deleted: true });
  } catch (err) {
    next(err);
  }
}

// Text the assistant learned from an upload. The ML service keeps it in the same cluster,
// in the database named in MONGO_URI, or "marshal" when the address names none.
async function removeNotes(scheduleId) {
  const client = mongoose.connection.getClient();
  for (const db of [mongoose.connection.db, client.db('marshal')]) {
    await db.collection('knowledge_chunks').deleteMany({ schedule_id: scheduleId });
  }
}

module.exports = { createSchedule, listMySchedules, discoverPublicSchedules, getSchedule, updateSchedule, deleteSchedule };