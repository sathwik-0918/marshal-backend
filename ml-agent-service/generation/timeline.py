"""Minute-level scheduling on stages/rooms with shared people (CP-SAT, 5-minute grid)."""
import math
import re
from collections import Counter, defaultdict
from types import SimpleNamespace
from typing import List, Optional

from ortools.sat.python import cp_model
from pydantic import BaseModel

from .common import SpecError, nice, read_date, read_days, read_fields, read_time, reply, split, to_hhmm, to_min
from .graph import columns, link, read_span, topo_order, working_days
from .schedule_checks import check_blocks

U, DAY = 5, 288  # grid minutes, grid units per day
UNSURE = "?timeout"
_domain = getattr(cp_model.Domain, "from_intervals", None) or cp_model.Domain.FromIntervals


class Item(BaseModel):
    name: str
    minutes: int
    stages: List[str] = []
    people: List[str] = []
    category: str = "Event"
    after: List[str] = []
    date: Optional[str] = None
    time: Optional[str] = None


class Spec(BaseModel):
    kind: str = "custom"
    start_date: str
    end_date: str
    days_off: List[str] = []
    day_start: str = "09:00"
    day_end: str = "17:00"
    breaks: List[str] = []
    stages: List[str]
    gap_minutes: int = 0
    rest_minutes: int = 0
    items: List[Item]


CHANGEABLE = {"end_date", "day_end", "gap_minutes"}


class _Read(BaseModel):
    start_date: str = ""
    end_date: str = ""
    days_off: List[str] = []
    day_start: str = ""
    day_end: str = ""
    breaks: List[str] = []
    stages: List[str] = []
    gap_minutes: Optional[int] = None
    rest_minutes: Optional[int] = None
    items: List[str] = []


_PROMPT = """Read an event or work schedule into fields. breaks: each as HH:MM-HH:MM. stages: the stages, halls or rooms available.
In `items`, one string per item, in this order:
name | length in minutes | venue, only if the text ties it to one | who performs or takes part, ';' separated | one-word category such as Dance, Music, Drama, Ceremony, Exam | items that must finish before it, ';' separated | date | fixed start time | first or last, if it must open or close the event
Leave a part empty if not stated. gap_minutes: time between items on one stage. rest_minutes: time the same people need between items."""


def build_spec(text, kind):
    data = read_fields(_Read, _PROMPT, text)
    notes, fest = [], kind == "cultural"
    start = read_date(data.start_date, "date")
    if not start:
        raise SpecError("Give the date of the event.")
    end = read_date(data.end_date, "end date") or start
    if end < start:
        raise SpecError("The end date is before the start date.")
    day_start, day_end = read_time(data.day_start, "start time"), read_time(data.day_end, "end time")
    if not day_start or not day_end:
        notes.append("Assumed: 09:00 to 17:00 where hours weren't given.")
    day_start, day_end = day_start or "09:00", day_end or "17:00"
    if day_end <= day_start:
        raise SpecError("The day ends before it starts.")
    gap = data.gap_minutes if data.gap_minutes is not None else (10 if fest else 0)
    rest = data.rest_minutes if data.rest_minutes is not None else (15 if fest else 0)
    if fest and (data.gap_minutes is None or data.rest_minutes is None):
        notes.append(f"Assumed: {gap} min stage changeover, {rest} min between two appearances by the same people.")

    venues = {}

    def venue(value):
        return venues.setdefault(value.casefold(), value)

    for value in data.stages:
        venue(value)
    items, firsts, lasts = [], [], []
    for line in data.items:
        name, length, stage, people, category, after, day, at, position = columns(line, 9)
        if not name:
            continue
        number = re.search(r"\d+", length)
        if not number or not 5 <= int(number.group()) <= 720:
            raise SpecError(f"Give '{name}' a length between 5 and 720 minutes.")
        item = Item(name=name, minutes=int(number.group()), stages=[venue(v) for v in split(stage)],
                    people=list({p.casefold(): p for p in split(people)}.values()),
                    category=category or "Event", after=split(after, r";"),
                    date=read_date(day, f"date of {name}"), time=read_time(at, f"time of {name}"))
        if item.date and not start <= item.date <= end:
            raise SpecError(f"'{name}' is dated outside the event.")
        if item.time and to_min(item.time) % U:
            raise SpecError(f"'{name}' starts at {item.time}; use a time in steps of 5 minutes.")
        items.append(item)
        if position.lower() == "first":
            firsts.append(name)
        elif position.lower() == "last":
            lasts.append(name)
    if not items or len(items) > 150:
        raise SpecError("List between 1 and 150 items.")
    for item in items:  # first/last become ordinary order rules
        if item.name in firsts:
            extra = firsts[:firsts.index(item.name)]
        elif item.name in lasts:
            extra = [o.name for o in items if o.name not in lasts] + lasts[:lasts.index(item.name)]
        else:
            extra = firsts
        item.after = list(dict.fromkeys(item.after + extra))
    return Spec(kind=kind, start_date=start, end_date=end, days_off=read_days(data.days_off),
                day_start=day_start, day_end=day_end, breaks=[read_span(b, "break") for b in data.breaks],
                stages=list(venues.values()) or ["Main Stage" if fest else "Main"],
                gap_minutes=max(0, gap), rest_minutes=max(0, rest), items=items), notes


