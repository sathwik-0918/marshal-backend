const mongoose = require('mongoose');

let available;
async function hasTransactions() {
  if (available === undefined) {
    const info = await mongoose.connection.db.admin().command({ hello: 1 });
    available = Boolean(info.setName || info.msg === 'isdbgrid');
  }
  return available;
}

// Saves several writes together where the database can (every Atlas cluster), otherwise in order.
async function together(work) {
  if (!(await hasTransactions())) return work(undefined);
  return mongoose.connection.transaction(work);
}

module.exports = { hasTransactions, together };
