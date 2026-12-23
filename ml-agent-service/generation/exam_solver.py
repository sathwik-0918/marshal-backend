"""
Exam placement with CP-SAT. Stated rules are never relaxed: if they can't all
hold, we say why and suggest changes that were themselves solved and verified.

- one boolean per (paper, day, session); exactly one per paper
- per group: NoOverlap over real time intervals (catches overlapping sessions)
- per group: sliding window over calendar days (daily cap / free days)
- lexicographic objective (compact or spread)
"""
from collections import defaultdict
from datetime import date, timedelta

from ortools.sat.python import cp_model

from schemas import ExamSpec
from .exam_verify import verify

_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _minutes(hhmm):
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _nice(day):
    return day.strftime("%d %b %Y")


def _by_group(spec):
    named = list(dict.fromkeys(g for e in spec.exams for g in e.groups))
    groups = defaultdict(list)
    for i, exam in enumerate(spec.exams):
        for group in (exam.groups or named + ["*"]):
            groups[group].append(i)
    return groups


def _horizon_end(spec):
    if spec.end_date:
        return date.fromisoformat(spec.end_date)
    start = date.fromisoformat(spec.start_date)
    span = len(spec.exams) * (spec.min_gap_days + 1)
    end = start + timedelta(days=min(365, span * 2 + 14))
    for exam in spec.exams:
        if exam.fixed_date:
            end = max(end, date.fromisoformat(exam.fixed_date))
        if exam.not_before:
            end = max(end, date.fromisoformat(exam.not_before) + timedelta(days=span))
    return end


def _eligible_days(spec, end):
    pinned = {e.fixed_date for e in spec.exams if e.fixed_date}
    days, day = [], date.fromisoformat(spec.start_date)
    while day <= end:
        iso = day.isoformat()
        if iso not in spec.skip_dates and (_WEEKDAYS[day.weekday()] not in spec.skip_weekdays or iso in pinned):
            days.append(day)
        day += timedelta(days=1)
    return days


def _day_ok(spec, exam, day):
    iso = day.isoformat()
    if exam.fixed_date and iso != exam.fixed_date:
        return False
    # A day off is usable only by the paper explicitly pinned to it.
    if not exam.fixed_date and _WEEKDAYS[day.weekday()] in spec.skip_weekdays:
        return False
    if exam.not_before and iso < exam.not_before:
        return False
    return not (exam.not_after and iso > exam.not_after)


def _slots(spec, exam, days):
    return [(di, si)
            for di, day in enumerate(days) if _day_ok(spec, exam, day)
            for si, session in enumerate(spec.sessions)
            if not exam.fixed_session or session.label == exam.fixed_session]


