// Shared response-shaping. Owners and managers see the whole timetable. Other members
// see only their own membership, never the access code or who else is on the list.
// Visitors (public or code access) see no internal fields at all.
function serializeSchedule(schedule, viewerRole, viewerId) {
  const obj = schedule.toObject ? schedule.toObject() : schedule;
  if (viewerRole === 'owner' || viewerRole === 'manager') return obj;
  const { members = [], accessCode, linkedIds, notShared, ...publicFields } = obj;
  if (!viewerRole) return publicFields;
  return { ...publicFields, members: members.filter((m) => String(m.userId) === String(viewerId)) };
}

function serializeActivity(activity, viewerRole) {
  const obj = activity.toObject ? activity.toObject() : activity;
  if (viewerRole) return obj;
  const { stakeholders, ...publicFields } = obj;
  return publicFields;
}

module.exports = { serializeSchedule, serializeActivity };