// For the site owner, on their own computer (needs MONGO_URI in .env). Gives an email a temporary
// password, for when neither Google nor emailed codes are available:
//   node scripts/account.js teacher@college.edu "Teacher Name"
require('dotenv').config();
const { randomBytes } = require('crypto');
const mongoose = require('mongoose');
const passwords = require('../services/password');
const { proveEmail } = require('../services/accounts');
const session = require('../services/session');

(async () => {
  const [email, name] = process.argv.slice(2);
  if (!email?.includes('@')) throw new Error('Usage: node scripts/account.js email@example.com "Full Name"');
  await mongoose.connect(process.env.MONGO_URI);
  const temporary = randomBytes(12).toString('base64url');
  const user = await proveEmail(email.trim().toLowerCase(), { name, passwordHash: await passwords.hash(temporary) });
  await session.endAll(user._id);
  console.log(`\nAccount: ${user.email}\nTemporary password: ${temporary}\nSign in, then change it under Account.\n`);
  await mongoose.disconnect();
})().catch((err) => { console.error(err.message); process.exit(1); });
