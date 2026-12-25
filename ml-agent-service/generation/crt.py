"""CRT timetable: batches x modules x trainers x session slots, solved with CP-SAT."""
import math
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import List

from ortools.sat.python import cp_model
from pydantic import BaseModel

from .common import SpecError, nice, read_date, read_days, read_fields, reply, split, to_min
from .graph import columns, link, read_span, topo_order, working_days
from .schedule_checks import check_blocks


class Module(BaseModel):
    name: str
    sessions: int
    trainers: List[str]
    after: List[str] = []


class Spec(BaseModel):
    start_date: str
    end_date: str
    days_off: List[str] = []
    holidays: List[str] = []
    session_times: List[str]
    batches: List[str]
    rooms: List[str] = []
    modules: List[Module]


CHANGEABLE = {"end_date"}


class _Read(BaseModel):
    start_date: str = ""
    end_date: str = ""
    days_off: List[str] = []
    works_every_day: bool = False
    holidays: List[str] = []
    session_times: List[str] = []
    batches: List[str] = []
    rooms: List[str] = []
    modules: List[str] = []


_PROMPT = """Read a campus training plan into fields. session_times: each daily session as HH:MM-HH:MM.
batches: every group being trained. rooms: room names. In `modules`, one string per module:
name | total hours per batch | number of sessions per batch | trainers, ';' separated | modules that must finish first, ';' separated
Leave a part empty if not stated."""


def _needs(spec):
    """Lower bounds on the number of session slots, each with its reason."""
    n = len(spec.batches)
    per_batch = sum(m.sessions for m in spec.modules)
    needs = [(per_batch, f"Each batch has {per_batch} sessions")]
    alone = Counter()
    for m in spec.modules:
        needs.append((m.sessions * math.ceil(n / len(m.trainers)),
                      f"{m.name} has {len(m.trainers)} trainer(s) for {n} batch(es)"))
        if len(m.trainers) == 1:
            alone[m.trainers[0]] += m.sessions * n
    needs += [(load, f"{who} has to take {load} sessions alone") for who, load in alone.items()]
    if spec.rooms:
        needs.append((math.ceil(per_batch * n / len(spec.rooms)),
                      f"{per_batch * n} classes share {len(spec.rooms)} room(s)"))
    return needs


def build_spec(text):
    data = read_fields(_Read, _PROMPT, text)
    notes = []
    start = read_date(data.start_date, "start date")
    if not start:
        raise SpecError("Give the date the training starts.")
    batches = list(dict.fromkeys(b.strip() for b in data.batches if b.strip()))
    if not batches:
        raise SpecError("Name the batches being trained.")
    off = read_days(data.days_off)
    if not off and not data.works_every_day:
        off = ["Sunday"]
        notes.append("Assumed: Sundays off.")
    times = [read_span(t, "session time") for t in data.session_times]
    if not times:
        times = ["09:30-12:30", "13:30-16:30"]
        notes.append("Assumed: two sessions a day, 09:30-12:30 and 13:30-16:30.")
    times = sorted(set(times))
    for a, b in zip(times, times[1:]):
        if b.split("-")[0] < a.split("-")[1]:
            raise SpecError(f"Sessions {a} and {b} overlap.")
    average = sum(to_min(z) - to_min(a) for a, z in (t.split("-") for t in times)) / len(times)
    modules = []
    for line in data.modules:
        name, hours, count, trainers, after = columns(line, 5)
        if not name:
            continue
        number = re.search(r"\d+(\.\d+)?", count)
        if number:
            sessions = math.ceil(float(number.group()))
            total = re.search(r"\d+(\.\d+)?", hours)
            if total and math.ceil(float(total.group()) * 60 / average) != sessions:
                notes.append(f"{name}: {total.group()} hours and {sessions} sessions disagree; I used {sessions} sessions.")
        else:
            number = re.search(r"\d+(\.\d+)?", hours)
            if not number:
                raise SpecError(f"How many hours or sessions does '{name}' need?")
            sessions = math.ceil(float(number.group()) * 60 / average)
        if not 1 <= sessions <= 200:
            raise SpecError(f"'{name}' needs between 1 and 200 sessions.")
        people = list({p.casefold(): p for p in split(trainers)}.values())
        if not people:
            people = [f"{name} trainer"]
            notes.append(f"Assumed: one trainer for {name}.")
        modules.append(Module(name=name, sessions=sessions, trainers=people, after=split(after, r";")))
    if not modules:
        raise SpecError("List the modules and their hours.")
    end = read_date(data.end_date, "end date")
    if end and end < start:
        raise SpecError("The end date is before the start date.")
    spec = Spec(start_date=start, end_date=end or start, days_off=off, session_times=times, batches=batches,
                holidays=[h for h in (read_date(v, "holiday") for v in data.holidays) if h],
                rooms=list(dict.fromkeys(r.strip() for r in data.rooms if r.strip())), modules=modules)
    if not end:
        days = math.ceil(max(k for k, _ in _needs(spec)) * 1.25 / len(times)) + 1
        spec.end_date = working_days(start, off, spec.holidays, count=days)[-1]
        notes.append("Assumed: no end date given, so I picked the window and finish as early as possible.")
    return spec, notes


