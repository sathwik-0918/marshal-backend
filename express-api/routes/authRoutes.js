const express = require('express');
const { requireAuthentication, attachUserIfPresent } = require('../middleware/auth');
const auth = require('../controllers/authController');

const router = express.Router();
router.use((req, res, next) => {
  res.set('Cache-Control', 'no-store');
  req.body = req.body || {};
  next();
});

router.get('/options', auth.options);
router.get('/me', attachUserIfPresent, auth.me);
router.patch('/me', requireAuthentication, auth.rename);
router.post('/signup/start', auth.signupStart);
router.post('/signup/verify', auth.signupVerify);
router.post('/login', auth.login);
router.post('/reset/start', auth.resetStart);
router.post('/reset/verify', auth.resetVerify);
router.post('/logout', auth.logout);
router.post('/logout-all', requireAuthentication, auth.logoutEverywhere);
router.post('/password', requireAuthentication, auth.changePassword);
router.get('/sessions', requireAuthentication, auth.listSessions);
router.delete('/sessions/:id', requireAuthentication, auth.endSession);
router.get('/google/start', auth.googleStart);
router.get('/google/callback', auth.googleCallback);

module.exports = router;