def _solve(spec, seconds):
    """Returns (status, picked) where picked[i] = (date, session_index)."""
    days = _eligible_days(spec, _horizon_end(spec))
    slots = [_slots(spec, e, days) for e in spec.exams]
    if not days or any(not s for s in slots):
        return "infeasible", None

    model = cp_model.CpModel()
    x, intervals = {}, {}
    first = days[0].toordinal()
    for i, exam in enumerate(spec.exams):
        for di, si in slots[i]:
            session = spec.sessions[si]
            lit = model.new_bool_var(f"x_{i}_{di}_{si}")
            x[(i, di, si)] = lit
            start = (days[di].toordinal() - first) * 1440 + _minutes(session.start_time)
            intervals[(i, di, si)] = model.new_optional_fixed_size_interval_var(
                start, exam.duration_minutes or session.duration_minutes, lit, f"i_{i}_{di}_{si}")
        model.add_exactly_one(x[(i, di, si)] for di, si in slots[i])

    gap = spec.min_gap_days
    limit = 1 if gap > 0 else spec.max_per_day
    back_to_back = []
    for g, (group, ids) in enumerate(_by_group(spec).items()):
        model.add_no_overlap([intervals[(i, di, si)] for i in ids for di, si in slots[i]])
        on_day = defaultdict(list)
        for i in ids:
            for di, si in slots[i]:
                on_day[di].append(x[(i, di, si)])

        for di, day in enumerate(days):
            window = [lit for dj in range(di, len(days))
                      if (days[dj] - day).days <= gap for lit in on_day.get(dj, [])]
            if len(window) > limit:
                model.add(sum(window) <= limit)

        used = {}
        for di, lits in on_day.items():
            used[di] = model.new_bool_var(f"u_{g}_{di}")
            for lit in lits:
                model.add_implication(lit, used[di])
        for di in used:
            if di + 1 in used and (days[di + 1] - days[di]).days == 1:
                both = model.new_bool_var(f"b_{g}_{di}")
                model.add_bool_or([used[di].Not(), used[di + 1].Not(), both])
                back_to_back.append(both)

    last = model.new_int_var(0, len(days) - 1, "last")
    for (i, di, si), lit in x.items():
        model.add(last >= di).only_enforce_if(lit)

    n_sessions = len(spec.sessions)
    position = sum(lit * (di * n_sessions + si) for (i, di, si), lit in x.items())
    unit = len(spec.exams) * len(days) * n_sessions + 1
    if spec.objective == "spread":
        model.minimize(sum(back_to_back) * unit * len(days) + last * unit + position)
    else:
        model.minimize(last * unit * (len(back_to_back) + 1) + sum(back_to_back) * unit + position)

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = seconds
    solver.parameters.num_workers = 8
    solver.parameters.random_seed = 42
    status = solver.solve(model)
    if status == cp_model.INFEASIBLE:
        return "infeasible", None
    if status == cp_model.UNKNOWN:
        return "unknown", None
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise RuntimeError(f"CP-SAT returned {solver.status_name(status)}")

    picked = [next((days[di], si) for di, si in slots[i] if solver.value(x[(i, di, si)]))
              for i in range(len(spec.exams))]
    return ("optimal" if status == cp_model.OPTIMAL else "feasible"), picked


def _rows(spec, picked):
    rows = []
    for i, exam in enumerate(spec.exams):
        day, si = picked[i]
        session = spec.sessions[si]
        for group in (exam.groups or [None]):
            rows.append({
                "title": f"{exam.subject} - {group}" if group else exam.subject,
                "date": day.isoformat(), "time": session.start_time,
                "duration_minutes": exam.duration_minutes or session.duration_minutes,
                "exam_index": i, "group": group,
            })
    return rows


def _checked(spec, seconds):
    status, picked = _solve(spec, seconds)
    if picked is None:
        return status, [], []
    rows = _rows(spec, picked)
    return status, rows, verify(spec, rows)


def _contradictions(spec, days):
    out = [f"'{e.subject}' has no possible date/session - check its pinned or earliest/latest dates "
           f"against the window, holidays and days off."
           for e in spec.exams if not _slots(spec, e, days)]
    for i, a in enumerate(spec.exams):
        for b in spec.exams[i + 1:]:
            if (a.fixed_date and a.fixed_session
                    and (a.fixed_date, a.fixed_session) == (b.fixed_date, b.fixed_session)
                    and (not a.groups or not b.groups or set(a.groups) & set(b.groups))):
                out.append(f"'{a.subject}' and '{b.subject}' are both pinned to {a.fixed_date} "
                           f"{a.fixed_session} and share students.")
    return out