def _solve(spec, slots, capped):
    model = cp_model.CpModel()
    total_slots, n = len(slots), len(spec.batches)
    by_day = defaultdict(list)
    for s, slot in enumerate(slots):
        by_day[slot[0]].append(s)
    size = {m.name: m.sessions for m in spec.modules}
    x, trainer_busy = {}, defaultdict(list)
    room_load = [[] for _ in slots]
    finish = model.new_int_var(0, total_slots, "finish")
    for b in range(n):
        at, batch_busy = {}, [[] for _ in slots]
        for m, module in enumerate(spec.modules):
            cells = at[module.name] = [[] for _ in slots]
            choice = [model.new_bool_var(f"y{b}_{m}_{k}") for k in range(len(module.trainers))]
            model.add_exactly_one(choice)  # one trainer stays with a batch for a module
            for k, trainer in enumerate(module.trainers):
                for s in range(total_slots):
                    v = x[b, m, k, s] = model.new_bool_var(f"x{b}_{m}_{k}_{s}")
                    model.add_implication(v, choice[k])
                    model.add(finish >= s + 1).only_enforce_if(v)
                    cells[s].append(v)
                    batch_busy[s].append(v)
                    room_load[s].append(v)
                    trainer_busy[trainer.casefold(), s].append(v)
            model.add(sum(v for cell in cells for v in cell) == module.sessions)
            if capped:
                cap = max(1, math.ceil(module.sessions / len(by_day)))
                for day in by_day.values():
                    model.add(sum(v for s in day for v in cells[s]) <= cap)
        for module in spec.modules:
            for first in module.after:
                done = []
                for s in range(total_slots):
                    model.add(size[first] * sum(at[module.name][s]) <= sum(done))
                    done += at[first][s]
        for lits in batch_busy:
            model.add_at_most_one(lits)
    for lits in trainer_busy.values():
        model.add_at_most_one(lits)
    if spec.rooms:
        for lits in room_load:
            model.add(sum(lits) <= len(spec.rooms))
    classes = n * sum(size.values())
    model.minimize(finish * (total_slots * classes + 1) + sum(key[3] * v for key, v in x.items()))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 20
    solver.parameters.num_workers = 8
    status = solver.solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return status, None
    return status, sorted((s, b, m, k) for (b, m, k, s), v in x.items() if solver.value(v))


