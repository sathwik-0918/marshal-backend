const readML = require('../utils/readML');

async function previewExam(req, res, next) {
  try {
    const { requirementText, minGapDays, objective, spec, notes, changes } = req.body;
    if (!spec && !requirementText?.trim()) {
      return res.status(400).json({ error: 'requirementText is required' });
    }
    const body = spec
      ? { spec, notes, changes }
      : { requirement_text: requirementText, min_gap_days: minGapDays ?? null, objective: objective || 'compact' };
    const mlRes = await fetch(`${process.env.ML_SERVICE_URL}/generate/exam`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await readML(mlRes);
    if (!mlRes.ok || !data.success) {
      return res.status(400).json({ error: data.error || 'Could not generate an exam timetable' });
    }
    const common = {
      feasible: data.feasible,
      message: data.message,
      diagnostics: data.diagnostics || [],
      suggestions: data.suggestions || [],
      notes: data.notes || [],
      understood: data.understood,
      spec: data.spec,
      specNotes: data.spec_notes || [],
    };
    if (!data.feasible) return res.json(common);

    const rows = (data.activities || []).map((a, i) => ({
      rowIndex: i,
      title: a.title,
      activityType: 'exam',
      scheduledStart: `${a.date}T${a.time}:00`,
      durationMinutes: String(a.duration_minutes),
      venue: '',
      description: '',
      participantEmails: '',
      requiredResources: '',
      valid: true,
      errors: [],
      warnings: [],
    }));
    res.json({
      ...common,
      rows,
      referenceEntries: [],
      detectedScheduleType: 'Exam Timetable',
      orgContext: { orgName: data.spec?.org_name || '', academicTerm: data.spec?.academic_term || '' },
      additionalNotes: '',
      stats: data.stats,
      verified: data.verified,
      gap_requested: data.gap_requested,
      gap_achieved: data.gap_achieved,
    });
  } catch (err) {
    next(err);
  }
}

module.exports = { previewExam };
