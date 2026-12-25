"""Project plan: Kahn order, CP-SAT so nobody does two tasks at once, critical chain."""
import math
import re
from collections import defaultdict
from datetime import date
from typing import List, Optional

from ortools.sat.python import cp_model
from pydantic import BaseModel

from .common import SpecError, nice, read_date, read_days, read_fields, reply, split
from .graph import columns, cpm, critical_chain, link, topo_order, working_days
from .schedule_checks import check_blocks


class Task(BaseModel):
    name: str
    days: int
    after: List[str] = []
    people: List[str] = []


class Spec(BaseModel):
    start_date: str
    deadline: Optional[str] = None
    days_off: List[str] = []
    holidays: List[str] = []
    tasks: List[Task]


CHANGEABLE = {"deadline"}


class _Read(BaseModel):
    start_date: str = ""
    deadline: str = ""
    days_off: List[str] = []
    works_every_day: bool = False
    holidays: List[str] = []
    tasks: List[str] = []


_PROMPT = """Read a project plan into fields. In `tasks`, one string per task:
name | duration with its unit, e.g. '3 days' or '2 weeks' | tasks it waits for, ';' separated | people doing it, ';' separated
Refer to other tasks by exactly the same names. Leave a part empty if not stated.
days_off: weekdays nobody works. works_every_day: true only if the text says so."""


def build_spec(text):
    data = read_fields(_Read, _PROMPT, text)
    notes = []
    start = read_date(data.start_date, "start date")
    if not start:
        raise SpecError("Give the date the project starts.")
    off = read_days(data.days_off)
    if not off and not data.works_every_day:
        off = ["Saturday", "Sunday"]
        notes.append("Assumed: Saturday and Sunday are not working days.")
    tasks = []
    for line in data.tasks:
        name, length, after, people = columns(line, 4)
        if not name:
            continue
        number = re.search(r"\d+(\.\d+)?", length)
        amount = float(number.group()) if number else 0
        if "week" in length.lower():
            amount *= 7 - len(off)
            note = f"1 week counted as {7 - len(off)} working days."
            if note not in notes:
                notes.append(note)
        days = math.ceil(amount)
        if not 1 <= days <= 250:
            raise SpecError(f"How many working days does '{name}' take? (1 to 250)")
        tasks.append(Task(name=name, days=days, after=split(after, r";"),
                          people=list({p.casefold(): p for p in split(people)}.values())))
    if not tasks or len(tasks) > 100:
        raise SpecError("List between 1 and 100 tasks.")
    deadline = read_date(data.deadline, "deadline")
    if deadline and deadline < start:
        raise SpecError("The deadline is before the start date.")
    holidays = [h for h in (read_date(v, "holiday") for v in data.holidays) if h]
    return Spec(start_date=start, deadline=deadline, days_off=off, holidays=holidays, tasks=tasks), notes


def _level(tasks, after):
    horizon = sum(t.days for t in tasks)
    model = cp_model.CpModel()
    start = {t.name: model.new_int_var(0, horizon, f"s{i}") for i, t in enumerate(tasks)}
    length = {t.name: t.days for t in tasks}
    finish = model.new_int_var(0, horizon, "finish")
    busy = defaultdict(list)
    for i, t in enumerate(tasks):
        s = start[t.name]
        block = model.new_interval_var(s, t.days, s + t.days, f"i{i}")
        for person in t.people:
            busy[person.casefold()].append(block)
        model.add(finish >= s + t.days)
        for p in after[t.name]:
            model.add(s >= start[p] + length[p])
    for blocks in busy.values():
        model.add_no_overlap(blocks)
    model.minimize(finish * (horizon * len(tasks) + 1) + sum(start.values()))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 10
    solver.parameters.num_workers = 8
    if solver.solve(model) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None
    return {name: solver.value(var) for name, var in start.items()}


def solve(spec):
    after = link(spec.tasks)
    order = topo_order(after)
    length = {t.name: t.days for t in spec.tasks}
    ideal = cpm(length, after, order)[3]
    start = _level(spec.tasks, after)
    if start is None:
        return reply(False, "The solver ran out of time. Try again.")
    owners = {t.name: {p.casefold() for p in t.people} for t in spec.tasks}
    # A shared owner is also a dependency: add it, then run CPM on the combined graph.
    arcs = {b: after[b] + [a for a in after if a not in after[b] and owners[a] & owners[b]
                           and start[a] + length[a] <= start[b]] for b in after}
    es, ef, slack, total = cpm(length, arcs, sorted(after, key=start.get))
    chain = critical_chain(es, ef, arcs)
    calendar = working_days(spec.start_date, spec.days_off, spec.holidays, count=total)
    finish = calendar[-1]
    understood = [["Tasks", str(len(spec.tasks))], ["Starts", nice(spec.start_date)],
                  ["Days off", ", ".join(spec.days_off) or "none"],
                  ["Length", f"{total} working days, finishing {nice(finish)}"],
                  ["One critical chain", " → ".join(chain)]]
    if total > ideal:
        understood.append(["Bottleneck is people", f"with unlimited people it would take {ideal} days; "
                                                   f"shared owners add {total - ideal}"])
    if spec.deadline and finish > spec.deadline:
        have = sum(1 for d in calendar if d <= spec.deadline)
        return reply(False, f"This needs {total} working days; only {have} fit before {nice(spec.deadline)}.",
                     understood=understood,
                     diagnostics=["These decide the length: " + " → ".join(f"{n} ({length[n]}d)" for n in chain)],
                     suggestions=[{"label": f"Move deadline to {nice(finish)}", "changes": {"deadline": finish}}])

    problems = check_blocks([{"name": t.name, "start": es[t.name], "end": ef[t.name], "people": t.people,
                              "after": after[t.name]} for t in spec.tasks])
    if problems:
        return reply(False, "The plan failed the independent check.", diagnostics=problems[:5], understood=understood)

    rows, table = [], []
    for t in sorted(spec.tasks, key=lambda t: (es[t.name], t.name)):
        n = t.name
        first, last = calendar[es[n]], calendar[ef[n] - 1]
        info = [f"Days: {t.days}", f"Slack: {slack[n]}"]
        if slack[n]:
            info.append(f"Float until: {calendar[ef[n] + slack[n] - 1]}")
        if t.after:
            info.append(f"After: {'; '.join(t.after)}")
        if t.people:
            info.append(f"Owner: {'; '.join(t.people)}")
        span = (date.fromisoformat(last) - date.fromisoformat(first)).days
        rows.append({"title": n, "activityType": "task" if slack[n] else "critical task",
                     "scheduledStart": f"{first}T09:00:00", "durationMinutes": span * 1440 + 480, "venue": "",
                     "description": " | ".join(info), "requiredResources": "; ".join(t.people)})
        table.append([n, nice(first), nice(last), str(t.days), str(slack[n]) if slack[n] else "critical",
                      ", ".join(t.after) or "-", ", ".join(t.people) or "-"])
    return reply(True, "Plan generated.", understood=understood, rows=rows,
                 preview=[{"heading": "Task table",
                           "columns": ["Task", "Start", "End", "Days", "Float", "Waits for", "Owner"],
                           "rows": table}],
                 detectedScheduleType="Project / Work Schedule", startDate=spec.start_date, endDate=finish)