def _segments(spec):
    """Unbroken free stretches of one day, in minutes."""
    pieces = [(to_min(spec.day_start), to_min(spec.day_end))]
    for pause in spec.breaks:
        bs, be = [to_min(v) for v in pause.split("-")]
        pieces = [p for a, z in pieces for p in ((a, min(z, bs)), (max(a, be), z)) if p[1] > p[0]]
    return pieces


def _place(spec, seconds=15):
    days = working_days(spec.start_date, spec.days_off, end=spec.end_date)
    model = cp_model.CpModel()
    size = {i.name: math.ceil(i.minutes / U) for i in spec.items}
    gap, rest = math.ceil(spec.gap_minutes / U), math.ceil(spec.rest_minutes / U)
    balance = spec.kind == "cultural" and len(days) > 1
    start, chosen = {}, {}
    lanes, busy, load = defaultdict(list), defaultdict(list), defaultdict(list)
    for n, item in enumerate(spec.items):
        allowed = [d for d, day in enumerate(days) if not item.date or day == item.date]
        ranges = []
        for d in allowed:
            for a, z in _segments(spec):
                lo, hi = d * DAY + math.ceil(a / U), d * DAY + z // U - size[item.name]
                if item.time:
                    pinned = d * DAY + to_min(item.time) // U
                    lo, hi = max(lo, pinned), min(hi, pinned)
                if lo <= hi:
                    ranges.append([lo, hi])
        if not ranges:
            return days, None, item.name
        s = start[item.name] = model.new_int_var_from_domain(_domain(ranges), f"s{n}")
        width = size[item.name]
        options = chosen[item.name] = {stage: model.new_bool_var(f"l{n}_{k}")
                                       for k, stage in enumerate(spec.stages)
                                       if not item.stages or stage in item.stages}
        model.add_exactly_one(list(options.values()))
        for k, (stage, on) in enumerate(options.items()):
            lanes[stage].append(model.new_optional_interval_var(s, width + gap, s + width + gap, on, f"i{n}_{k}"))
        for k, person in enumerate(item.people):
            busy[person.casefold()].append(model.new_interval_var(s, width + rest, s + width + rest, f"p{n}_{k}"))
        if balance:
            flags = []
            for d in allowed:
                flag = model.new_bool_var(f"d{n}_{d}")
                model.add(s >= d * DAY).only_enforce_if(flag)
                model.add(s < (d + 1) * DAY).only_enforce_if(flag)
                load[d].append(width * flag)
                flags.append(flag)
            model.add_exactly_one(flags)
    for item in spec.items:
        for first in item.after:
            model.add(start[item.name] >= start[first] + size[first])
    for blocks in list(lanes.values()) + list(busy.values()):
        model.add_no_overlap(blocks)
    horizon = len(days) * DAY
    big = horizon * len(spec.items) + 1
    if balance:  # spread a multi-day fest evenly
        peak = model.new_int_var(0, horizon * len(spec.stages), "peak")
        for terms in load.values():
            model.add(peak >= sum(terms))
        model.minimize(peak * big + sum(start.values()))
    else:
        finish = model.new_int_var(0, horizon, "finish")
        for name, s in start.items():
            model.add(finish >= s + size[name])
        model.minimize(finish * big + sum(start.values()))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = seconds
    solver.parameters.num_workers = 8
    status = solver.solve(model)
    if status == cp_model.UNKNOWN:
        return days, None, UNSURE
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return days, None, None
    placed = {name: (solver.value(s), next(k for k, on in chosen[name].items() if solver.value(on)))
              for name, s in start.items()}
    return days, placed, None


def _suggest(spec):
    count = len(working_days(spec.start_date, spec.days_off, end=spec.end_date))
    extra = working_days(spec.start_date, spec.days_off, count=count + 1)[-1]
    trials = [(f"Add {nice(extra)}", {"end_date": extra})]
    if spec.day_end < "21:00":
        later = to_hhmm(min(to_min(spec.day_end) + 120, 21 * 60))
        trials.append((f"Run until {later}", {"day_end": later}))
    if spec.gap_minutes:
        trials.append(("Remove the changeover gap", {"gap_minutes": 0}))
    return [{"label": label, "changes": changes} for label, changes in trials
            if _place(spec.model_copy(update=changes), 5)[1]]


