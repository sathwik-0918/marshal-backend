require('dotenv').config(); // must stay first: everything below reads the environment
const express = require('express');
const mongoose = require('mongoose');
const connectDB = require('./config/db');
const csrf = require('./middleware/csrf');
const User = require('./models/User');
const errorHandler = require('./middleware/errorHandler');
const routes = require('./routes');

const ml = require('./utils/mlClient')();
const jobs = require('./utils/jobs');
const { requireAuthentication } = require('./middleware/auth');

const app = express();
app.set('trust proxy', 1); // hosted behind a proxy, so req.ip is the visitor
// Replaces the old "one Clerk id per user" rule, which would block accounts made here.
connectDB().then(() => User.syncIndexes()).catch((err) => console.error('[users] index update failed:', err.message));

app.disable('x-powered-by');
app.use((req, res, next) => {
  res.set({
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'strict-origin-when-cross-origin',
    'Strict-Transport-Security': 'max-age=31536000',
    // This server only sends data and files, so nothing it returns may run or be framed.
    'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'",
    // Answers can hold private details, and college computers are often shared.
    'Cache-Control': 'no-store',
  });
  next();
});
// The website never compresses what it sends, so compressed bodies are refused unread.
app.use(express.json({ limit: '2mb', inflate: false }));
app.use(csrf);
app.use(jobs.track);

// The website calls this to wake the server. It also starts waking the ML
// service and touches the database, which keeps a free Atlas cluster from pausing.
app.get('/api/health', async (req, res) => {
  ml.wake().catch(() => {});
  let mongoConnected = mongoose.connection.readyState === 1;
  if (mongoConnected) {
    await mongoose.connection.db.admin().ping().catch(() => { mongoConnected = false; });
  }
  res.json({ status: 'ok', mongoConnected });
});

// Is the assistant awake? The website shows this; the browser does the waking.
app.get('/api/status', async (req, res) => {
  const ready = await ml.check();
  res.set('Cache-Control', 'no-store').json({ engine: ready ? 'ready' : 'starting', wakeUrl: ml.wakeUrl });
});

app.get('/api/progress/:id', async (req, res) => {
  const info = jobs.valid(req.params.id) ? await ml.progress(req.params.id).catch(() => ({})) : {};
  res.set('Cache-Control', 'no-store').json({ ...info, finished: jobs.finished(req.params.id) });
});

app.get('/api/jobs/:id', requireAuthentication, (req, res) => {
  res.set('Cache-Control', 'no-store').json(jobs.lookup(req.params.id, req.user._id));
});

app.use('/api', routes);

app.use(errorHandler); // must stay LAST — only routes registered before this reach it

const PORT = process.env.PORT || 5000;
app.listen(PORT, () => {
  console.log(`MARSHAL express-api running on port ${PORT}`);
});
