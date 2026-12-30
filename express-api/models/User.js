const mongoose = require('mongoose');

// Every account's email is proven (Google, or a code sent to it), so it is safe
// to match invitations and older accounts by email.
const userSchema = new mongoose.Schema(
  {
    clerkId: String, // accounts made before MARSHAL had its own sign-in
    name: { type: String, required: true },
    email: { type: String, required: true },
    avatarUrl: String,
    passwordHash: { type: String, select: false },
    googleId: String,
  },
  { timestamps: true }
);

userSchema.index({ email: 1 }, { collation: { locale: 'en', strength: 2 } });
userSchema.index({ googleId: 1 }, { unique: true, sparse: true });

module.exports = mongoose.model('User', userSchema);
