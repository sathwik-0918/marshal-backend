const AuditLog = require('../models/AuditLog');

const DEFAULT_DAYS = 14;
const MAX_DAYS = 60;
const ACTIVITY_FIELDS = ['title', 'scheduledStart', 'durationMinutes', 'venue', 'status'];
const DATE_FIELDS = new Set(['scheduledStart', 'startDate', 'endDate']);

function plain(field, value) {
  if (value === undefined || value === null) return null;
  if (value instanceof Date) return value.toISOString();
  if (DATE_FIELDS.has(field)) {
    const t = new Date(value).getTime();
    return Number.isNaN(t) ? String(value) : new Date(t).toISOString();
  }
  return value;
}

function same(field, a, b) {
  return JSON.stringify(plain(field, a)) === JSON.stringify(plain(field, b));
}

async function listRecentChanges(req, res, next) {
  try {
    const days = Math.min(Math.max(parseInt(req.query.days, 10) || DEFAULT_DAYS, 1), MAX_DAYS);
    const since = new Date(Date.now() - days * 24 * 60 * 60 * 1000);
    const logs = (
      await AuditLog.find({
        scheduleId: req.schedule._id,
        createdAt: { $gte: since },
        action: { $in: ['activity_updated', 'activity_deleted', 'proposal_approved'] },
      })
        .sort({ createdAt: -1 })
        .limit(1000)
        .lean()
    ).reverse(); // oldest first, so later changes overwrite earlier ones

    const byEntity = new Map();
    const removed = [];

    // Keep the ORIGINAL "from" and the LATEST "to" per field, so A->B->C reads "A -> C".
    const record = (entityId, model, field, from, to, at) => {
      if (!entityId || !field) return;
      const key = String(entityId);
      let entry = byEntity.get(key);
      if (!entry) {
        entry = { model, at, fields: new Map() };
        byEntity.set(key, entry);
      }
      entry.at = at;
      const seen = entry.fields.get(field);
      if (seen) seen.to = to;
      else entry.fields.set(field, { from, to });
    };

    for (const log of logs) {
      if (log.action === 'activity_updated') {
        if (!log.before || !log.after) continue;
        const id = log.after._id || log.before._id;
        for (const field of ACTIVITY_FIELDS) {
          if (!same(field, log.before[field], log.after[field])) {
            record(id, 'Activity', field, log.before[field], log.after[field], log.createdAt);
          }
        }
      } else if (log.action === 'proposal_approved') {
        for (const c of log.after?.appliedChanges || []) {
          record(
            c.activityId || c.activity_id,
            c.targetModel === 'ReferenceEntry' ? 'ReferenceEntry' : 'Activity',
            c.field, c.oldValue, c.newValue, log.createdAt
          );
        }
      } else if (log.action === 'activity_deleted' && log.before?._id) {
        const id = String(log.before._id);
        byEntity.delete(id);
        removed.push({
          id,
          title: log.before.title,
          venue: log.before.venue || '',
          scheduledStart: plain('scheduledStart', log.before.scheduledStart),
          at: log.createdAt,
        });
      }
    }

    const changes = {};
    for (const [id, entry] of byEntity) {
      const items = [];
      for (const [field, v] of entry.fields) {
        if (!same(field, v.from, v.to)) {
          items.push({ field, from: plain(field, v.from), to: plain(field, v.to) });
        }
      }
      if (items.length) changes[id] = { model: entry.model, at: entry.at, items };
    }

    res.json({ since, days, changes, removed: removed.reverse() });
  } catch (err) {
    next(err);
  }
}

module.exports = { listRecentChanges };
