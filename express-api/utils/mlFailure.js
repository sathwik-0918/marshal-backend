// What to tell the person when the scheduling engine could not answer.
function mlFailure(err) {
  if (err.name === 'TimeoutError') {
    return 'This change took too long to work out on the free server. Try changing one class or one teacher at a time.';
  }
  if (/still starting/.test(err.message)) return err.message;
  return 'The assistant is not responding right now. Please try again in a minute.';
}

module.exports = mlFailure;
