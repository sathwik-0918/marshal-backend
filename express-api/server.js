require('dotenv').config(); // MUST stay the very first line — clerkAuth below reads
                             // process.env.CLERK_SECRET_KEY when it's constructed,
                             // so dotenv has to run before that require() resolves.
const express = require('express');
const cors = require('cors');
const mongoose = require('mongoose');
const connectDB = require('./config/db');
const { clerkAuth } = require('./middleware/auth');
const errorHandler = require('./middleware/errorHandler');
const routes = require('./routes');

// The ML service accepts calls only with this key, when one is set.
if (process.env.ML_SHARED_KEY) {
  const send = global.fetch;
  global.fetch = (url, options = {}) => {
    if (!String(url).startsWith(process.env.ML_SERVICE_URL)) return send(url, options);
    const headers = new Headers(options.headers);
    headers.set('x-ml-key', process.env.ML_SHARED_KEY);
    return send(url, { ...options, headers });
  };
}

const app = express();
app.set('trust proxy', 1); // hosted behind a proxy, so req.ip is the visitor
connectDB();

app.use(cors({ origin: process.env.CLIENT_ORIGIN, credentials: true }));
app.use(express.json({ limit: '2mb' }));
app.use(clerkAuth); // attaches req.auth if a session exists; never blocks by itself

app.get('/api/health', (req, res) => {
  res.json({ status: 'ok', mongoConnected: mongoose.connection.readyState === 1 });
});

app.use('/api', routes);

app.use(errorHandler); // must stay LAST — only routes registered before this reach it

const PORT = process.env.PORT || 5000;
app.listen(PORT, () => {
  console.log(`MARSHAL express-api running on port ${PORT}`);
});
