async function previewExam(req, res, next) {
  try {
    const { requirementText, minGapDays, objective } = req.body;
    if (!requirementText?.trim()) {
      return res.status(400).json({ error: 'requirementText is required' });
    }
    const mlRes = await fetch(`${process.env.ML_SERVICE_URL}/generate/exam`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        requirement_text: requirementText,
        min_gap_days: minGapDays ?? null,
        objective: objective || 'compact',
      }),
    });
    const data = await mlRes.json();
    if (!mlRes.ok || !data.success) {
      return res.status(400).json({ error: data.error || 'Could not generate an exam timetable' });
    }
    if (!data.feasible) {
      return res.json({
        feasible: false,
        message: data.message,
        diagnostics: data.diagnostics || [],
        notes: data.notes || [],
      });
    }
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
      feasible: true,
      message: data.message,
      rows,
      referenceEntries: [],
      detectedScheduleType: 'Exam Timetable',
      orgContext: {
        orgName: data.spec?.org_name || '',
        academicTerm: data.spec?.academic_term || '',
      },
      additionalNotes: '',
      stats: data.stats,
      notes: data.notes || [],
      diagnostics: data.diagnostics || [],
      verified: data.verified,
      gap_requested: data.gap_requested,
      gap_achieved: data.gap_achieved,
    });
  } catch (err) {
    next(err);
  }
}

module.exports = { previewExam };
