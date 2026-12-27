const express = require('express');
const router = express.Router({ mergeParams: true }); // required to see :scheduleId from the parent router

const { requireAuthentication, attachUserIfPresent } = require('../middleware/auth');
const { requireReadAccess, requireRole, requireWholeTimetable } = require('../middleware/scheduleAccess');
const activityController = require('../controllers/activityController');

// req.schedule is already loaded by scheduleRoutes.js before this router is reached.

router.get('/', attachUserIfPresent, requireReadAccess, activityController.listActivities);
router.post('/', requireAuthentication, requireRole('manager'), requireWholeTimetable, activityController.createActivity);
router.patch('/:activityId', requireAuthentication, requireRole('manager'), requireWholeTimetable, activityController.updateActivity);
router.delete('/:activityId', requireAuthentication, requireRole('manager'), requireWholeTimetable, activityController.deleteActivity);

router.patch('/:activityId/stakeholders', requireAuthentication, requireRole('manager'), requireWholeTimetable, activityController.updateStakeholders);

module.exports = router;