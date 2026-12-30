const mongoose = require('mongoose');

// One row per limit and time window; MongoDB removes it when the window ends.
const rateCountSchema = new mongoose.Schema({
  _id: String,
  n: Number,
  expiresAt: { type: Date, expires: 0 },
});

module.exports = mongoose.model('RateCount', rateCountSchema);
