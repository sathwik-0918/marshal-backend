// The one place unexpected errors end up. The full error goes to the server log; the
// person gets a plain sentence, never database, library or service details.
// Must be registered LAST in server.js: Express knows it by its four arguments.
const BUSY = 'The assistant is not responding right now. Please try again in a minute.';

function explain(err) {
  if (err.name === 'ValidationError') return [400, 'Some details are not in the expected form. Check them and try again.'];
  if (err.name === 'CastError') return [400, 'That link or item is not valid. Refresh the page and try again.'];
  if (err.code === 11000) return [409, 'That already exists.'];
  if (err.name === 'MulterError') {
    return [400, err.code === 'LIMIT_FILE_SIZE' ? 'That file is larger than 10 MB. Please choose a smaller one.'
      : 'That upload could not be read. Please try again.'];
  }
  const status = err.status || err.statusCode;
  if (status === 413) return [413, 'That is too much to send at once.'];
  if (status >= 400 && status < 500) return [status, 'That request could not be read. Refresh the page and try again.'];
  if (/still starting/.test(err.message)) return [503, err.message];
  if (err.name === 'TimeoutError' || /service error|fetch failed/i.test(err.message)) return [503, BUSY];
  return [500, 'Something went wrong on our side. Please try again in a moment.'];
}

function errorHandler(err, req, res, next) {
  console.error(err);
  if (res.headersSent) return next(err);
  const [status, error] = explain(err);
  res.status(status).json({ error });
}

module.exports = errorHandler;
