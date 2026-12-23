"""Fixtures: circle method / seeded bracket decide WHO plays, CP-SAT decides WHEN and WHERE."""
import math
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Optional

from ortools.sat.python import cp_model
from pydantic import BaseModel, Field

from .common import (WEEK, SpecError, nice, read_date, read_days, read_fields, read_time, reply,
                     split, to_hhmm, to_min)
from .schedule_checks import ancestors, check_sports


class Competition(BaseModel):
    name: str
    format: str
    teams: list[str]
    groups: int = 1
    minutes: int = 60
    venues: list[str] = Field(default_factory=list)


class Spec(BaseModel):
    title: str = "Sports schedule"
    start_date: str
    end_date: Optional[str] = None
    days_off: list[str] = Field(default_factory=list)
    dates_off: list[str] = Field(default_factory=list)
    day_start: str = "09:00"
    day_end: str = "17:00"
    break_start: Optional[str] = None
    break_end: Optional[str] = None
    competitions: list[Competition]
    rest_minutes: int = 30
    changeover_minutes: int = 10
    max_per_day: int = 1


CHANGEABLE = {"end_date", "max_per_day", "day_end"}


class _Read(BaseModel):
    title: str = ""
    start_date: str = ""
    end_date: str = ""
    days_off: list[str] = Field(default_factory=list)
    dates_off: list[str] = Field(default_factory=list)
    day_start: str = ""
    day_end: str = ""
    break_time: str = ""
    venues: list[str] = Field(default_factory=list)
    competitions: list[str] = Field(default_factory=list)
    rest_minutes: Optional[int] = None
    max_matches_per_day: Optional[int] = None
    unsupported: list[str] = Field(default_factory=list)


_PROMPT = (
    "Extract a sports tournament requirement as JSON: title, start_date, end_date, days_off (weekdays), "
    "dates_off, day_start, day_end (playing hours), break_time as 'HH:MM-HH:MM', venues (grounds/courts), "
    "rest_minutes (between a team's matches), max_matches_per_day (per team), unsupported (other rules), and "
    "competitions: one string per sport as 'sport|format|teams separated by ;|number of groups|match minutes|"
    "venues separated by ;'. format is round robin, double round robin, knockout or groups + knockout. "
    "If only a team count is given, put the number in the teams field."
)
_LENGTHS = {"cricket": 180, "football": 90, "volleyball": 60, "kabaddi": 60, "basketball": 60,
            "badminton": 45, "tabletennis": 30, "khokho": 60, "throwball": 60}


def _format(raw):
    s = re.sub(r"[^a-z]", "", raw.lower())
    if "group" in s or ("league" in s and "knock" in s):
        return "groups_knockout"
    if "double" in s:
        return "double_round_robin"
    if "knock" in s or "elimin" in s:
        return "knockout"
    if "round" in s or "league" in s:
        return "round_robin"
    raise SpecError(f"I don't know the format '{raw}'. Use round robin, knockout or groups + knockout.")