def solve(spec):
    topo_order(link(spec.modules))
    dates = working_days(spec.start_date, spec.days_off, spec.holidays, end=spec.end_date)
    slots = [(d, t.split("-")[0], to_min(t.split("-")[1]) - to_min(t.split("-")[0]))
             for d in dates for t in spec.session_times]
    n = len(spec.batches)
    understood = [["Batches", ", ".join(spec.batches)],
                  ["Window", f"{nice(spec.start_date)} to {nice(spec.end_date)}, {len(dates)} working days"],
                  ["Sessions a day", ", ".join(spec.session_times)],
                  ["Rooms", ", ".join(spec.rooms) or "not limited"]]
    understood += [[m.name, f"{m.sessions} sessions per batch, {', '.join(m.trainers)}"
                    + (f", after {', '.join(m.after)}" if m.after else "")] for m in spec.modules]
    needs = _needs(spec)
    short = [f"{why}: that needs {k} session slots, the dates give {len(slots)}." for k, why in needs if k > len(slots)]
    if short:
        count = math.ceil(max(k for k, _ in needs) / len(spec.session_times))
        last = working_days(spec.start_date, spec.days_off, spec.holidays, count=count)[-1]
        return reply(False, "This training doesn't fit the dates.", diagnostics=short, understood=understood,
                     suggestions=[{"label": f"Extend to {nice(last)}", "changes": {"end_date": last}}])
    if (n * sum(m.sessions for m in spec.modules) > 600
            or n * len(slots) * sum(len(m.trainers) for m in spec.modules) > 40000):
        raise SpecError("That is too big to solve at once. Split it by year or month.")

    status, picks = _solve(spec, slots, True)
    if picks is None:
        status, picks = _solve(spec, slots, False)
        if picks is not None:
            understood.append(["Note", "Some days repeat a module because the dates are too tight to spread it."])
    if picks is None:
        if status != cp_model.INFEASIBLE:
            return reply(False, "The solver ran out of time. Try a shorter window.", understood=understood)
        later = (date.fromisoformat(spec.end_date) + timedelta(days=7)).isoformat()
        return reply(False, "Trainer, room and ordering limits collide in these dates.", understood=understood,
                     suggestions=[{"label": "Add one week", "changes": {"end_date": later}}])

    rows, blocks = [], []
    done, in_slot, taken = Counter(), Counter(), defaultdict(list)
    load, hours = Counter(), Counter()
    for s, b, m, k in picks:
        module, batch = spec.modules[m], spec.batches[b]
        trainer = module.trainers[k]
        day, at, minutes = slots[s]
        room = ""
        if spec.rooms:  # each batch keeps its own room when there are enough
            room = spec.rooms[b] if len(spec.rooms) >= n else spec.rooms[in_slot[s]]
        in_slot[s] += 1
        done[batch, module.name] += 1
        taken[b, module.name].append(s)
        load[trainer] += 1
        hours[trainer] += minutes / 60
        rows.append({"title": f"{module.name} - {batch}", "activityType": module.name,
                     "scheduledStart": f"{day}T{at}:00", "durationMinutes": minutes, "venue": room,
                     "description": f"Batch: {batch} | Trainer: {trainer} | "
                                    f"Session: {done[batch, module.name]}/{module.sessions}",
                     "requiredResources": trainer})
        begin = date.fromisoformat(day).toordinal() * 1440 + to_min(at)
        blocks.append({"name": f"{batch} {module.name} {done[batch, module.name]}", "start": begin,
                       "end": begin + minutes, "lane": room, "people": [trainer, f"batch {batch}"]})

    problems = check_blocks(blocks)
    for b, batch in enumerate(spec.batches):
        for module in spec.modules:
            if len(taken[b, module.name]) != module.sessions:
                problems.append(f"{batch}: wrong number of {module.name} sessions")
            problems += [f"{batch}: {module.name} starts before {first} ends" for first in module.after
                         if min(taken[b, module.name]) <= max(taken[b, first])]
    if problems:
        return reply(False, "The timetable failed the independent check.", diagnostics=problems[:5])

    finish = slots[picks[-1][0]][0]
    understood.append(["Finishes", nice(finish)])
    preview = [{"heading": "Trainer load", "columns": ["Trainer", "Sessions", "Hours"],
                "rows": [[who, str(count), f"{hours[who]:g}"] for who, count in load.most_common()]}]
    return reply(True, "Training timetable generated.", understood=understood, preview=preview, rows=rows,
                 detectedScheduleType="CRT / Training Program", startDate=spec.start_date, endDate=finish)
