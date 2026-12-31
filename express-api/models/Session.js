const mongoose = require('mongoose');

// The cookie holds "id.secret"; only a hash of the secret is stored here.
const sessionSchema = new mongoose.Schema({
  _id: String,
  userId: { type: mongoose.Schema.Types.ObjectId, ref: 'User', required: true, index: true },
  secretHash: { type: String, required: true },
  agent: { type: String, default: '' }, // the browser's own description, to list devices
  createdAt: { type: Date, default: Date.now },
  seenAt: { type: Date, default: Date.now },
  expiresAt: { type: Date, required: true, index: { expires: 0 } }, // MongoDB deletes it then
});

module.exports = mongoose.model('Session', sessionSchema);
