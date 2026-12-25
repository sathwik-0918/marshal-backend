const readML = require('../utils/readML');

const toEngine = (list) => list.map((e, i) => ({
  id: String(i), title: e.title, weekday: e.weekday, startTime: e.start_time,
  endTime: e.end_time, venue: e.venue, metadata: e.metadata,
}));
const usable = (list) => Array.isArray(list) && list.length > 0 && list.length <= 1000;

async function forward(res, path, body) {
  try {
    const mlRes = await fetch(`${process.env.ML_SERVICE_URL}${path}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body), signal: AbortSignal.timeout(90000),
    });
    const data = await readML(mlRes);
    if (!data.success) return res.status(400).json({ error: data.error || 'That did not work. Please try again.' });
    res.json(data);
  } catch (err) {
    console.error('[preview] planning service failed:', err.message);
    res.status(503).json({ error: 'The assistant is not responding right now. Please try again in a minute.' });
  }
}

function assist(req, res) {
  const { entries, text, ops, previous } = req.body;
  if (!usable(entries) || (!ops && (!text?.trim() || text.length > 500))) {
    return res.status(400).json({ error: 'Please write up to 500 characters.' });
  }
  return forward(res, '/timetable/change', { entries: toEngine(entries), request: text, ops, previous });
}

function why(req, res) {
  const { entries, id } = req.body;
  if (!usable(entries)) return res.status(400).json({ error: 'There is no timetable to look at.' });
  return forward(res, '/timetable/why', { entries: toEngine(entries), id });
}

module.exports = { assist, why };
