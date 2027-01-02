const ExcelJS = require('exceljs');
const { parse } = require('csv-parse/sync');
const Person = require('../models/Person');
const PendingInvite = require('../models/PendingInvite');
const User = require('../models/User');
const { emailNotices, ANY_CASE } = require('../services/notify');
const college = require('../services/college');

const TYPES = Person.schema.path('type').enumValues;
const clean = (p) => ({
  name: String(p.name || '').trim().slice(0, 100),
  email: String(p.email || '').trim().toLowerCase(),
  type: TYPES.includes(p.type) ? p.type : 'Student',
  section: String(p.section || '').replace(/^\s*section\s*/i, '').trim().toUpperCase()
    .replace(/^([1-4])\s*-?\s*([A-H])$/, '$1-$2').slice(0, 10), // "2a" and "2 A" mean 2-A
});
const problem = (p) => {
  if (!p.name) return 'Name is missing';
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(p.email) ? '' : 'Email is missing or not valid';
};
// With several years, "Section A" alone does not say who should be told.
const needsYear = (p, years) => (years.size && p.type === 'Student' && p.section && !college.yearOf(p.section)
  ? `Write the section with its year, for example ${[...years].sort()[0]}-${p.section}` : '');
// A year coordinator looks after the students of their own years only.
const outsideScope = (scope, list) => scope
  && list.some((p) => p.type !== 'Student' || !college.withinScope(scope, [p.section]));
const notYours = (scope) => `You can add, change or remove only students of Year ${scope.join(' and ')}.`;
const isOwner = (req) => req.schedule.members.some((m) => String(m.userId) === String(req.user._id) && m.role === 'owner');

async function list(req, res, next) {
  try {
    const scheduleId = req.schedule._id;
    const [people, invited] = await Promise.all([
      Person.find({ scheduleId }).sort({ type: 1, section: 1, name: 1 }).lean(),
      PendingInvite.find({ scheduleId }).select('email').lean(),
    ]);
    const waiting = new Set(invited.map((i) => i.email));
    res.json({ people: people.map((p) => ({ ...p, joined: !waiting.has(p.email) })), emailOn: emailNotices() });
  } catch (err) {
    next(err);
  }
}

async function save(req, res, next) {
  try {
    const { people, canManage } = req.body;
    if (!Array.isArray(people) || !people.length || people.length > 2000) return res.status(400).json({ error: 'Add between 1 and 2000 people.' });
    if (canManage && !isOwner(req)) return res.status(403).json({ error: 'Only the owner can let someone manage this timetable.' });
    const scheduleId = req.schedule._id;
    const years = await college.yearsIn(scheduleId);
    const checked = people.map(clean);
    const issue = (p) => problem(p) || needsYear(p, years);
    const good = [...new Map(checked.filter((p) => !issue(p)).map((p) => [p.email, p])).values()];
    if (!good.length) return res.status(400).json({ error: checked.map(issue).find(Boolean) });

    const scope = college.editableYears(req);
    if (scope) {
      const existing = await Person.find({ scheduleId, email: { $in: good.map((p) => p.email) } }).lean();
      if (outsideScope(scope, [...good, ...existing])) return res.status(403).json({ error: notYours(scope) });
    }
    const emails = good.map((p) => p.email);
    const users = await User.find({ email: { $in: emails } }).collation(ANY_CASE).select('email').lean();
    const userId = new Map(users.map((u) => [u.email.toLowerCase(), u._id]));
    // A year coordinator cannot list a teacher as a student, which would change what that teacher is told.
    if (scope) {
      const staff = new Set(req.schedule.members.filter((m) => m.role === 'owner' || m.role === 'manager').map((m) => String(m.userId)));
      const invited = await PendingInvite.findOne({ scheduleId, email: { $in: emails }, role: { $in: ['owner', 'manager'] } }).select('email').lean();
      const taken = emails.find((e) => staff.has(String(userId.get(e)))) || invited?.email;
      if (taken) return res.status(403).json({ error: `${taken} helps run this timetable, so only the owner or a full manager can add them here.` });
    }
    await Person.bulkWrite(good.map((p) => ({ updateOne: { filter: { scheduleId, email: p.email }, update: { $set: p }, upsert: true } })));

    // Existing accounts get access now. Others get it when they first sign in.
    const role = canManage ? 'manager' : 'stakeholder';
    const invites = [];
    for (const { email } of good) {
      const id = userId.get(email);
      if (!id) {
        invites.push({ updateOne: { filter: { scheduleId, email }, update: { $setOnInsert: { role, invitedBy: req.user._id } }, upsert: true } });
        continue;
      }
      const member = req.schedule.members.find((m) => String(m.userId) === String(id));
      if (!member) req.schedule.members.push({ userId: id, role });
      else if (canManage && member.role !== 'owner') member.role = 'manager';
    }
    if (invites.length) await PendingInvite.bulkWrite(invites);
    // Someone already invited who is now allowed to manage gets that too.
    if (canManage) await PendingInvite.updateMany({ scheduleId, email: { $in: emails }, role: { $in: ['stakeholder', 'viewer'] } }, { $set: { role: 'manager' } });
    await req.schedule.save();
    res.status(201).json({ saved: good.length, skipped: people.length - good.length });
  } catch (err) {
    next(err);
  }
}