def build_spec(text):
    parsed = read_fields(_Read, _PROMPT, text)
    notes = [f"NOT APPLIED: {u}" for u in parsed.unsupported if u.strip()]
    start = read_date(parsed.start_date, "start date")
    if not start:
        raise SpecError("State the first match date, e.g. 'from 11 January 2027'.")
    end = read_date(parsed.end_date, "end date")
    if end and end < start:
        raise SpecError("The end date is before the start date.")
    venues = [v.strip() for v in parsed.venues if v.strip()]

    competitions = []
    for raw in parsed.competitions:
        parts = [p.strip() for p in str(raw).split("|")] + [""] * 6
        name, fmt, teams, groups, length, own = parts[:6]
        name = name or "Matches"
        if not fmt:
            notes.append(f"Assumed: round robin for {name}.")
        fmt = _format(fmt or "round robin")
        names = split(teams)
        if len(names) == 1 and names[0].isdigit():
            names = [f"Team {k}" for k in range(1, int(names[0]) + 1)]
            notes.append(f"Assumed: placeholder team names for {name} (none given).")
        if not 2 <= len(names) <= 64 or len({n.casefold() for n in names}) != len(names):
            raise SpecError(f"{name} needs 2 to 64 different team names.")
        found = re.search(r"\d+", length)
        minutes = int(found.group()) if found else _LENGTHS.get(re.sub(r"[^a-z]", "", name.lower()), 60)
        if not found:
            notes.append(f"Assumed: {minutes}-minute {name} matches.")
        if not 10 <= minutes <= 480:
            raise SpecError(f"{name}: a match of {minutes} minutes doesn't look right.")
        count = re.search(r"\d+", groups)
        g = int(count.group()) if count else (2 if fmt == "groups_knockout" else 1)
        if fmt == "groups_knockout" and (g not in (2, 4) or len(names) < 2 * g):
            raise SpecError(f"{name}: groups + knockout needs 2 or 4 groups with at least 2 teams each.")
        ground = split(own) or venues
        if not ground:
            ground = ["Ground"]
            notes.append(f"Assumed: one ground for {name}.")
        competitions.append(Competition(name=name, format=fmt, teams=names, groups=g, minutes=minutes, venues=ground))
    if not competitions:
        raise SpecError("I found no sport or team list. State each sport, its format and teams.")

    day_start, day_end = read_time(parsed.day_start, "start time"), read_time(parsed.day_end, "end time")
    if not day_start or not day_end:
        notes.append("Assumed: playing hours 09:00 to 17:00 where not stated.")
    day_start, day_end = day_start or "09:00", day_end or "17:00"
    if day_end <= day_start:
        raise SpecError("Playing hours end before they start.")
    break_start = break_end = None
    if parsed.break_time.strip():
        pieces = re.split(r"-|–|\bto\b", parsed.break_time)
        if len(pieces) != 2:
            raise SpecError("Write the break like 13:00-14:00.")
        break_start, break_end = read_time(pieces[0], "break start"), read_time(pieces[1], "break end")
    rest, cap = parsed.rest_minutes, parsed.max_matches_per_day
    if rest is None:
        rest = 30
        notes.append("Assumed: 30 minutes rest between a team's matches.")
    if cap is None:
        cap = 1
        notes.append("Assumed: each team plays at most once a day.")
    if not 1 <= cap <= 6 or not 0 <= rest <= 1440:
        raise SpecError("Check the rest time and matches per day.")

    return Spec(title=parsed.title or "Sports schedule", start_date=start, end_date=end,
                days_off=read_days(parsed.days_off),
                dates_off=[d for d in (read_date(x, "day off") for x in parsed.dates_off) if d],
                day_start=day_start, day_end=day_end, break_start=break_start, break_end=break_end,
                competitions=competitions, rest_minutes=rest, max_per_day=cap), notes


