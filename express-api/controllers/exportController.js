const ExcelJS = require('exceljs');
const college = require('../services/college');
const DayChange = require('../models/DayChange');

const WEEK = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
const escape = (v) => String(v).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const pad = (t) => String(t || '').padStart(5, '0');

// One week as a table: days down, periods across, with a long lab spanning its periods.
function grid(entries, label) {
  const items = entries.map((e) => ({ day: e.weekday, start: pad(e.startTime), end: pad(e.endTime), text: label(e) }));
  const edges = [...new Set(items.flatMap((i) => [i.start, i.end]))].sort();
  const slots = edges.slice(0, -1).map((start, n) => ({ start, end: edges[n + 1] }))
    .filter((s) => items.some((i) => i.start <= s.start && i.end >= s.end));
  const rows = WEEK.filter((d) => items.some((i) => i.day === d)).map((day) => {
    const cells = [];
    for (const s of slots) {
      const text = [...new Set(items.filter((i) => i.day === day && i.start <= s.start && i.end >= s.end).map((i) => i.text))].join(' / ');
      const last = cells[cells.length - 1];
      if (text && last?.text === text && last.end === s.start) { // never merge across a break
        last.span += 1;
        last.end = s.end;
      } else cells.push({ text, span: 1, end: s.end });
    }
    return { day, cells };
  });
  return { head: slots.map((s) => `${s.start}-${s.end}`), rows };
}

// "DBMS Assignment/Tut" belongs to DBMS in the subject list.
const baseTitle = (title) => String(title).replace(/(?:[\s/&+-]*\(?\b(?:assignment|assgn|tutorial|tut)s?\b\)?)+$/i, '').trim() || title;

// One row per subject: [subject, faculty, periods a week].
function subjectRows(entries, head) {
  const slots = head.map((h) => h.split('-'));
  const subjects = new Map();
  for (const e of entries) {
    const name = baseTitle(e.title);
    const subject = subjects.get(name.toLowerCase()) || { name, teachers: [], periods: 0 };
    for (const t of college.meta(e, 'faculty').split(/\s*[,;/&+]\s*|\s+and\s+/i).filter(Boolean)) {
      if (!subject.teachers.some((known) => college.samePerson(known, t))) subject.teachers.push(t);
    }
    subject.periods += slots.filter(([start, end]) => start >= pad(e.startTime) && end <= pad(e.endTime)).length;
    subjects.set(name.toLowerCase(), subject);
  }
  const rows = [...subjects.values()].sort((a, b) => a.name.localeCompare(b.name));
  return rows.some((r) => r.teachers.length) ? rows.map((r) => [r.name, r.teachers.join(' / '), r.periods]) : [];
}

function views(entries, title) {
  const sections = [...new Set(entries.map((e) => college.meta(e, 'section')))].sort();
  const classes = sections.map((s) => {
    const own = entries.filter((e) => college.meta(e, 'section') === s);
    const week = grid(own, (e) => [e.title, college.meta(e, 'faculty'), e.venue].filter(Boolean).join('\n'));
    return { name: s ? `Section ${s}` : title, ...week, subjects: subjectRows(own, week.head) };
  });
  const people = [];
  for (const e of entries) {
    for (const name of college.teacherNames(college.meta(e, 'faculty'))) {
      let person = people.find((p) => college.samePerson(p.name, name));
      if (!person) people.push(person = { name, list: [] });
      else if (name.length > person.name.length) person.name = name; // keep the fullest spelling
      person.list.push(e);
    }
  }
  const teachers = people.sort((a, b) => a.name.localeCompare(b.name)).map((p) => ({
    name: p.name,
    ...grid(p.list, (e) => [e.title, college.meta(e, 'section'), e.venue].filter(Boolean).join('\n')),
  }));
  return { classes, teachers };
}

const sentence = (i) => {
  const what = i.kind === 'removed' ? `${i.title} on ${i.from} is cancelled`
    : i.kind === 'added' ? `${i.title} added on ${i.to}`
      : i.kind === 'moved' ? `${i.title} moved from ${i.from} to ${i.to}`
        : `${i.title} on ${i.to || i.from}`;
  return [what, ...[].concat(i.detail || [])].join(' \u00b7 ');
};

// The weekly grid stays as it is; changes for particular dates are listed after it, oldest first.
async function comingChanges(scheduleId, from) {
  const saved = await DayChange.find({ scheduleId, date: { $gte: from } }).sort({ date: 1, _id: 1 }).lean();
  return saved.flatMap((d) => d.items.map((i) => [d.date, i.section || '', sentence(i)]));
}

function addTable(sheet, view) {
  sheet.addRow([view.name]).font = { bold: true, size: 14 };
  const header = sheet.addRow(['Day', ...view.head]);
  header.eachCell((c) => { c.font = { bold: true }; c.fill = { type: 'pattern', pattern: 'solid', fgColor: { argb: 'FFFCE8B2' } }; });
  const rows = [header];
  for (const { day, cells } of view.rows) {
    const row = sheet.addRow([day, ...cells.flatMap((c) => Array(c.span).fill(c.text))]);
    let column = 2;
    for (const c of cells) {
      if (c.span > 1) sheet.mergeCells(row.number, column, row.number, column + c.span - 1);
      column += c.span;
    }
    row.height = 48;
    rows.push(row);
  }
  for (const row of rows) {
    for (let n = 1; n <= view.head.length + 1; n += 1) {
      const cell = row.getCell(n);
      cell.alignment = { wrapText: true, vertical: 'middle', horizontal: 'center' };
      cell.border = { top: { style: 'thin' }, left: { style: 'thin' }, bottom: { style: 'thin' }, right: { style: 'thin' } };
    }
  }
  if (view.subjects?.length) addSubjects(sheet, view);
  sheet.addRow([]);
}

