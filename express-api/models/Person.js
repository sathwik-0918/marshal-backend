const mongoose = require('mongoose');

const personSchema = new mongoose.Schema({
  scheduleId: { type: mongoose.Schema.Types.ObjectId, ref: 'Schedule', required: true },
  name: { type: String, required: true },
  email: { type: String, required: true, lowercase: true, trim: true },
  type: { type: String, enum: ['Student', 'Lecturer', 'HOD', 'Principal', 'Chairman', 'Staff'], default: 'Student' },
  section: { type: String, default: '' },
}, { timestamps: true });
personSchema.index({ scheduleId: 1, email: 1 }, { unique: true });

module.exports = mongoose.model('Person', personSchema);