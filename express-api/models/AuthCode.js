const mongoose = require('mongoose');

// A short code emailed to prove an address, for signing up or setting a new password.
const authCodeSchema = new mongoose.Schema({
  email: { type: String, required: true },
  purpose: { type: String, enum: ['signup', 'reset'], required: true },
  codeHash: { type: String, required: true },
  name: String,
  passwordHash: String,
  attempts: { type: Number, default: 0 },
  expiresAt: { type: Date, required: true, index: { expires: 0 } },
});

authCodeSchema.index({ email: 1, purpose: 1 }, { unique: true });

module.exports = mongoose.model('AuthCode', authCodeSchema);
