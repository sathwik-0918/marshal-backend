// Cleans an imported class timetable: a class running over several periods becomes one
// entry, and lunch or break cells are dropped (the grid shows that gap by itself).
const BREAK = /^\s*(lunch|short|tea|interval|recess|break)(\s*(break|time|hour))?\s*$/i;

const tag = (e, name) => (e.metadata || []).map((m) => new RegExp(`^\\s*${name}\\s*:\\s*(.*)`, 'i').exec(m)?.[1]).find(Boolean)?.trim() || '';
// Keeps + and #, so "C" and "C++" stay different subjects.
const plain = (text) => String(text || '').toLowerCase().replace(/[^a-z0-9+#]/g, '');
const TITLES = /^\s*(?:(?:mr|mrs|ms|miss|dr|prof|smt)\b\.?\s*)+/i;
// "Mr. R.Kiran, Mrs. Aparna" and "Aparna; R.Kiran" are the same two teachers.
const people = (text) => String(text || '').split(/[,;&/+|]|\band\b/i).map((n) => plain(n.replace(TITLES, ''))).filter(Boolean).sort().join('+');
const minutes = (time) => {
  const [h, m] = String(time || '').split(':').map(Number);
  return Number.isFinite(h) && Number.isFinite(m) ? h * 60 + m : null;
};

function tidyTimetable(entries) {
  const weekly = (e) => e.entry_type === 'recurring_weekly' && e.weekday && minutes(e.start_time) !== null;
  // Only class timetables: they name teachers. A mess menu or hostel routine keeps its "Lunch".
  if (!entries.some((e) => weekly(e) && tag(e, 'faculty'))) return entries;

  const same = (e) => [e.weekday, plain(e.title), plain(tag(e, 'section')), people(tag(e, 'faculty')), plain(e.venue)].join('|');
  const open = new Map();
  const out = [];
  const sorted = [...entries].sort((a, b) => (minutes(a.start_time) ?? 0) - (minutes(b.start_time) ?? 0));
  for (const entry of sorted) {
    if (!weekly(entry)) { out.push(entry); continue; }
    if (BREAK.test(entry.title) && !tag(entry, 'faculty')) continue;
    const before = open.get(same(entry));
    if (before && minutes(before.end_time) !== null && minutes(entry.end_time) !== null) {
      const start = minutes(entry.start_time);
      // The same cell listed twice.
      if (start === minutes(before.start_time) && minutes(entry.end_time) === minutes(before.end_time)) continue;
      // Exactly back to back (so never across lunch). Overlaps stay visible, to be checked.
      if (start === minutes(before.end_time)) {
        before.end_time = entry.end_time;
        continue;
      }
    }
    const copy = { ...entry };
    open.set(same(entry), copy);
    out.push(copy);
  }
  return out;
}

module.exports = { tidyTimetable };
