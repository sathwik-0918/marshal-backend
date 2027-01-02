const Proposal = require('../models/Proposal');
const Activity = require('../models/Activity');
const ReferenceEntry = require('../models/ReferenceEntry');
const AuditLog = require('../models/AuditLog');
const Notification = require('../models/Notification');

// Fields that are Dates under the hood even though the wire format carries
// them as ISO strings - compared and coerced differently from every other
// (plain string) field. scheduledStart is Activity-only; startDate/endDate
// are ReferenceEntry-only (date_range entries) - never both on one doc.
const DATE_FIELDS = new Set(['scheduledStart', 'startDate', 'endDate']);
const ALLOWED_FIELDS = {
  Activity: new Set(['scheduledStart', 'venue', 'status']),
  ReferenceEntry: new Set(['weekday', 'startTime', 'endTime']),
};

function targetTypeOf(change) {
  return change.targetModel === 'ReferenceEntry' ? 'ReferenceEntry' : 'Activity';
}

function currentValue(doc, field) {
  return DATE_FIELDS.has(field) ? doc[field]?.getTime() : String(doc[field]);
}
function expectedValue(change) {
  return DATE_FIELDS.has(change.field) ? new Date(change.oldValue).getTime() : String(change.oldValue);
}
function coercedValue(change) {
  return DATE_FIELDS.has(change.field) ? new Date(change.newValue) : change.newValue;
}

async function listProposals(req, res, next) {
  try {
    const status = req.query.status || 'pending';
    const proposals = await Proposal.find({ scheduleId: req.schedule._id, status }).sort({ createdAt: -1 });
    res.json(proposals);
  } catch (err) {
    next(err);
  }
}