// Subject and faculty take merged columns so long names fit under the week.
function addSubjects(sheet, view) {
  const width = Math.max(3, view.head.length + 1);
  const split = Math.max(1, Math.floor((width - 1) / 2));
  sheet.addRow([]);
  [['Subject', 'Faculty', 'Periods'], ...view.subjects].forEach(([name, faculty, periods], n) => {
    const row = sheet.addRow([]);
    row.getCell(1).value = name;
    row.getCell(split + 1).value = faculty;
    row.getCell(width).value = periods;
    if (split > 1) sheet.mergeCells(row.number, 1, row.number, split);
    if (width - 1 > split + 1) sheet.mergeCells(row.number, split + 1, row.number, width - 1);
    row.height = 30;
    for (let column = 1; column <= width; column += 1) {
      const cell = row.getCell(column);
      cell.alignment = { wrapText: true, vertical: 'middle', horizontal: column === width ? 'center' : 'left' };
      cell.border = { top: { style: 'thin' }, left: { style: 'thin' }, bottom: { style: 'thin' }, right: { style: 'thin' } };
      if (!n) cell.font = { bold: true };
    }
  });
}

function html(title, list, changes) {
  const tables = list.map((v) => `<section><h2>${escape(title)} · ${escape(v.name)}</h2><table><tr><th>Day</th>${v.head.map((h) => `<th>${escape(h)}</th>`).join('')}</tr>${
    v.rows.map((r) => `<tr><th>${r.day}</th>${r.cells.map((c) => `<td colspan="${c.span}">${escape(c.text).replace(/\n/g, '<br>')}</td>`).join('')}</tr>`).join('')
  }</table>${v.subjects?.length ? `<table class="notes"><tr><th>Subject</th><th>Faculty</th><th>Periods a week</th></tr>${
    v.subjects.map((row) => `<tr>${row.map((cell) => `<td>${escape(cell)}</td>`).join('')}</tr>`).join('')}</table>` : ''}</section>`).join('');
  const later = changes.length ? `<section><h2>${escape(title)} · Changes for particular dates</h2><table class="notes"><tr><th>Date</th><th>Section</th><th>Change</th></tr>${
    changes.map((row) => `<tr>${row.map((v) => `<td>${escape(v)}</td>`).join('')}</tr>`).join('')}</table></section>` : '';
  return `<!doctype html><meta charset="utf-8"><title>${escape(title)}</title><style>
@page{size:A4 landscape;margin:10mm}body{font:11px system-ui,sans-serif;margin:0;color:#111}
section{break-after:page}section:last-child{break-after:auto}h2{font-size:15px;margin:0 0 8px}
table{width:100%;border-collapse:collapse;table-layout:fixed}th,td{border:1px solid #444;padding:4px;text-align:center;overflow-wrap:anywhere}
th{background:#fce8b2;-webkit-print-color-adjust:exact;print-color-adjust:exact}
.notes{table-layout:auto;margin-top:8px}.notes td{text-align:left;padding:2px 6px}</style>${tables}${later}`;
}

async function download(req, res, next) {
  try {
    const entries = await college.weekly(req.schedule._id);
    if (!entries.length) return res.status(404).json({ error: 'There are no classes to download yet.' });
    const title = req.schedule.name;
    const { classes, teachers } = views(entries, title);
    const today = /^\d{4}-\d{2}-\d{2}$/.test(req.query.today) ? req.query.today : new Date().toISOString().slice(0, 10);
    const changes = await comingChanges(req.schedule._id, today);

    if (req.query.format === 'print') {
      return res.type('html').send(html(title, req.query.who === 'teachers' ? teachers : classes, changes));
    }
    const book = new ExcelJS.Workbook();
    const used = new Set();
    const sheetFor = (name, columns) => {
      const base = name.replace(/[[\]:*?/\\']/g, ' ').slice(0, 27).trim() || 'Sheet';
      let unique = base;
      for (let n = 2; used.has(unique.toLowerCase()); n += 1) unique = `${base} ${n}`;
      used.add(unique.toLowerCase());
      const sheet = book.addWorksheet(unique, { pageSetup: { orientation: 'landscape', fitToPage: true, fitToWidth: 1, fitToHeight: 0 } });
      sheet.columns = Array.from({ length: columns }, (_, n) => ({ width: n ? 18 : 12 }));
      return sheet;
    };
    classes.forEach((v) => addTable(sheetFor(v.name, v.head.length + 1), v));
    if (teachers.length) {
      const sheet = sheetFor('Teachers', Math.max(...teachers.map((t) => t.head.length)) + 1);
      teachers.forEach((v) => addTable(sheet, v));
    }
    if (changes.length) {
      const sheet = sheetFor('One-day changes', 3);
      sheet.addRows([['Date', 'Section', 'Change'], ...changes]);
      sheet.getRow(1).font = { bold: true };
      sheet.getColumn(1).width = 14;
      sheet.getColumn(3).width = 90;
    }
    res.type('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
    res.attachment(`${title.replace(/[^A-Za-z0-9 _.-]/g, '').trim() || 'timetable'}.xlsx`);
    res.send(Buffer.from(await book.xlsx.writeBuffer()));
  } catch (err) {
    next(err);
  }
}

module.exports = { download };
