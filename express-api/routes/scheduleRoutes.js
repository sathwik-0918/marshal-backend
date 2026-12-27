const express = require('express');
const router = express.Router();

const { requireAuthentication, attachUserIfPresent } = require('../middleware/auth');
const { loadSchedule, requireReadAccess, requireRole, requireWholeTimetable } = require('../middleware/scheduleAccess');
const limit = require('../middleware/limit');
const approved = require('../middleware/creators');
const scheduleController = require('../controllers/scheduleController');
const referenceEntryController = require('../controllers/referenceEntryController');
const changeController = require('../controllers/changeController');
const scheduleFromFileController = require('../controllers/scheduleFromFileController');
const generateController = require('../controllers/generateController');
const generateExamController = require('../controllers/generateExamController');
const generateStructuredController = require('../controllers/generateStructuredController');
const activityRoutes = require('./activityRoutes');

const agentController = require('../controllers/agentController');

const multer = require('multer');
const upload = multer({ storage: multer.memoryStorage(), limits: { fileSize: 10 * 1024 * 1024 } }); // 10MB cap
const knowledgeController = require('../controllers/knowledgeController');

const proposalController = require('../controllers/proposalController');

const memberController = require('../controllers/memberController');
const bulkImportController = require('../controllers/bulkImportController');

// IMPORTANT ORDER: these two have no :scheduleId and MUST be
// registered before the router.use('/:scheduleId', ...) below it —
// otherwise Express would match "discover" and "mine" AS IF they
// were a :scheduleId value, and loadSchedule would try (and fail)
// to look up a schedule literally named "discover".
router.get('/discover', scheduleController.discoverPublicSchedules);
router.get('/mine', requireAuthentication, scheduleController.listMySchedules);
router.post('/', requireAuthentication, scheduleController.createSchedule);
router.post('/from-file/preview', requireAuthentication, approved, limit(8), upload.single('file'), scheduleFromFileController.previewFromFile);
router.post('/from-file/preview-document', requireAuthentication, approved, limit(8), upload.single('file'), scheduleFromFileController.previewFromDocument);
router.post('/from-file/confirm', requireAuthentication, scheduleFromFileController.confirmFromFile);
// Generation routes - MUST stay above router.use('/:scheduleId', loadSchedule),
// same as /discover, /mine and /from-file/*. Below that line, "generate" is
// read as a schedule ID and Mongoose throws the CastError you're seeing.
router.get('/generate/departments', requireAuthentication, generateController.departments);
router.post('/generate/preview', requireAuthentication, approved, limit(6), generateController.previewGeneration);
router.post('/generate/confirm', requireAuthentication, generateController.confirmGeneration);
router.post('/generate/refine', requireAuthentication, approved, limit(10), generateController.refineGeneration);
router.post('/generate/explain', requireAuthentication, approved, limit(10), generateController.explainGeneration);
const previewAssist = require('../controllers/previewAssistController');
router.post('/generate/assist', requireAuthentication, approved, limit(15), previewAssist.assist);
router.post('/generate/why', requireAuthentication, previewAssist.why);
router.post('/generate/exam/preview', requireAuthentication, approved, limit(6), generateExamController.previewExam);
router.post('/generate/structured/:kind/preview', requireAuthentication, approved, limit(6), generateStructuredController.previewStructured);

router.use('/:scheduleId', loadSchedule);

const assistant = require('../controllers/timetableAssistantController');
const managers = [requireAuthentication, requireRole('manager')];

router.get('/:scheduleId/assistant', managers, assistant.history);
router.post('/:scheduleId/assistant', managers, approved, limit(15), assistant.message);
router.post('/:scheduleId/assistant/apply', managers, assistant.apply);
router.post('/:scheduleId/assistant/undo', managers, assistant.undo);
router.delete('/:scheduleId/assistant', managers, assistant.clear);
const people = require('../controllers/peopleController');
router.get('/:scheduleId/people', managers, people.list);
router.post('/:scheduleId/people', managers, people.save);
router.post('/:scheduleId/people/file', managers, upload.single('file'), people.readFile);
router.delete('/:scheduleId/people/:personId', managers, people.remove);
const years = require('../controllers/yearController');
router.post('/:scheduleId/years/preview', managers, requireWholeTimetable, approved, limit(6), years.preview);
router.post('/:scheduleId/years/confirm', managers, requireWholeTimetable, years.confirm);
router.delete('/:scheduleId/years/:year', managers, years.remove);
const collegeController = require('../controllers/collegeController');
router.get('/:scheduleId/college', managers, collegeController.overview);
router.put('/:scheduleId/college/links', managers, collegeController.setLinks);
router.patch('/:scheduleId/college/members/:userId', managers, collegeController.setYears);
router.post('/:scheduleId/college/new-code', managers, collegeController.newCode);
router.get('/:scheduleId/export', attachUserIfPresent, requireReadAccess, require('../controllers/exportController').download);
router.get('/:scheduleId/day-changes', attachUserIfPresent, requireReadAccess, assistant.dayChanges);
router.delete('/:scheduleId/day-changes/:changeId', managers, assistant.removeDayChange);

router.get('/:scheduleId', attachUserIfPresent, requireReadAccess, scheduleController.getSchedule);
router.get('/:scheduleId/reference-entries', attachUserIfPresent, requireReadAccess, referenceEntryController.listReferenceEntries);
router.get('/:scheduleId/changes', attachUserIfPresent, requireReadAccess, changeController.listRecentChanges);
router.post('/:scheduleId/report-problem', requireAuthentication, requireRole('stakeholder'), approved, limit(10), agentController.reportProblem);
router.post('/:scheduleId/knowledge', requireAuthentication, requireRole('manager'), requireWholeTimetable, upload.single('file'), knowledgeController.uploadKnowledge);
router.patch('/:scheduleId', requireAuthentication, requireRole('manager'), requireWholeTimetable, scheduleController.updateSchedule);
router.delete('/:scheduleId', requireAuthentication, requireRole('owner'), scheduleController.deleteSchedule);

router.get('/:scheduleId/proposals', requireAuthentication, requireRole('stakeholder'), proposalController.listProposals);
router.patch('/:scheduleId/proposals/:proposalId/decide', requireAuthentication, requireRole('manager'), requireWholeTimetable, proposalController.decideProposal);
// Nested activities inherit req.schedule from loadSchedule above —
// no second database lookup needed.
router.use('/:scheduleId/activities', activityRoutes);

router.get('/:scheduleId/members', requireAuthentication, requireRole('viewer'), memberController.listMembers);
router.post('/:scheduleId/members', requireAuthentication, requireRole('manager'), memberController.addMember);
router.post('/:scheduleId/activities/bulk-import/preview', requireAuthentication, requireRole('manager'), requireWholeTimetable, upload.single('file'), bulkImportController.previewImport);
router.post('/:scheduleId/activities/bulk-import/confirm', requireAuthentication, requireRole('manager'), requireWholeTimetable, bulkImportController.confirmImport);

router.patch('/:scheduleId/members/:userId', requireAuthentication, requireRole('manager'), memberController.changeMemberRole);
router.delete('/:scheduleId/members/:userId', requireAuthentication, memberController.removeMember);

module.exports = router;