def solve(spec):
    topo_order(link(spec.items))
    fest = spec.kind == "cultural"
    days = working_days(spec.start_date, spec.days_off, end=spec.end_date)
    segments = _segments(spec)
    free = sum(z - a for a, z in segments)
    understood = [["Dates", ", ".join(nice(d) for d in days)],
                  ["Hours", f"{spec.day_start} to {spec.day_end}"
                   + (f", breaks {', '.join(spec.breaks)}" if spec.breaks else "")],
                  ["Stages" if fest else "Rooms", ", ".join(spec.stages)],
                  ["Items", str(len(spec.items))],
                  ["Gaps", f"{spec.gap_minutes} min changeover, {spec.rest_minutes} min rest for the same people"]]
    problems = []
    if not days or not free:
        problems.append("There is no usable time in these dates and hours.")
    else:
        longest = max(z - a for a, z in segments)
        problems += [f"'{i.name}' runs {i.minutes} min; the longest unbroken stretch is {longest} min."
                     for i in spec.items if i.minutes > longest]
        need = sum(i.minutes + spec.gap_minutes for i in spec.items)
        have = len(days) * len(spec.stages) * (free + spec.gap_minutes * len(segments))
        if need > have:
            problems.append(f"The items need {need} stage-minutes; only {have} exist.")
        total = Counter()
        for item in spec.items:
            for person in item.people:
                total[person] += item.minutes
        problems += [f"{who} is needed for {mins} minutes; only {len(days) * free} exist."
                     for who, mins in total.items() if mins > len(days) * free]
    placed = None
    if not problems:
        days, placed, blocker = _place(spec)
        if blocker == UNSURE:
            return reply(False, "The solver ran out of time, so this is not proven impossible. Try fewer items.", understood=understood)
        if blocker:
            problems.append(f"'{blocker}' has no legal slot: check its fixed date/time against hours and breaks.")
    if not placed:
        return reply(False, "Not everything fits.", understood=understood, suggestions=_suggest(spec),
                     diagnostics=problems or ["Order rules, shared people and hours together leave no arrangement."])

    rows, blocks, calls = [], [], defaultdict(list)
    for item in sorted(spec.items, key=lambda i: placed[i.name][0]):
        at, stage = placed[item.name]
        day, minute = days[at // DAY], at % DAY * U
        info = [f"Category: {item.category}"]
        if item.people:
            info.append(f"Performers: {'; '.join(item.people)}")
        rows.append({"title": item.name, "activityType": item.category, "scheduledStart": f"{day}T{to_hhmm(minute)}:00",
                     "durationMinutes": item.minutes, "venue": stage, "description": " | ".join(info),
                     "requiredResources": "; ".join(item.people)})
        begin = at // DAY * 1440 + minute
        blocks.append({"name": item.name, "start": begin, "end": begin + item.minutes, "lane": stage,
                       "people": item.people, "after": item.after})
        for person in item.people:
            calls[person, day].append((minute, item.name, stage))
    problems = check_blocks(blocks, spec.gap_minutes, spec.rest_minutes)
    got = {r["title"]: r for r in rows}
    for item in spec.items:
        day, at = got[item.name]["scheduledStart"].split("T")
        if ((item.date and day != item.date) or (item.time and at[:5] != item.time)
                or (item.stages and got[item.name]["venue"] not in item.stages)):
            problems.append(f"{item.name} ignores its fixed date, time or venue")
    problems += [f"{b['name']} falls outside the day's hours" for b in blocks
                 if not any(a <= b["start"] % 1440 and b["start"] % 1440 + b["end"] - b["start"] <= z
                            for a, z in segments)]
    if problems:
        return reply(False, "The schedule failed the independent check.", diagnostics=problems[:5])
    sheet = [[who, nice(day), to_hhmm(max(acts[0][0] - 30, 0)),
              ", ".join(f"{to_hhmm(m)} {name} ({stage})" for m, name, stage in acts)]
             for (who, day), acts in sorted(calls.items())]
    preview = [{"heading": "Call sheet", "columns": ["Who", "Day", "Report by", "On at"], "rows": sheet}] if sheet else []
    return reply(True, "Schedule generated.", understood=understood, preview=preview, rows=rows,
                 detectedScheduleType="Cultural / College Events" if fest else "Custom Schedule",
                 startDate=days[0], endDate=days[-1])


def _kind(name):
    return SimpleNamespace(Spec=Spec, CHANGEABLE=CHANGEABLE, solve=solve,
                           build_spec=lambda text: build_spec(text, name))


cultural = _kind("cultural")
custom = _kind("custom")
