"""
Independent check of a finished exam timetable against its ExamSpec.
Deliberately imports nothing from exam_solver, so a bug there can't hide here.
"""
from collections import defaultdict
from datetime import date

_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _minutes(hhmm):
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def verify(spec, rows):
    """Returns a list of problems; empty means every rule holds."""
    problems = []
    by_exam = defaultdict(list)
    for row in rows:
        by_exam[row["exam_index"]].append(row)
    if any(i not in range(len(spec.exams)) for i in by_exam):
        problems.append("The result contains a paper that was never asked for.")

    named = list(dict.fromkeys(g for e in spec.exams for g in e.groups))
    sittings = defaultdict(list)  # group -> (date, start, end, subject)

    for i, exam in enumerate(spec.exams):
        placed = by_exam.get(i, [])
        if not placed:
            problems.append(f"'{exam.subject}' is missing.")
            continue
        if len({(r["date"], r["time"], r["duration_minutes"]) for r in placed}) != 1:
            problems.append(f"'{exam.subject}' has different timings for different groups.")
        if len(placed) != len(exam.groups or [None]) or {r["group"] for r in placed} != set(exam.groups or [None]):
            problems.append(f"'{exam.subject}' is missing a group or has an extra one.")

        row = placed[0]
        iso, start, duration = row["date"], row["time"], row["duration_minutes"]
        day = date.fromisoformat(iso)
        matching = [s for s in spec.sessions if s.start_time == start]
        if not matching:
            problems.append(f"'{exam.subject}' doesn't start at a session time.")
        elif exam.fixed_session and exam.fixed_session not in {s.label for s in matching}:
            problems.append(f"'{exam.subject}' is not in its pinned session.")
        allowed = {exam.duration_minutes} if exam.duration_minutes else {s.duration_minutes for s in matching}
        if duration not in allowed:
            problems.append(f"'{exam.subject}' has the wrong duration.")
        if iso < spec.start_date or (spec.end_date and iso > spec.end_date):
            problems.append(f"'{exam.subject}' is outside the exam window.")
        if iso in spec.skip_dates:
            problems.append(f"'{exam.subject}' is on a holiday.")
        if _WEEKDAYS[day.weekday()] in spec.skip_weekdays and exam.fixed_date != iso:
            problems.append(f"'{exam.subject}' is on a day off.")
        if exam.fixed_date and iso != exam.fixed_date:
            problems.append(f"'{exam.subject}' is not on its pinned date.")
        if exam.not_before and iso < exam.not_before:
            problems.append(f"'{exam.subject}' is earlier than allowed.")
        if exam.not_after and iso > exam.not_after:
            problems.append(f"'{exam.subject}' is later than allowed.")

        for group in (exam.groups or named + ["*"]):
            sittings[group].append((day, _minutes(start), _minutes(start) + duration, exam.subject))

    limit = 1 if spec.min_gap_days > 0 else spec.max_per_day
    for group, items in sittings.items():
        items.sort()
        per_day = defaultdict(int)
        busy_day, busy_until = None, 0
        for day, start, end, subject in items:
            per_day[day] += 1
            if day == busy_day and start < busy_until:
                problems.append(f"{group}: '{subject}' overlaps another paper on {day}.")
            busy_until = max(busy_until, end) if day == busy_day else end
            busy_day = day
        for day, count in per_day.items():
            if count > limit:
                problems.append(f"{group}: {count} papers on {day}, limit is {limit}.")
        days = sorted(per_day)
        for first, second in zip(days, days[1:]):
            if spec.min_gap_days > 0 and (second - first).days - 1 < spec.min_gap_days:
                problems.append(f"{group}: too few free days between {first} and {second}.")
    return problems
