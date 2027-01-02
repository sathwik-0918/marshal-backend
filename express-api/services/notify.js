const nodemailer = require('nodemailer');
const Notification = require('../models/Notification');
const Person = require('../models/Person');
const User = require('../models/User');

const ANY_CASE = { locale: 'en', strength: 2 };
// Many free hosts block Gmail's mail ports, so an HTTPS mail service (Brevo) is used when its key is set.
const emailReady = () => Boolean(process.env.BREVO_API_KEY
  ? process.env.EMAIL_FROM : process.env.SMTP_USER && process.env.SMTP_PASS);
let mailer;
// Email is for sign-in codes only. Set EMAIL_NOTICES=on to email timetable changes as well.
const emailNotices = () => process.env.EMAIL_NOTICES === 'on' && emailReady();

async function sendByWeb(bcc, subject, text) {
  const from = { name: 'MARSHAL', email: process.env.EMAIL_FROM };
  const res = await fetch('https://api.brevo.com/v3/smtp/email', {
    method: 'POST',
    headers: { 'api-key': process.env.BREVO_API_KEY, 'Content-Type': 'application/json' },
    body: JSON.stringify({ sender: from, to: [from], bcc: bcc.map((email) => ({ email })), subject, textContent: text }),
  });
  if (!res.ok) throw new Error(`mail service said ${res.status}: ${(await res.text()).slice(0, 200)}`);
}

async function sendEmails(to, subject, text) {
  if (process.env.BREVO_API_KEY) {
    for (let i = 0; i < to.length; i += 90) await sendByWeb(to.slice(i, i + 90), subject, text);
    return;
  }
  mailer ||= nodemailer.createTransport({ service: 'gmail', auth: { user: process.env.SMTP_USER, pass: process.env.SMTP_PASS } });
  for (let i = 0; i < to.length; i += 90) {
    await mailer.sendMail({ from: `MARSHAL <${process.env.SMTP_USER}>`, to: process.env.SMTP_USER, bcc: to.slice(i, i + 90), subject, text });
  }
}

// A message to one person, such as a sign-in code.
async function sendOne(to, subject, text) {
  if (!process.env.BREVO_API_KEY) {
    mailer ||= nodemailer.createTransport({ service: 'gmail', auth: { user: process.env.SMTP_USER, pass: process.env.SMTP_PASS } });
    await mailer.sendMail({ from: `MARSHAL <${process.env.SMTP_USER}>`, to, subject, text });
    return;
  }
  const res = await fetch('https://api.brevo.com/v3/smtp/email', {
    method: 'POST',
    headers: { 'api-key': process.env.BREVO_API_KEY, 'Content-Type': 'application/json' },
    body: JSON.stringify({ sender: { name: 'MARSHAL', email: process.env.EMAIL_FROM }, to: [{ email: to }], subject, textContent: text }),
    signal: AbortSignal.timeout(10000),
  });
  if (!res.ok) throw new Error(`mail service said ${res.status}: ${(await res.text()).slice(0, 200)}`);
}

async function notifyPeople(schedule, actorId, message, sections = []) {
  try {
    const wanted = new Set(sections.flatMap((s) => String(s || '').split(',')).map((s) => s.trim().toUpperCase()).filter(Boolean));
    const people = await Person.find({ scheduleId: schedule._id }).lean();
    // A student hears only about their own section. Everyone else hears everything.
    const unaffected = (p) => p.type === 'Student' && p.section && wanted.size && !wanted.has(p.section);
    const quietEmails = people.filter(unaffected).map((p) => p.email);
    const quietUsers = quietEmails.length ? await User.find({ email: { $in: quietEmails } }).collation(ANY_CASE).select('_id').lean() : [];
    const quiet = new Set([String(actorId), ...quietUsers.map((u) => String(u._id))]);
    const userIds = schedule.members.map((m) => m.userId).filter((id) => id && !quiet.has(String(id)));
    if (userIds.length) {
      await Notification.insertMany(userIds.map((userId) => ({ userId, scheduleId: schedule._id, type: 'schedule_change', message: `${schedule.name}: ${message}` })));
    }
    const to = people.filter((p) => !unaffected(p)).map((p) => p.email);
    if (emailNotices() && to.length) sendEmails(to, `${schedule.name}: timetable update`, message).catch((err) => console.error('[email]', err.message));
  } catch (err) {
    console.error('[notify]', err.message);
  }
}

module.exports = { notifyPeople, emailReady, emailNotices, sendOne, ANY_CASE };