const cellText = (cell) => {
  const t = cell.text;
  return String(t?.richText ? t.richText.map((p) => p.text).join('') : t ?? '').trim();
};

async function tableFrom(file) {
  if (/\.csv$/i.test(file.originalname)) {
    return parse(file.buffer, { bom: true, relax_column_count: true, skip_empty_lines: true, trim: true })
      .map((cells, i) => ({ n: i + 1, cells }));
  }
  const book = new ExcelJS.Workbook();
  await book.xlsx.load(file.buffer);
  const sheet = book.worksheets[0];
  const table = [];
  sheet?.eachRow((row) => table.push({ n: row.number, cells: Array.from({ length: sheet.columnCount }, (_, i) => cellText(row.getCell(i + 1))) }));
  return table;
}

async function readFile(req, res, next) {
  try {
    if (!req.file || !/\.(xlsx|csv)$/i.test(req.file.originalname)) return res.status(400).json({ error: 'Please choose an Excel (.xlsx) or CSV file.' });
    let table;
    try {
      table = await tableFrom(req.file);
    } catch {
      return res.status(400).json({ error: 'That file could not be opened. Save it again as .xlsx or .csv.' });
    }
    const head = (table[0]?.cells || []).map((c) => String(c).toLowerCase());
    const [name, email, section] = ['name', 'mail', 'section'].map((word) => head.findIndex((h) => h.includes(word)));
    if (name < 0 || email < 0) return res.status(400).json({ error: 'The first row must have the headings Name, Email and Section.' });
    if (table.length > 2001) return res.status(400).json({ error: 'Please upload at most 2000 people at a time.' });
    const years = await college.yearsIn(req.schedule._id);
    const rows = table.slice(1).map(({ n, cells }) => {
      const p = clean({ name: cells[name], email: cells[email], section: cells[section] });
      return { ...p, row: n, error: problem(p) || needsYear(p, years) };
    });
    res.json({ rows });
  } catch (err) {
    next(err);
  }
}

async function remove(req, res, next) {
  try {
    const scheduleId = req.schedule._id;
    const scope = college.editableYears(req);
    const found = scope && await Person.findOne({ _id: req.params.personId, scheduleId }).lean();
    if (found && outsideScope(scope, [found])) return res.status(403).json({ error: notYours(scope) });
    const person = await Person.findOneAndDelete({ _id: req.params.personId, scheduleId });
    if (person) {
      await PendingInvite.deleteOne({ scheduleId, email: person.email, activityIds: { $size: 0 } });
      const user = await User.findOne({ email: person.email }).collation(ANY_CASE);
      if (user) {
        const keep = (m) => String(m.userId) !== String(user._id) || m.role === 'owner' || (m.role === 'manager' && !isOwner(req));
        req.schedule.members = req.schedule.members.filter(keep);
        await req.schedule.save();
      }
    }
    res.json({ removed: Boolean(person) });
  } catch (err) {
    next(err);
  }
}

module.exports = { list, save, readFile, remove };