def circle_method(teams):
    """Fix the first team and rotate the rest: n-1 rounds, nobody plays twice in a round."""
    ring = list(teams) + ([None] if len(teams) % 2 else [])
    n, rounds = len(ring), []
    for _ in range(n - 1):
        rounds.append([(ring[i], ring[n - 1 - i]) for i in range(n // 2)
                       if ring[i] is not None and ring[n - 1 - i] is not None])
        ring = [ring[0], ring[-1]] + ring[1:-1]
    return rounds


def seed_order(size):
    order = [1]
    while len(order) < size:
        total = len(order) * 2 + 1
        order = [x for seed in order for x in (seed, total - seed)]
    return order


def _matches(spec):
    matches = []

    def add(ci, stage, a, b, teams, feeders, round_no, from_groups=False):
        comp = spec.competitions[ci]
        matches.append({"comp": ci, "stage": stage, "a": a, "b": b, "teams": teams, "feeders": feeders,
                        "round": round_no, "minutes": comp.minutes, "venues": comp.venues, "from_groups": from_groups})
        return len(matches) - 1

    def league(ci, teams, prefix, double):
        rounds = circle_method(teams)
        if double:
            rounds += [[(b, a) for a, b in r] for r in rounds]
        ids = [add(ci, f"{prefix}Round {r + 1}", a, b, [a, b], [], r) for r, pairs in enumerate(rounds) for a, b in pairs]
        return ids, len(rounds)

    def knockout(ci, entrants, first_round):
        """entrant = (label, known teams, feeder matches, comes from groups)"""
        size = 1
        while size < len(entrants):
            size *= 2
        slots = [entrants[s - 1] if s <= len(entrants) else None for s in seed_order(size)]
        round_no = first_round
        while len(slots) > 1:
            stage = {2: "Final", 4: "Semi-final", 8: "Quarter-final"}.get(len(slots), f"Round of {len(slots)}")
            following, number = [], 0
            for a, b in zip(slots[::2], slots[1::2]):
                if a is None or b is None:
                    following.append(a or b)  # bye
                    continue
                number += 1
                label = stage if len(slots) == 2 else f"{stage} {number}"
                mid = add(ci, label, a[0], b[0], a[1] + b[1], a[2] + b[2], round_no, a[3] or b[3])
                following.append((f"Winner {label}", [], [mid], False))
            slots, round_no = following, round_no + 1

    for ci, comp in enumerate(spec.competitions):
        if comp.format in ("round_robin", "double_round_robin"):
            league(ci, comp.teams, "", comp.format == "double_round_robin")
        elif comp.format == "knockout":
            knockout(ci, [(t, [t], [], False) for t in comp.teams], 0)
        else:
            groups = [[] for _ in range(comp.groups)]
            for index, team in enumerate(comp.teams):  # snake seeding
                cycle, pos = divmod(index, comp.groups)
                groups[pos if cycle % 2 == 0 else comp.groups - 1 - pos].append(team)
            results = [league(ci, g, f"Group {chr(65 + k)} ", False) for k, g in enumerate(groups)]
            ids = {chr(65 + k): r[0] for k, r in enumerate(results)}
            order = ["A1", "B1", "A2", "B2"] if comp.groups == 2 else ["A1", "B1", "D1", "C1", "D2", "C2", "A2", "B2"]
            knockout(ci, [(f"Group {q[0]} no.{q[1]}", [], ids[q[0]], True) for q in order],
                     max(r[1] for r in results))
    return matches


def _depth(matches):
    memo = {}

    def chain(i):
        if i not in memo:
            memo[i] = 1 + max((chain(f) for f in matches[i]["feeders"]), default=0)
        return memo[i]

    return max(chain(i) for i in range(len(matches)))


def _starts(spec, length):
    out = []
    for s in range(to_min(spec.day_start), to_min(spec.day_end) - length + 1, 30):
        if spec.break_start and s < to_min(spec.break_end) and s + length > to_min(spec.break_start):
            continue
        out.append(s)
    return out


def _horizon(spec, matches):
    if spec.end_date:
        return date.fromisoformat(spec.end_date)
    venues = len({v for m in matches for v in m["venues"]})
    window = to_min(spec.day_end) - to_min(spec.day_start)
    load = Counter((m["comp"], t) for m in matches for t in m["teams"])
    need = max(math.ceil(sum(m["minutes"] for m in matches) / (venues * window)),
               math.ceil(max(load.values(), default=1) / spec.max_per_day), _depth(matches))
    return date.fromisoformat(spec.start_date) + timedelta(days=min(120, need * 2 + 7))


def _days(spec, end):
    days, d = [], date.fromisoformat(spec.start_date)
    while d <= end:
        if WEEK[d.weekday()] not in spec.days_off and d.isoformat() not in spec.dates_off:
            days.append(d)
        d += timedelta(days=1)
    return days


def _solve(spec, matches, seconds):
    days = _days(spec, _horizon(spec, matches))
    starts = {m["minutes"]: _starts(spec, m["minutes"]) for m in matches}
    if not days or any(not s for s in starts.values()):
        return "infeasible", None
    if sum(len(starts[m["minutes"]]) * len(m["venues"]) for m in matches) * len(days) > 200_000:
        raise SpecError("This is too large for one run. Give an end date or schedule one sport at a time.")

    model = cp_model.CpModel()
    first = days[0].toordinal()
    span = (days[-1].toordinal() - first + 1) * 1440
    x, by_venue, by_team, on_day, day_of, time_of = {}, defaultdict(list), defaultdict(list), defaultdict(list), [], []
    for i, m in enumerate(matches):
        chosen, day_terms, time_terms = [], [], []
        for di, d in enumerate(days):
            base = (d.toordinal() - first) * 1440
            for s in starts[m["minutes"]]:
                here = []
                for vi, v in enumerate(m["venues"]):
                    lit = model.new_bool_var(f"x{i}_{di}_{s}_{vi}")
                    x[i, di, s, v] = lit
                    by_venue[v].append(model.new_optional_fixed_size_interval_var(
                        base + s, m["minutes"] + spec.changeover_minutes, lit, f"v{i}_{di}_{s}_{vi}"))
                    here.append(lit)
                if m["teams"]:
                    playing = here[0]
                    if len(here) > 1:
                        playing = model.new_bool_var(f"y{i}_{di}_{s}")
                        model.add(playing == sum(here))
                    interval = model.new_optional_fixed_size_interval_var(
                        base + s, m["minutes"] + spec.rest_minutes, playing, f"t{i}_{di}_{s}")
                    for team in m["teams"]:
                        by_team[(m["comp"], team)].append(interval)
                        on_day[(m["comp"], team, di)].append(playing)
                chosen += here
                day_terms += [di * lit for lit in here]
                time_terms += [(base + s) * lit for lit in here]
        model.add_exactly_one(chosen)
        day_var = model.new_int_var(0, len(days) - 1, f"d{i}")
        time_var = model.new_int_var(0, span, f"s{i}")
        model.add(day_var == sum(day_terms))
        model.add(time_var == sum(time_terms))
        day_of.append(day_var)
        time_of.append(time_var)

    for intervals in list(by_venue.values()) + list(by_team.values()):
        model.add_no_overlap(intervals)
    for lits in on_day.values():
        if len(lits) > spec.max_per_day:
            model.add(sum(lits) <= spec.max_per_day)
    for i, m in enumerate(matches):
        for f in m["feeders"]:
            model.add(time_of[i] >= time_of[f] + matches[f]["minutes"] + spec.rest_minutes)
        strict = m["feeders"] if m["from_groups"] or spec.max_per_day == 1 else ancestors(matches, i, spec.max_per_day)
        for f in strict:
            model.add(day_of[i] > day_of[f])

    last = model.new_int_var(0, len(days) - 1, "last")
    for d in day_of:
        model.add(last >= d)
    n, rounds = len(matches), max(m["round"] for m in matches) + 1
    big = n * rounds * len(days) * span + n * span + 1
    early = sum((rounds - m["round"]) * day_of[i] for i, m in enumerate(matches))
    model.minimize(last * big + early * span + sum(time_of))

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
        raise RuntimeError(solver.status_name(status))
    placed = {i: (days[di].isoformat(), s, v) for (i, di, s, v), lit in x.items() if solver.value(lit)}
    return "ok", placed


def _bounds(spec, matches):
    days = len(_days(spec, date.fromisoformat(spec.end_date)))
    out = []
    venues = {v for m in matches for v in m["venues"]}
    window = to_min(spec.day_end) - to_min(spec.day_start)
    if spec.break_start:
        window -= to_min(spec.break_end) - to_min(spec.break_start)
    need = sum(m["minutes"] + spec.changeover_minutes for m in matches)
    have = days * len(venues) * (window + spec.changeover_minutes)
    if need > have:
        out.append(f"The matches need {need // 60} ground-hours but only {have // 60} exist in these dates.")
    load = Counter((m["comp"], t) for m in matches for t in m["teams"])
    if load and math.ceil(max(load.values()) / spec.max_per_day) > days:
        out.append(f"A team has {max(load.values())} matches but there are only {days} playing day(s).")
    if spec.max_per_day == 1 and _depth(matches) > days:
        out.append(f"The stages need {_depth(matches)} separate days; only {days} exist.")
    return out


def _suggestions(spec, matches):
    def works(changes):
        probe = spec.model_copy(update=changes)
        try:
            _, placed = _solve(probe, matches, 8)
        except SpecError:
            return None
        return placed if placed and not check_sports(probe, matches, placed) else None

    out = []
    if spec.end_date:
        placed = works({"end_date": (date.fromisoformat(spec.end_date) + timedelta(days=45)).isoformat()})
        if placed:
            latest = max(p[0] for p in placed.values())
            out.append({"label": f"Move end date to {nice(latest)}", "changes": {"end_date": latest}})
    if spec.max_per_day == 1 and works({"max_per_day": 2}):
        out.append({"label": "Allow 2 matches a day per team", "changes": {"max_per_day": 2}})
    if spec.day_end < "20:00" and works({"day_end": "20:00"}):
        out.append({"label": "Play until 20:00", "changes": {"day_end": "20:00"}})
    return out


def solve(spec):
    matches = _matches(spec)
    if len(matches) > 150:
        raise SpecError(f"That is {len(matches)} matches; the limit is 150. Use groups or split by sport.")
    understood = [
        ["Window", f"{nice(spec.start_date)} to {nice(spec.end_date) if spec.end_date else 'no end date'}"],
        ["Playing hours", f"{spec.day_start} to {spec.day_end}"
         + (f", break {spec.break_start}-{spec.break_end}" if spec.break_start else "")],
        ["Days off", ", ".join(spec.days_off + spec.dates_off) or "none"],
        ["Rest / per day", f"{spec.rest_minutes} min rest, {spec.max_per_day} match(es) a day per team"],
    ]
    for ci, c in enumerate(spec.competitions):
        total = sum(1 for m in matches if m["comp"] == ci)
        understood.append([c.name, f"{c.format.replace('_', ' ')}, {len(c.teams)} teams, {total} matches, "
                                   f"{c.minutes} min, {', '.join(c.venues)}"])

    def fail(message, diagnostics, suggestions=()):
        return reply(False, message, diagnostics=diagnostics, suggestions=list(suggestions), understood=understood)

    reasons = _bounds(spec, matches) if spec.end_date else []
    if reasons:
        return fail("These fixtures don't fit the dates.", reasons, _suggestions(spec, matches))
    status, placed = _solve(spec, matches, 20)
    if status == "unknown":
        return fail("The solver ran out of time. This does not mean it's impossible.", [])
    if status == "infeasible":
        return fail("No fixture list satisfies all of these rules together.", [], _suggestions(spec, matches))
    problems = check_sports(spec, matches, placed)
    if problems:
        return fail("The result failed the independent check, so nothing is shown.", problems[:5])

    multi = len(spec.competitions) > 1
    rows, table = [], []
    for k, i in enumerate(sorted(placed, key=lambda i: placed[i])):
        m, (day, start, venue) = matches[i], placed[i]
        comp = spec.competitions[m["comp"]]
        title = f"{m['a']} vs {m['b']}"
        if "Round " not in m["stage"] or m["stage"].startswith("Round of"):
            title = f"{m['stage']}: {title}"
        if multi:
            title = f"{comp.name} - {title}"
        rows.append({"rowIndex": k, "title": title, "activityType": comp.name.lower() if multi else "match",
                     "scheduledStart": f"{day}T{to_hhmm(start)}:00", "durationMinutes": str(m["minutes"]),
                     "venue": venue, "description": f"{comp.name} · {m['stage']}",
                     "participantEmails": "", "requiredResources": ""})
        table.append([nice(day), to_hhmm(start), venue, title, m["stage"]])
    days = [p[0] for p in placed.values()]
    notes = []
    if any(m["from_groups"] for m in matches):
        notes.append("Knockout matches start the day after the group stage that feeds them.")
    return reply(True, "Fixtures generated.", understood=understood, rows=rows, notes=notes,
                 preview=[{"heading": f"{len(rows)} matches", "columns": ["Date", "Time", "Ground", "Match", "Stage"],
                           "rows": table}],
                 detectedScheduleType="Sports / Event Schedule", startDate=min(days), endDate=max(days))