def _capacity_reasons(spec, days):
    """Greedy upper bound: if even this can't fit a group's papers, nothing can."""
    gap = spec.min_gap_days
    limit = 1 if gap > 0 else spec.max_per_day
    short = defaultdict(list)
    for group, ids in _by_group(spec).items():
        spans = []
        for session in spec.sessions:
            start = _minutes(session.start_time)
            shortest = min(spec.exams[i].duration_minutes or session.duration_minutes for i in ids)
            spans.append((start + shortest, start))
        spans.sort()
        fit, last = 0, None
        for day in days:
            if not any(_day_ok(spec, spec.exams[i], day) for i in ids):
                continue
            if last is not None and (day - last).days <= gap:
                continue
            count, free_from = 0, 0
            for end, start in spans:
                if count < limit and start >= free_from:
                    count, free_from = count + 1, end
            if count:
                fit, last = fit + count, day
        if len(ids) > fit:
            short[(len(ids), fit)].append(group)

    rule = f" with {gap} free day(s) between papers" if gap else ""
    return [f"{' and '.join(g for g in groups if g != '*') or 'Your exam group'}: {papers} paper(s) each, "
            f"but only {fit} can fit in these dates{rule}."
            for (papers, fit), groups in short.items()]


def _suggestions(spec):
    """Each suggestion is solved and verified before it is offered."""
    def works(changes):
        probe = spec.model_copy(update=changes)
        status, rows, problems = _checked(probe, 8)
        return (status, rows) if rows and not problems else (None, [])

    out = []
    if spec.end_date:
        wider = date.fromisoformat(spec.end_date) + timedelta(days=120)
        status, rows = works({"end_date": wider.isoformat(), "objective": "compact"})
        if rows:
            latest = date.fromisoformat(max(r["date"] for r in rows))
            label = "the earliest that works" if status == "optimal" else "a date that works"
            tag = " (earliest that works)" if status == "optimal" else ""
            out.append({"label": f"Move end date to {_nice(latest)}{tag}",
                        "changes": {"end_date": latest.isoformat()}})
    for smaller in range(spec.min_gap_days - 1, -1, -1):
        if works({"min_gap_days": smaller})[1]:
            out.append({"label": f"Allow {smaller} free day(s) between papers",
                        "changes": {"min_gap_days": smaller}})
            break
    if spec.min_gap_days == 0 and spec.max_per_day == 1 and works({"max_per_day": 2})[1]:
        out.append({"label": "Allow 2 papers per day", "changes": {"max_per_day": 2}})
    return out


def _fail(spec, message, diagnostics, suggestions=None):
    return {"feasible": False, "message": message, "diagnostics": diagnostics,
            "suggestions": suggestions or [], "notes": [],
            "activities": [], "stats": {}, "verified": False,
            "gap_requested": spec.min_gap_days, "gap_achieved": None}


def solve(spec: ExamSpec) -> dict:
    if not spec.exams:
        return _fail(spec, "No exams found in that text - list each subject by name.", [])
    days = _eligible_days(spec, _horizon_end(spec))
    blocking = _contradictions(spec, days)
    if blocking:
        return _fail(spec, "This can't be built as written.", blocking)
    reasons = _capacity_reasons(spec, days) if spec.end_date else []
    if reasons:
        return _fail(spec, "This can't be built in the dates you gave.", reasons, _suggestions(spec))

    status, rows, problems = _checked(spec, 25)
    if status == "unknown":
        return _fail(spec, "The solver ran out of time. This does NOT mean it's impossible - try again "
                           "or split the exams into two series.", [])
    if status == "infeasible":
        options = _suggestions(spec)
        return _fail(spec, "No timetable satisfies all of these rules together.",
                     [] if options else ["Relax one rule: the dates, the free days or a pinned paper."], options)
    if problems:
        return _fail(spec, "The result failed the independent check, so nothing is shown.", problems)

    notes = []
    if status == "feasible":
        notes.append("Time limit reached: every rule holds, but this may not be the most compact option.")
    return {
        "feasible": True, "message": "Exam timetable generated.", "diagnostics": [], "suggestions": [],
        "notes": notes,
        "activities": rows,
        "stats": {"exams_placed": len(spec.exams), "activities_created": len(rows),
                  "days_used": len({r["date"] for r in rows}), "window_days": len(days)},
        "verified": True, "gap_requested": spec.min_gap_days, "gap_achieved": spec.min_gap_days,
    }