async function decideProposal(req, res, next) {
  try {
    const { decision, optionId } = req.body;
    if (!['approve', 'reject'].includes(decision)) {
      return res.status(400).json({ error: "decision must be 'approve' or 'reject'" });
    }

    const proposal = await Proposal.findOne({ _id: req.params.proposalId, scheduleId: req.schedule._id });
    if (!proposal) return res.status(404).json({ error: 'Proposal not found' });
    if (proposal.status !== 'pending') {
      return res.status(409).json({ error: `Proposal already ${proposal.status}` });
    }

    if (decision === 'reject') {
      proposal.status = 'rejected';
      proposal.decidedBy = req.user._id;
      await proposal.save();
      await AuditLog.create({ scheduleId: req.schedule._id, action: 'proposal_rejected', performedBy: req.user._id, after: proposal.toObject() });
      if (proposal.requestedBy) {
        await Notification.create({
          userId: proposal.requestedBy,
          scheduleId: req.schedule._id,
          message: `Your reported issue wasn't applied: "${proposal.requestText}"`,
          type: 'schedule_change',
        });
      }
      return res.json(proposal);
    }

    const chosenOption = proposal.options.id(optionId);
    if (!chosenOption) return res.status(400).json({ error: 'optionId does not match any option on this proposal' });

    const badField = chosenOption.changes.find((c) => !ALLOWED_FIELDS[targetTypeOf(c)].has(c.field));
    if (badField) {
      return res.status(400).json({ error: `Proposal contains a field that can't be changed through approval: ${badField.field}` });
    }

    // A proposal option's changes can target Activity documents (the normal
    // chat-driven path) or ReferenceEntry documents (the generated-timetable
    // adapt path) - sometimes both in the same option. ObjectIds are unique
    // across collections, so one map by id serves both kinds of document.
    const isRef = (c) => c.targetModel === 'ReferenceEntry';
    const activityIds = [...new Set(chosenOption.changes.filter((c) => !isRef(c)).map((c) => c.activityId.toString()))];
    const refIds = [...new Set(chosenOption.changes.filter(isRef).map((c) => c.activityId.toString()))];
    const [activities, refEntries] = await Promise.all([
      activityIds.length ? Activity.find({ _id: { $in: activityIds }, scheduleId: req.schedule._id }) : [],
      refIds.length ? ReferenceEntry.find({ _id: { $in: refIds }, scheduleId: req.schedule._id }) : [],
    ]);
    const byId = new Map([...activities, ...refEntries].map((d) => [d._id.toString(), d]));

    const stale = chosenOption.changes.some((c) => {
      const doc = byId.get(c.activityId.toString());
      if (!doc) return true;
      return currentValue(doc, c.field) !== expectedValue(c);
    });
    if (stale) {
      proposal.status = 'expired';
      await proposal.save();
      return res.status(409).json({
        error: 'This proposal is out of date - the schedule changed after it was created. Ask MARSHAL again for a fresh one.',
      });
    }

    // Apply every change to the in-memory documents first, capturing
    // each field's true original value (only on its FIRST touch, so
    // a document with two changed fields doesn't lose one on rollback),
    // then validate every touched document before writing anything at all.
    const originalValues = new Map();
    for (const change of chosenOption.changes) {
      const doc = byId.get(change.activityId.toString());
      if (!originalValues.has(doc._id.toString())) originalValues.set(doc._id.toString(), {});
      const orig = originalValues.get(doc._id.toString());
      if (!(change.field in orig)) orig[change.field] = doc[change.field];
      doc[change.field] = coercedValue(change);
    }

    for (const doc of byId.values()) {
      try {
        await doc.validate();
      } catch (validationErr) {
        console.error('[proposal]', validationErr.message);
        return res.status(400).json({ error: `This change isn't valid for ${doc.title}, so nothing was changed.` });
      }
    }

    // Not a database transaction - see note above on why. This is a
    // manual compensating rollback: if any save fails partway through,
    // everything already written gets put back, best-effort.
    const saved = [];
    try {
      for (const doc of byId.values()) {
        await doc.save();
        saved.push(doc._id.toString());
      }
    } catch (saveErr) {
      for (const id of saved) {
        const doc = byId.get(id);
        const orig = originalValues.get(id) || {};
        Object.entries(orig).forEach(([field, value]) => { doc[field] = value; });
        await doc.save().catch(() => {});
      }
      return res.status(500).json({ error: 'Could not apply this change completely - nothing was modified. Try again.' });
    }

    // Only Activity documents carry stakeholders - ReferenceEntry
    // (generated-timetable) targets have none, so this guards rather
    // than assumes the field exists. This is the crash the old code had.
    const notifyIds = new Set(proposal.requestedBy ? [proposal.requestedBy.toString()] : []);
    for (const doc of byId.values()) {
      (doc.stakeholders || []).forEach((s) => notifyIds.add(s.userId.toString()));
    }

    const before = req.schedule.toObject();
    req.schedule.currentVersion += 1;
    // Carries forward the accumulated standing constraints from this
    // revision so the NEXT timetable-adapt request starts from them,
    // instead of silently forgetting a rule you already approved.
    if (proposal.timetableConstraints !== undefined) {
      req.schedule.generationConstraints = proposal.timetableConstraints;
    }
    await req.schedule.save();
    proposal.status = 'approved';
    proposal.decidedBy = req.user._id;
    proposal.decidedOptionId = chosenOption._id;
    await proposal.save();

    await AuditLog.create({
      scheduleId: req.schedule._id,
      action: 'proposal_approved',
      performedBy: req.user._id,
      oldVersion: before.currentVersion,
      newVersion: req.schedule.currentVersion,
      after: { proposalId: proposal._id, appliedChanges: chosenOption.changes },
    });

    if (notifyIds.size > 0) {
      const firstChange = chosenOption.changes[0];
      await Notification.insertMany(
        [...notifyIds].map((userId) => ({
          userId,
          scheduleId: req.schedule._id,
          // Only set when the first change is an Activity - Notification's
          // activityId is ref:'Activity', so pointing it at a ReferenceEntry
          // id would silently populate against the wrong collection later.
          activityId: firstChange && !isRef(firstChange) ? firstChange.activityId : undefined,
          message: `An update was approved: "${proposal.requestText}"`,
          type: 'schedule_change',
        }))
      );
    }

    res.json(proposal);
  } catch (err) {
    next(err);
  }
}

module.exports = { listProposals, decideProposal };