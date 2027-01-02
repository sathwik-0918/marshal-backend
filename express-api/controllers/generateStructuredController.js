const KINDS = ['sports', 'mess', 'academic_calendar', 'project', 'crt', 'cultural', 'custom'];

async function previewStructured(req, res, next) {
  try {
    const { kind } = req.params;
    if (!KINDS.includes(kind)) return res.status(404).json({ error: 'Unknown schedule type' });
    const { requirementText, spec, notes, changes } = req.body;
    if (!spec && !requirementText?.trim()) return res.status(400).json({ error: 'requirementText is required' });
    const mlRes = await fetch(`${process.env.ML_SERVICE_URL}/generate/structured/${kind}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(spec ? { spec, notes, changes } : { requirement_text: requirementText }),
    });
    const raw = await mlRes.text();
    let data;
    try {
      data = JSON.parse(raw);
    } catch {
      console.error(`[generate/${kind}] ML service ${mlRes.status}: ${raw.slice(0, 300)}`);
      return res.status(502).json({ error: 'The planner could not finish this. Please try again in a minute.' });
    }
    if (!mlRes.ok || !data.success) return res.status(400).json({ error: data.error || 'Could not generate' });
    res.json(data);
  } catch (err) {
    next(err);
  }
}

module.exports = { previewStructured };
