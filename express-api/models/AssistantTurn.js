const mongoose = require('mongoose');

// One message from a user and the assistant's answer. Private to that user.
const assistantTurnSchema = new mongoose.Schema(
  {
    scheduleId: { type: mongoose.Schema.Types.ObjectId, ref: 'Schedule', required: true },
    userId: { type: mongoose.Schema.Types.ObjectId, ref: 'User', required: true },
    text: { type: String, required: true },
    reply: mongoose.Schema.Types.Mixed,
    version: Number,         // schedule version the preview was made from
    readAt: Date,
    appliedVersion: Number,  // set once the change is saved
    undone: Boolean,
  },
  { timestamps: true, minimize: false }
);

assistantTurnSchema.index({ scheduleId: 1, userId: 1, _id: -1 });

module.exports = mongoose.model('AssistantTurn', assistantTurnSchema);
