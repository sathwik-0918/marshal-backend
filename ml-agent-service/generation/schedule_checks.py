"""Independent checks of finished schedules. Imports no solver."""
import re
from collections import Counter, defaultdict
from datetime import date, timedelta

_WEEK = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _min(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def ancestors(matches, index, depth):
    level = {index}
    for _ in range(depth):
        level = {f for j in level for f in matches[j]["feeders"]}
    return level


def check_sports(spec, matches, placed):
    if len(placed) != len(matches):
        return ["A match is missing."]
    problems, venue_busy, team_busy, team_day = [], defaultdict(list), defaultdict(list), defaultdict(int)
    for i, m in enumerate(matches):
        day, start, venue = placed[i]
        end, d, label = start + m["minutes"], date.fromisoformat(day), f"{m['a']} vs {m['b']}"
        if day < spec.start_date or (spec.end_date and day > spec.end_date):
            problems.append(f"{label} is outside the window.")
        if _WEEK[d.weekday()] in spec.days_off or day in spec.dates_off:
            problems.append(f"{label} is on a day off.")
        if start < _min(spec.day_start) or end > _min(spec.day_end):
            problems.append(f"{label} is outside playing hours.")
        if spec.break_start and start < _min(spec.break_end) and end > _min(spec.break_start):
            problems.append(f"{label} runs into the break.")
        if venue not in m["venues"]:
            problems.append(f"{label} is at the wrong ground.")
        absolute = d.toordinal() * 1440 + start
        venue_busy[venue].append((absolute, absolute + m["minutes"] + spec.changeover_minutes))
        for team in m["teams"]:
            team_busy[(m["comp"], team)].append((absolute, absolute + m["minutes"] + spec.rest_minutes))
            team_day[(m["comp"], team, day)] += 1
        for f in m["feeders"]:
            f_day, f_start, _ = placed[f]
            ready = date.fromisoformat(f_day).toordinal() * 1440 + f_start + matches[f]["minutes"] + spec.rest_minutes
            if absolute < ready:
                problems.append(f"{label} starts before the match that feeds it.")
        strict = m["feeders"] if m["from_groups"] or spec.max_per_day == 1 else ancestors(matches, i, spec.max_per_day)
        if any(day <= placed[f][0] for f in strict):
            problems.append(f"{label} is too soon after earlier stages.")
    for name, groups in (("ground", venue_busy), ("team", team_busy)):
        for key, spans in groups.items():
            spans.sort()
            if any(b[0] < a[1] for a, b in zip(spans, spans[1:])):
                problems.append(f"Overlap for {name} {key}.")
    problems += [f"{t} plays too often on {d}." for (_, t, d), n in team_day.items() if n > spec.max_per_day]
    return problems + check_fixtures(spec, matches)


def check_fixtures(spec, matches):
    problems = []
    for ci, competition in enumerate(spec.competitions):
        mine = [m for m in matches if m["comp"] == ci]
        n = len(competition.teams)
        if "group" in competition.format:
            continue
        if "knockout" in competition.format:
            if len(mine) != n - 1:
                problems.append(f"{competition.name}: a knockout of {n} needs {n - 1} matches.")
        else:
            pairs = Counter(frozenset((m["a"], m["b"])) for m in mine)
            expected = 2 if "double" in competition.format else 1
            if len(pairs) != n * (n - 1) // 2 or set(pairs.values()) != {expected}:
                problems.append(f"{competition.name}: a pairing is missing or repeated.")
    return problems


def mentions(term, dish):
    return bool(re.search(rf"\b{re.escape(term.strip())}s?\b", dish, re.I))


def check_menu(spec, table):
    problems = []
    for meal in spec.meals:
        for day in spec.days:
            items = table.get((meal.name, day), [])
            rotating = [x for x in items if x not in meal.always]
            if (len(rotating) != meal.per_day or any(a not in items for a in meal.always)
                    or any(x not in meal.rotating for x in rotating)):
                problems.append(f"{meal.name} on {day} has the wrong items.")
    for rule in spec.rules:
        hits = [day for (meal, day), items in table.items() for x in items
                if mentions(rule.dish, x) and (not rule.meal or meal.casefold() == rule.meal.casefold())]
        broken = ((rule.kind == "only" and any(d not in rule.days for d in hits))
                  or (rule.kind == "on" and any(d not in hits for d in rule.days))
                  or (rule.kind == "max" and len(hits) > rule.count)
                  or (rule.kind == "min" and len(hits) < rule.count))
        if broken:
            problems.append(f"The rule for {rule.dish} is broken.")
    return problems


def check_calendar(spec, rows):
    def working(d):
        iso = d.isoformat()
        if _WEEK[d.weekday()] in spec.weekly_off:
            return False
        if spec.second_saturday_off and d.weekday() == 5 and 8 <= d.day <= 14:
            return False
        return not any(h.start <= iso <= h.end for h in spec.holidays)

    problems, previous_end = [], None
    for phase, begin, end, count in rows:
        if previous_end and begin <= previous_end:
            problems.append(f"{phase.name} overlaps the phase before it.")
        previous_end = end
        actual = sum(working(begin + timedelta(days=k)) for k in range((end - begin).days + 1))
        if actual != count:
            problems.append(f"{phase.name} has a wrong working-day count.")
        if phase.kind != "break":
            if not working(begin) or not working(end):
                problems.append(f"{phase.name} starts or ends on a day off.")
            if phase.unit == "days" and actual != phase.length:
                problems.append(f"{phase.name} is not {phase.length} working days.")
            if phase.unit == "weeks" and (end - begin).days >= 7 * phase.length:
                problems.append(f"{phase.name} is longer than {phase.length} weeks.")
    return problems


def check_blocks(blocks, gap=0, rest=0):
    """blocks: name, start, end, optional lane/people/after. Any time unit."""
    by_name = {b["name"]: b for b in blocks}
    problems = [f"{b['name']} starts before {a} ends" for b in blocks for a in b.get("after", [])
                if by_name[a]["end"] > b["start"]]
    groups = defaultdict(list)
    for b in blocks:
        if b.get("lane"):
            groups["lane", b["lane"], gap].append(b)
        for person in b.get("people", []):
            groups["person", person.casefold(), rest].append(b)
    for (_, who, space), items in groups.items():
        items.sort(key=lambda b: b["start"])
        problems += [f"{who}: {x['name']} overlaps {y['name']}"
                     for x, y in zip(items, items[1:]) if x["end"] + space > y["start"]]
    return problems
