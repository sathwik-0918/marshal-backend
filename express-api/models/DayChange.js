const mongoose = require('mongoose');

const dayChangeSchema = new mongoose.Schema(
  {
    scheduleId: { type: mongoose.Schema.Types.ObjectId, ref: 'Schedule', required: true },
    date: { type: String, required: true }, // YYYY-MM-DD
    changes: mongoose.Schema.Types.Mixed,
    items: mongoose.Schema.Types.Mixed,
    createdBy: { type: mongoose.Schema.Types.ObjectId, ref: 'User' },
  },
  { timestamps: true, minimize: false }
);
dayChangeSchema.index({ scheduleId: 1, date: 1 });

module.exports = mongoose.model('DayChange', dayChangeSchema);
