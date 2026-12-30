"""Change a weekly timetable with as little disruption as possible (CP-SAT). No LLM here.
Every message returned from this file is shown to ordinary users, so keep the wording plain."""
import os
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import date

from ortools.sat.python import cp_model

from .common import WEEK, to_hhmm, to_min
from .people import split_people

BREAK = re.compile(r"\b(lunch|break|recess)\b", re.I)
HONORIFICS = {"mr": "m", "sir": "m", "mrs": "f", "ms": "f", "miss": "f", "smt": "f", "dr": "", "prof": ""}


def key(text):
    return re.sub(r"[\s.:_\-]+", " ", str(text or "")).strip().casefold()


def _clean(value):
    return "" if key(value) in {"", "undefined", "none", "n/a"} else str(value).strip()


def _time(value):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})", str(value or ""))
    return f"{int(m[1]):02d}:{m[2]}" if m else ""


def people(faculty):
    return split_people(faculty)


def identities(names):
    """'Mrs.aparna' and 'Mrs.M.Aparna' are one teacher; 'R.Kiran' and 'S.Kiran' are not."""
    groups = defaultdict(list)
    for name in set(names):
        words = [w for w in re.split(r"[\s.]+", name.casefold()) if w]
        gender = next((HONORIFICS[w] for w in words if HONORIFICS.get(w)), "")
        words = [w for w in words if w not in HONORIFICS]
        core = " ".join(w for w in words if len(w) > 1) or name.casefold()
        groups[core].append((name, "".join(w for w in words if len(w) == 1), gender))
    alias = {}
    for items in groups.values():
        same = len({i for _, i, _ in items if i}) <= 1 and len({g for _, _, g in items if g}) <= 1
        best = max((n for n, _, _ in items), key=lambda n: (len(n), n))
        for name, _, _ in items:
            alias[name] = best if same else name
    return alias


def rows_from(entries):
    rows = []
    for e in entries:
        meta = {}
        for line in e.get("metadata") or []:
            label, sep, value = str(line).partition(":")
            if sep:
                meta.setdefault(label.strip().lower(), value.strip())
        rows.append({"id": e["id"], "title": str(e.get("title") or "").strip(),
                     "day": str(e.get("weekday") or "").strip().title(),
                     "start": _time(e.get("startTime")), "end": _time(e.get("endTime")),
                     "venue": _clean(e.get("venue")), "faculty": _clean(meta.get("faculty")),
                     "section": _clean(meta.get("section")), "locked": meta.get("locked") == "yes"})
    alias = identities(p for r in rows for p in people(r["faculty"]))
    for r in rows:
        r["who"] = tuple(sorted({alias[p] for p in people(r["faculty"])}))
    return rows


def valid(r):
    return r["day"] in WEEK and r["start"] and r["end"] > r["start"]


def _sessions(rows):
    """One session = what moves together: a joint class across sections, or a multi-period lab."""
    usable = [r for r in rows if valid(r)]
    sections = sorted({r["section"] for r in usable if r["section"]}) or [""]
    grouped = {}
    for r in usable:
        joint = ((key(r["title"]), r["who"], r["day"], r["start"], r["end"], key(r["venue"]))
                 if r["who"] or r["venue"] else r["id"])
        s = grouped.setdefault(joint, {"rows": [], "title": r["title"], "faculty": r["faculty"], "who": r["who"],
                                       "room": r["venue"], "day": r["day"], "s": to_min(r["start"]),
                                       "e": to_min(r["end"]), "sections": set()})
        s["rows"].append(r)
        s["sections"].update([r["section"]] if r["section"] else sections)
    out = []
    for s in sorted(grouped.values(), key=lambda s: (WEEK.index(s["day"]), s["s"])):
        same = next((p for p in out if re.search(r"\blab", key(p["title"] + " " + p["room"])) and p["e"] == s["s"]
                     and all(p[f] == s[f] for f in ("title", "who", "room", "day", "sections"))), None)
        if same:
            same["e"] = s["e"]
            same["rows"] += s["rows"]
        else:
            out.append(s)
    usual = Counter(s["e"] - s["s"] for s in out).most_common(1)[0][0] if out else 50
    for s in out:
        s["fixed"] = (bool(BREAK.search(s["title"])) and not s["who"]) or any(r.get("locked") for r in s["rows"])
        s["lab"] = bool(re.search(r"\blab", key(s["title"] + " " + s["room"]))) or s["e"] - s["s"] >= 2 * usual
        s["orig"] = {f: s[f] for f in ("day", "s", "room", "faculty", "who", "title")}
    return out, sections, usual


def _teaching(sessions):
    spans, merged = defaultdict(list), defaultdict(list)
    for s in sessions:
        if not s["fixed"]:
            for section in s["sections"]:
                spans[section].append((s["s"], s["e"]))
    for section, items in spans.items():
        for a, z in sorted(items):
            if merged[section] and a <= merged[section][-1][1]:
                merged[section][-1][1] = max(merged[section][-1][1], z)
            else:
                merged[section].append([a, z])
    return merged


def _in_gap(spans, start, end):
    return any(a[1] < end and start < b[0] for a, b in zip(spans, spans[1:]))  # lunch or a break


def _resources(s, room, who):
    return ([("section", x) for x in s["sections"]] + [("teacher", p) for p in who]
            + ([("room", key(room))] if room else []))


def _banned(op, day, start, end):
    days, a, z = op["avoid_days"], op["avoid_from"], op["avoid_to"]
    if not (days or a or z):
        return False
    return (not days or day in days) and start < to_min(z or "23:59") and end > to_min(a or "00:00")


def _fits(op, day, start, end, room):
    return ((not op["to_days"] or day in op["to_days"])
            and (not op["to_start"] or start == to_min(op["to_start"]))
            and (not op["earliest"] or start >= to_min(op["earliest"]))
            and (not op["latest_end"] or end <= to_min(op["latest_end"]))
            and (not op["avoid_room"] or key(room) != key(op["avoid_room"]))
            and not _banned(op, day, start, end))


def _blocked(block, s, day, start, end, room):
    if not _in_year(s["sections"], block.get("year")):
        return False
    if block["subject"] and key(s["title"]) != key(block["subject"]):
        return False
    if block["faculty"] and block["faculty"] not in s["who"]:
        return False
    if block["section"] and block["section"] not in s["sections"]:
        return False
    if block["room"] and key(room) != key(block["room"]):
        return False
    if block["lab_only"] and not s["lab"]:
        return False
    return _banned(block, day, start, end)


def _matches(s, op, p=""):
    subject = op[p + "subject"]
    titles = {key(subject), key(subject) + " lab"} if op["lab_only"] else {key(subject)}
    return (not s["fixed"] and _in_year(s["sections"], op.get("year")) and (not subject or key(s["title"]) in titles)
            and (not op[p + "faculty"] or op[p + "faculty"] in s["who"])
            and (not op[p + "section"] or op[p + "section"] in s["sections"])
            and (not op[p + "room"] or key(s["room"]) == key(op[p + "room"]))
            and (not op[p + "day"] or s["day"] == op[p + "day"])
            and (not op[p + "start"] or s["s"] == to_min(op[p + "start"]))
            and (not op["lab_only"] or s["lab"]))


def _find(sessions, op, p=""):
    hit = [i for i, s in enumerate(sessions) if s["orig"] and _matches(s, op, p)]
    if not p and op["position"]:
        best = {}
        for i in sorted(hit, key=lambda i: sessions[i]["s"], reverse=op["position"] == "last"):
            for section in sessions[i]["sections"]:
                if not op["section"] or section == op["section"]:
                    best.setdefault((sessions[i]["day"], section), i)
        hit = sorted(set(best.values()))
    return hit


def _secs(s):
    return ", ".join(sorted(x for x in s["sections"] if x))


def _label(s):
    return f"{s['day']} {to_hhmm(s['s'])} \u00b7 {s['title']}" + (f" \u00b7 Section {_secs(s)}" if _secs(s) else "")


def _long(minutes):
    hours, rest = divmod(max(0, minutes), 60)
    return " ".join(x for x in (f"{hours} h" if hours else "", f"{rest} min" if rest or not hours else "") if x)


def _and(items):
    items = list(items)
    return ", ".join(items[:-1]) + " and " + items[-1] if len(items) > 1 else "".join(items)


def reply(status, message, **extra):
    return {"status": status, "message": message, "plans": [], "options": [], "reasons": [], "notes": [],
            "lines": [], **extra}


def _choice(ops, index, label, **patch):
    return {"label": label, "ops": ops[:index] + [{**ops[index], **patch}] + ops[index + 1:]}


def _ask(ops, index, sessions, hit, p="", allow_all=True):
    op = ops[index]
    sections = sorted({x for i in hit for x in sessions[i]["sections"] if x})
    days = [d for d in WEEK if any(sessions[i]["day"] == d for i in hit)]
    if not op[p + "section"] and len(sections) > 1 and any(len(sessions[i]["sections"]) == 1 for i in hit):
        message = "Which section do you mean?"
        options = [_choice(ops, index, f"Section {x}", **{p + "section": x}) for x in sections]
    elif len(hit) > 8 and len(days) > 1:
        message = "Which day do you mean?"
        options = [_choice(ops, index, d, **{p + "day": d}) for d in days]
    else:
        message = "I found more than one class like that. Which one do you mean?"
        options = []
        for i in hit[:10]:
            s = sessions[i]
            patch = {p + "subject": s["title"], p + "day": s["day"], p + "start": to_hhmm(s["s"]),
                     p + "section": sorted(s["sections"])[0], p + "room": s["room"]}
            if not p:
                patch["picked"] = True
            options.append(_choice(ops, index, _label(s), **patch))
    if allow_all:
        options.append(_choice(ops, index, f"All of them ({len(hit)} classes)", every_match=True))
    return reply("ask", message, options=options)


def _pairs(ops, index, sessions):
    """Which classes trade places. Returns (pairs, None) or (None, a reply to show)."""
    op = ops[index]
    if not any(op["other_" + f] for f in ("subject", "faculty", "day", "start", "room", "section")):
        return None, reply("ask", "Which second class should it swap with? Tell me its day and time, or its subject.")
    first = _find(sessions, op)
    second = _find(sessions, {**op, "other_section": op["other_section"] or op["section"]}, "other_")
    if not first or not second:
        return None, reply("impossible", "I couldn't find both of the classes you want to swap.")
    second = [j for j in second if j not in first]
    if not second:
        return None, reply("no_change", "Both descriptions point to the same class, so there is nothing to swap.")
    sections = sorted({x for i in first + second for x in sessions[i]["sections"]})
    if not op["section"] and len(sections) > 1 and not op["every_match"]:
        options = [_choice(ops, index, f"Section {x}", section=x, other_section=x) for x in sections]
        options.append(_choice(ops, index, "All sections", every_match=True))
        return None, reply("ask", "Should I swap these for one section or for all of them?", options=options)
    pairs = []
    for section in ([op["section"]] if op["section"] else sections):
        a = [i for i in first if section in sessions[i]["sections"]]
        b = [i for i in second if section in sessions[i]["sections"]]
        if len(a) > 1:
            return None, _ask(ops, index, sessions, a, "", False)
        if len(b) > 1:
            return None, _ask(ops, index, sessions, b, "other_", False)
        if a and b and (a[0], b[0]) not in pairs:
            pairs.append((a[0], b[0]))
    if not pairs:
        return None, reply("impossible", "Those two classes belong to different sections, so they can't be swapped.")
    return pairs, None


def _snap(r):
    return {f: r[f] for f in ("day", "start", "end", "venue", "faculty", "title")}


def _clashes(rows):
    found, by_day = set(), defaultdict(list)
    for r in rows:
        if valid(r):
            by_day[r["day"]].append(r)
    for timed in by_day.values():
        for n, a in enumerate(timed):
            for b in timed[n + 1:]:
                if not (a["start"] < b["end"] and b["start"] < a["end"]):
                    continue
                if (a["section"] != b["section"] and (a["who"] or a["venue"])
                        and all(key(a[f]) == key(b[f]) for f in ("title", "start", "end", "venue"))
                        and a["who"] == b["who"]):
                    continue  # one joint class
                if a["section"] == b["section"] or not a["section"] or not b["section"]:
                    found.add(("section", a["id"], b["id"]))
                if set(a["who"]) & set(b["who"]):
                    found.add(("teacher", a["id"], b["id"]))
                if a["venue"] and key(a["venue"]) == key(b["venue"]):
                    found.add(("room", a["id"], b["id"]))
    return found


def _apply(rows, changes, alias):
    by_id = {c["id"]: c for c in changes if c["id"]}

    def who(faculty):
        return tuple(sorted({alias.get(p, p) for p in people(faculty)}))

    out = []
    for r in rows:
        c = by_id.get(r["id"])
        if not c:
            out.append(r)
        elif c["to"]:
            out.append({**r, **c["to"], "who": who(c["to"]["faculty"])})
    return out + [{"id": f"new-{n}", "section": c["section"], **c["to"], "who": who(c["to"]["faculty"])}
                  for n, c in enumerate(changes) if not c["id"]]


def _free_block(ops, sessions, rows):
    """A block that nothing currently breaks: say so, with something useful."""
    for block in ops:
        if any(_blocked(block, s, s["day"], s["s"], s["e"], s["room"]) for s in sessions if not s["fixed"]):
            return None
    block = ops[0]
    who = (block["faculty"] or block["room"] or block["subject"]
           or (f"Section {block['section']}" if block["section"] else "")
           or (f"Year {block['year']}" if block.get("year") else ""))
    when = f" on {_and(block['avoid_days'])}" if block["avoid_days"] else " at that time"
    message = f"{who or 'The timetable'} has no classes{when}, so nothing needs to change."
    if block["faculty"]:
        days = [d for d in WEEK if any(s["day"] == d and block["faculty"] in s["who"] for s in sessions)]
        if days:
            message += f" Their classes are on {_and(days)}."
    return reply("no_change", message)


def _year(section):
    return section[0] if re.match(r"\d-", section or "") else ""


def _in_year(sections, year):
    return not year or any(_year(x) == year for x in sections)


TEACHER_FIELDS = ("faculty", "other_faculty", "new_faculty")


def one_teacher(rows, ops):
    """One spelling per teacher across every year, including the spelling the request used.
    Without this, a one-day absence can miss a teacher written differently on that day."""
    asked = [o[f] for o in ops for f in TEACHER_FIELDS if o.get(f)]
    same = identities([p for r in rows for p in people(r["faculty"])] + asked)
    for r in rows:
        r["who"] = tuple(sorted({same[p] for p in people(r["faculty"])}))
    return same, [{**o, **{f: same[o[f]] for f in TEACHER_FIELDS if o.get(f)}} for o in ops]


BUDGET_SECONDS = float(os.getenv("CHANGE_BUDGET_SECONDS") or 30)  # solving time for one request
QUIET_SECONDS = 4.0  # stop once the best answer has not improved for this long


def _solve(solver, model, deadline):
    solver.parameters.max_time_in_seconds = max(3.0, min(20.0, deadline - time.monotonic()))
    solver.fixed_limit = True  # this request has its own budget: SOLVER_TIME_SCALE must not stretch it

    class Watch(cp_model.CpSolverSolutionCallback):
        timer = None

        def on_solution_callback(self):
            if self.timer:
                self.timer.cancel()
            self.timer = threading.Timer(QUIET_SECONDS, solver.stop_search)
            self.timer.daemon = True
            self.timer.start()

    watch = Watch()
    try:
        return solver.solve(model, watch)
    finally:
        if watch.timer:
            watch.timer.cancel()


def plan(entries, ops, outside=()):
    """First moves only classes near the request, then the whole year, then other years."""
    deadline = time.monotonic() + BUDGET_SECONDS
    tried = {"on": True, "near": True, "deadline": deadline}
    result = _plan(entries, ops, outside, tried)
    # Running out of time does not prove that more classes have to move.
    if tried.get("narrowed") and not tried.get("timed_out") and result["status"] in ("impossible", "no_change"):
        tried = {"on": True, "deadline": deadline}
        result = _plan(entries, ops, outside, tried)
    if tried.get("used") and not tried.get("timed_out") and result["status"] in ("impossible", "no_change"):
        result = _plan(entries, ops, outside, {"on": False, "deadline": deadline})
    return result


def _plan(entries, ops, outside, freeze):
    rows = rows_from(entries)
    alias = identities([p for r in rows for p in people(r["faculty"])]
                       + [p for b in outside for p in people(b.get("faculty"))]
                       + [o[f] for o in ops for f in TEACHER_FIELDS if o.get(f)])
    same_person, ops = one_teacher(rows, ops)
    away = [(b["day"], to_min(b["start"]), to_min(b["end"]), {alias.get(p, p) for p in people(b.get("faculty"))},
             key(_clean(b.get("venue"))), b.get("dept") or "another department") for b in outside]
    outside_why = []

    def free_outside(s, day, start, room):
        """Is this teacher and room free of the other departments at this time?"""
        old = s["orig"]
        if old and (day, start) == (old["day"], old["s"]) and key(room) == key(old["room"]) and s["who"] == old["who"]:
            return True  # where it already is
        mine = {alias.get(p, p) for p in s["who"]}
        for d, a, z, names, theirs, dept in away:
            if d == day and start < z and a < start + s["e"] - s["s"] and (mine & names or (room and key(room) == theirs)):
                what = f"{_and(sorted(mine & names))} is teaching" if mine & names else f"{room} is in use"
                outside_why.append(f"{day} {to_hhmm(start)}: {what} in {dept} then.")
                return False
        return True

    sessions, sections, usual = _sessions(rows)
    if not sessions:
        return reply("impossible", "This timetable has no classes with a day, start time and end time yet.")
    rules, removed, targets, blocks, added, same_day = defaultdict(list), set(), set(), [], [], set()
    expect = {}
    day_rules = []
    requested = set()

    for index, op in enumerate(ops):
        kind = op["kind"]
        requested.update(op["to_days"])
        if kind == "block" and op["drop"]:
            gone = {i for i, s in enumerate(sessions)
                    if s["orig"] and not s["fixed"] and (not op["section"] or s["sections"] <= {op["section"]})
                    and (not op.get("year") or all(_year(x) == op["year"] for x in s["sections"]))
                    and _blocked(op, s, s["day"], s["s"], s["e"], s["room"])}
            removed |= gone
            targets |= gone
        elif kind == "block":
            if not (op["avoid_days"] or op["avoid_from"] or op["avoid_to"]):
                return reply("ask", "Which day or what time should be kept free?")
            blocks.append(op)
        elif kind == "add":
            title = op["new_subject"] or op["subject"]
            if not title:
                return reply("ask", "Which subject should I add?")
            choices = [x for x in sections if _in_year([x], op.get("year"))] or sections
            if not op["section"] and len(choices) > 1:
                return reply("ask", "Which section is this new class for?",
                             options=[_choice(ops, index, f"Section {x}", section=x) for x in choices])
            section = op["section"] or choices[0]
            if any(r.get("locked") and r["section"] == section for r in rows):
                return reply("impossible", f"Section {section} belongs to a year you can't change here.")
            same = [s for s in sessions if key(s["title"]) == key(title)]
            like = next((s for s in same if section in s["sections"]), same[0] if same else None)
            minutes = op["minutes"] or (like["e"] - like["s"] if like else usual)
            faculty = op["new_faculty"] or op["faculty"] or (like["faculty"] if like else "")
            for _ in range(max(1, min(op["count"], 10))):
                i = len(sessions)
                sessions.append({"rows": [], "title": title, "sections": {section}, "day": "", "s": 0, "e": minutes,
                                 "faculty": faculty, "who": tuple(same_person.get(p, p) for p in people(faculty)),
                                 "room": op["new_room"] or op["room"] or (like["room"] if like else ""),
                                 "fixed": False, "lab": bool(like and like["lab"]), "orig": None})
                rules[i].append(lambda d, t, e, r, op=op: _fits(op, d, t, e, r))
                added.append(i)
                targets.add(i)
        elif kind == "swap":
            pairs, answer_now = _pairs(ops, index, sessions)
            if answer_now:
                return answer_now
            for a, b in pairs:
                targets.update({a, b})
                for one, two in ((a, b), (b, a)):
                    spot = (sessions[two]["day"], sessions[two]["s"])
                    rules[one].append(lambda d, t, e, r, spot=spot: (d, t) == spot)
        elif kind in {"separate", "limit"}:
            def members(subject, section):
                return [i for i, s in enumerate(sessions) if s["orig"] and not s["fixed"]
                        and (not subject or key(s["title"]) == key(subject))
                        and (not section or section in s["sections"]) and _in_year(s["sections"], op.get("year"))
                        and (not op["faculty"] or op["faculty"] in s["who"])]
            scope = [op["section"]] if op["section"] else (
                [""] if op["faculty"] else [x for x in sections if _in_year([x], op.get("year"))])
            groups = [(members(op["subject"], x), members(op["other_subject"], x) if kind == "separate" else [])
                      for x in scope]
            if kind == "separate" and not (op["subject"] and op["other_subject"] and any(a and b for a, b in groups)):
                return reply("ask", "Which two subjects should be on different days?")
            day_rules.append((kind, max(1, op["count"]), groups))
            targets.update(i for a, b in groups for i in a + b)
        elif kind in {"move", "cancel", "change"}:
            hit = _find(sessions, op)
            if not hit:
                return reply("impossible", "I couldn't find a class like that in this timetable.")
            if len(hit) > 1 and not op["every_match"] and not op["picked"]:
                return _ask(ops, index, sessions, hit)
            targets.update(hit)
            if kind == "cancel":
                removed.update(hit)
                continue
            if kind == "change" and not (op["new_room"] or op["new_faculty"] or op["new_subject"]):
                return reply("ask", "What should change: the teacher, the room or the subject?")
            timed = op["to_start"] or op["earliest"] or op["latest_end"]
            free = not (timed or op["to_days"] or op["avoid_days"] or op["avoid_from"] or op["avoid_to"]
                        or op["avoid_room"] or op["new_room"])
            for i in hit:
                s = sessions[i]
                expect.setdefault(i, {}).update({f: op[k] for f, k in (
                    ("venue", "new_room"), ("faculty", "new_faculty"), ("title", "new_subject")) if op[k]})
                s["room"] = op["new_room"] or s["room"]
                s["title"] = op["new_subject"] or s["title"]
                if op["new_faculty"]:
                    s["faculty"] = op["new_faculty"]
                    s["who"] = tuple(sorted({same_person.get(p, p) for p in people(op["new_faculty"])}))
                if kind != "move":
                    continue
                rules[i].append(lambda d, t, e, r, op=op: _fits(op, d, t, e, r))
                if timed and not op["to_days"] and not op["avoid_days"]:  # "after lunch" means the same day
                    same_day.add(index)
                    rules[i].append(lambda d, t, e, r, home=s["day"]: d == home)
                if free:
                    rules[i].append(lambda d, t, e, r, old=(s["day"], s["s"]): (d, t) != old)
        else:
            return reply("ask", "I'm not sure what to change. Tell me which class, teacher or room, and what should happen.")

    def hit_by_block(s):
        return any(_blocked(b, s, s["day"], s["s"], s["e"], s["room"]) for b in blocks)

    # Classes of years this person may not edit that the request touches: they stay, and we say so.
    held = [s for s in sessions if any(r.get("locked") for r in s["rows"]) and hit_by_block(s)]
    direct = set(targets) | {i for i, s in enumerate(sessions) if s["orig"] and not s["fixed"] and hit_by_block(s)}
    held_note = ""
    if held:
        where = _and(sorted({f"Section {_secs(s)}" for s in held if _secs(s)})) or "some classes"
        held_note = (f"{where} is also affected but can't be changed here, so it stays as it is. "
                     "Ask the coordinator of that year to change it.")
        if not direct and all(o["kind"] == "block" for o in ops):
            return reply("impossible", held_note)

    asked_years = {_year(x) for i in direct for x in sessions[i]["sections"]}
    asked_years |= {o.get("year") or _year(o["section"]) for o in ops} - {""}

    def apart(i):
        return bool(asked_years) and not {_year(x) for x in sessions[i]["sections"]} & asked_years

    # An absent teacher: say which years are covered, and where else they are booked.
    cover, elsewhere = "", []
    for o in ops:
        if o["kind"] != "block" or not o["faculty"]:
            continue
        name = o["faculty"]
        years = sorted({_year(x) for s in sessions if s["orig"] and not s["fixed"]
                        and _blocked(o, s, s["day"], s["s"], s["e"], s["room"]) for x in s["sections"]} - {""})
        if len(years) > 1:
            cover += f"This covers {name}'s classes in Years {_and(years)}. "
        depts = sorted({dept for day, a, z, names, _, dept in away
                        if alias.get(name, name) in names and _banned(o, day, a, z)})
        if depts:
            elsewhere.append(f"{name} also teaches in {_and(depts)} at that time. This change doesn't cover "
                             "those classes, so please tell them too.")

    if blocks and len(blocks) == len(ops) and not held:
        nothing = _free_block(blocks, sessions, rows)
        if nothing:
            nothing["notes"] = elsewhere
            return nothing

    used = {s["day"] for s in sessions if s["orig"]}
    days = [d for d in WEEK if d in used | requested]
    teaching = _teaching([s for s in sessions if s["orig"]])
    starts = {s["s"] for s in sessions if s["orig"]}
    year_starts = defaultdict(set)
    for s in sessions:
        if s["orig"]:
            for section in s["sections"]:
                year_starts[_year(section)].add(s["s"])
    ends = {s["e"] for s in sessions if s["orig"]}
    wanted = [to_min(o["to_start"]) for o in ops if o["to_start"]]
    ends.update(t + sessions[i]["e"] - sessions[i]["s"] for t in wanted for i in targets)

    other_days = []
    for index in same_day:
        other_days.append(_choice(ops, index, "Try other days too", to_days=sorted(used, key=WEEK.index)))

    # Minimal perturbation (Muller, Rudova and Bartak, PATAT 2004): classes that share no
    # section, teacher or room with the affected ones stay put, so the search is far smaller.
    core = direct | set(added)
    core_sections = {x for i in core for x in sessions[i]["sections"]}
    core_people = {p for i in core for p in sessions[i]["who"]}
    core_rooms = {key(sessions[i]["room"]) for i in core if sessions[i]["room"]}

    def near(s):
        return bool(s["sections"] & core_sections or core_people & set(s["who"])
                    or (s["room"] and key(s["room"]) in core_rooms))

    cands = {}
    for i, s in enumerate(sessions):
        if i in removed:
            continue
        length = s["e"] - s["s"]
        if s["fixed"]:
            cands[i] = [(s["day"], s["s"], s["room"])]
            continue
        if freeze["on"] and s["orig"] and i not in direct and apart(i):
            # Another year: keep it exactly where it is, so it never enters the search.
            cands[i], freeze["used"] = [(s["orig"]["day"], s["orig"]["s"], s["room"])], True
            continue
        if freeze.get("near") and core and s["orig"] and i not in core and not near(s):
            cands[i], freeze["narrowed"] = [(s["orig"]["day"], s["orig"]["s"], s["room"])], True
            continue
        spots = {(d, t) for d in days for t in starts if t + length in ends
                 and all(t in year_starts[_year(x)] and any(a <= t and t + length <= z for a, z in teaching[x])
                         for x in s["sections"])}
        if i in targets:  # an exact time you ask for may be outside usual hours, never over lunch
            spots |= {(d, t) for d in days for t in wanted
                      if not any(_in_gap(teaching[x], t, t + length) for x in s["sections"])}
        if s["orig"]:
            spots.add((s["orig"]["day"], s["orig"]["s"]))
        rooms = [s["room"]]
        shut = {key(b["room"]) for b in blocks if b["room"]} | {key(o["avoid_room"]) for o in ops if o["avoid_room"]}
        if key(s["room"]) in shut:
            rooms += sorted({o["orig"]["room"] for o in sessions
                             if o["orig"] and o["lab"] == s["lab"] and o["orig"]["room"]} - {s["room"]})
        cands[i] = [(d, t, r) for d, t in sorted(spots, key=lambda p: (WEEK.index(p[0]), p[1])) for r in rooms
                    if all(rule(d, t, t + length, r) for rule in rules[i])
                    and not any(_blocked(b, s, d, t, t + length, r) for b in blocks)
                    and free_outside(s, d, t, r)]
        if not cands[i]:
            low = next((o["to_start"] or o["earliest"] for o in ops if o["to_start"] or o["earliest"]), "")
            high = next((o["latest_end"] for o in ops if o["latest_end"]), "")
            longest = max((min(z, to_min(high or "23:59")) - max(a, to_min(low or "00:00"))
                           for x in s["sections"] for a, z in teaching[x]), default=0)
            too_long = bool(low or high) and longest < length
            if too_long:
                limit = " and ".join(x for x in (f"from {low}" if low else "", f"before {high}" if high else "") if x)
                why = f"{s['title']} lasts {_long(length)}, but there is only {_long(longest)} of class time {limit}."
            elif any(o["kind"] == "swap" for o in ops):
                why = f"{s['title']} ({_long(length)}) does not fit into the other class's time."
            else:
                why = f"Every time that could hold {s['title']} ({_long(length)}) is ruled out by what you asked."
            return reply("impossible", "That isn't possible.", reasons=[why, *dict.fromkeys(outside_why)][:5],
                         options=[] if too_long else other_days)

    model = cp_model.CpModel()
    x = {(i, c): model.new_bool_var(f"x{i}_{n}") for i, cs in cands.items() for n, c in enumerate(cs)}
    edges = sorted(starts | ends | set(wanted))
    cells, load = defaultdict(list), Counter()
    for s in sessions:
        if s["orig"]:
            old = s["orig"]
            for res in _resources(s, old["room"], old["who"]):
                load.update((res, old["day"], a) for a, b in zip(edges, edges[1:]) if old["s"] <= a and b <= s["e"])
    cost, differs = [], {}
    placed = Counter((o["day"], key(o["title"]), x) for j, o in enumerate(sessions)
                     if o["orig"] and j not in removed for x in o["sections"])
    for i, cs in cands.items():
        s = sessions[i]
        length = s["e"] - s["s"]
        model.add_exactly_one([x[i, c] for c in cs])
        for c in cs:
            day, t, room = c
            old = s["orig"]
            stays = bool(old) and (day, t) == (old["day"], old["s"]) and key(room) == key(old["room"]) and s["who"] == old["who"]
            differs[i, c] = not old or (day, t) != (old["day"], old["s"]) or key(room) != key(s["room"])
            for res in _resources(s, room, s["who"]):
                for a, b in zip(edges, edges[1:]):
                    if t <= a and b <= t + length:
                        cells[res, day, a].append((x[i, c], stays))
            mine = int(bool(old) and s["day"] == day)
            twice = any(placed[day, key(s["title"]), x] > mine for x in s["sections"])
            if not old:
                cost.append((t // 10 + 500 * twice) * x[i, c])
            elif differs[i, c]:
                weight = (1000 if i in targets else 1500) + 300 * (day != old["day"]) + abs(t - old["s"]) // 10
                if i not in direct and apart(i):
                    weight += 1_000_000  # another year moves only when nothing else works
                cost.append((weight + 200 * (key(room) != key(s["room"])) + 500 * twice) * x[i, c])
    for cell, items in cells.items():
        if load[cell] >= 2:  # already double-booked before this request: just don't add to it
            model.add(sum(v for v, stays in items if not stays) == 0)
        else:
            model.add_at_most_one([v for v, _ in items])
    if len(added) <= len(days) and not any(o["kind"] == "add" and o["to_days"] for o in ops):
        for day in days:
            model.add(sum(x[i, c] for i in added for c in cands[i] if c[0] == day) <= 1)
    def on_day(i, day):
        return [x[i, c] for c in cands[i] if c[0] == day] if i in cands else []

    for kind, count, groups in day_rules:
        for a, b in groups:
            for day in days:
                if kind == "limit":
                    picks = [v for i in a for v in on_day(i, day)]
                    if len(picks) > count:
                        model.add(sum(picks) <= count)
                    continue
                for i in a:
                    for j in b:
                        first, second = on_day(i, day), on_day(j, day)
                        if i != j and first and second:
                            model.add(sum(first) + sum(second) <= 1)

    model.minimize(sum(cost))
    for k, v in x.items():
        model.add_hint(v, int(not differs[k]))  # start the search from today's timetable

    solver = cp_model.CpSolver()
    solver.parameters.num_workers = int(os.getenv("SOLVER_WORKERS") or min(8, os.cpu_count() or 4))
    before, plans, seen = _clashes(rows), [], []
    for attempt in range(3):
        # Extra alternatives are a bonus: skip them when the first answer was slow.
        if attempt and time.monotonic() > freeze["deadline"] - BUDGET_SECONDS / 2:
            break
        status = _solve(solver, model, freeze["deadline"])
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            if attempt == 0 and status != cp_model.INFEASIBLE:
                freeze["timed_out"] = True
                return reply("impossible", "I couldn't finish working this out in time. Try changing fewer classes at once.")
            break
        chosen = {i: c for (i, c), v in x.items() if solver.value(v)}
        changes, items = [], []
        for i, s in enumerate(sessions):
            why = "you asked" if i in direct else "moved to make room"
            base = {"title": s["title"], "section": _secs(s), "why": why}
            if i in removed:
                changes += [{"id": r["id"], "section": r["section"], "from": _snap(r), "to": None} for r in s["rows"]]
                items.append({**base, "kind": "removed", "from": f"{s['day']} {to_hhmm(s['s'])}", "to": ""})
                continue
            day, t, room = chosen[i]
            end = t + s["e"] - s["s"]
            if not s["orig"]:
                changes += [{"id": None, "section": section, "from": None,
                             "to": {"day": day, "start": to_hhmm(t), "end": to_hhmm(end), "venue": room,
                                    "faculty": s["faculty"], "title": s["title"]}} for section in s["sections"]]
                items.append({**base, "kind": "added", "from": "", "to": f"{day} {to_hhmm(t)}"})
                continue
            old = s["orig"]
            mine = []
            for r in s["rows"]:
                offset = to_min(r["start"]) - old["s"]
                length = to_min(r["end"]) - to_min(r["start"])
                new = {"day": day, "start": to_hhmm(t + offset), "end": to_hhmm(t + offset + length),
                       "venue": room if key(room) != key(old["room"]) else r["venue"],
                       "faculty": s["faculty"] if s["faculty"] != old["faculty"] else r["faculty"],
                       "title": s["title"] if s["title"] != old["title"] else r["title"]}
                if new != _snap(r):
                    mine.append({"id": r["id"], "section": r["section"], "from": _snap(r), "to": new})
            if not mine:
                continue
            changes += mine
            detail = [f"{label}: {a or 'none'} \u2192 {b}" for label, a, b in (
                ("Teacher", old["faculty"], s["faculty"]), ("Room", old["room"], room),
                ("Subject", old["title"], s["title"])) if a != b]
            moved = (day, t) != (old["day"], old["s"])
            items.append({**base, "kind": "moved" if moved else "updated", "detail": detail,
                          "from": f"{old['day']} {to_hhmm(old['s'])}", "to": f"{day} {to_hhmm(t)}"})
        if not changes:
            break

        # Independent check of the finished timetable, not of the solver's variables.
        after = _apply(rows, changes, same_person)
        by_id = {r["id"]: r for r in after}
        lab_ids = {r["id"] for s in sessions if s["lab"] for r in s["rows"]}
        broken = bool(_clashes(after) - before)
        broken = broken or any(r["id"] in by_id for i in removed for r in sessions[i]["rows"])
        broken = broken or any(key(by_id[r["id"]][f]) != key(v)
                               for i, want in expect.items() if i not in removed
                               for r in sessions[i]["rows"] for f, v in want.items())
        broken = broken or sum(not c["id"] for c in changes) != sum(len(sessions[i]["sections"]) for i in added)
        broken = broken or any(
            _in_gap(teaching.get(c["section"], []), to_min(c["to"]["start"]), to_min(c["to"]["end"]))
            for c in changes if c["to"] and (not c["from"] or c["to"]["start"] != c["from"]["start"]))
        for i in targets - removed:
            final = [by_id[r["id"]] for r in sessions[i]["rows"] if r["id"] in by_id]
            if final:
                start = min(to_min(r["start"]) for r in final)
                end = max(to_min(r["end"]) for r in final)
                broken = broken or not all(rule(final[0]["day"], start, end, final[0]["venue"]) for rule in rules[i])
        broken = broken or any(
            _blocked(b, {**r, "sections": {r["section"]}, "lab": r["id"] in lab_ids}, r["day"],
                     to_min(r["start"]), to_min(r["end"]), r["venue"])
            for b in blocks for r in after
            if valid(r) and not r.get("locked") and not (BREAK.search(r["title"]) and not r["who"]))
        where = lambda i: next((by_id[r["id"]]["day"] for r in sessions[i]["rows"] if r["id"] in by_id), None)
        for kind, count, groups in day_rules:
            for a, b in groups:
                if kind == "limit":
                    broken = broken or any(n > count for d, n in Counter(map(where, a)).items() if d)
                else:
                    broken = broken or bool({where(i) for i in a} & ({where(j) for j in b} - {None}))
        if broken:
            return reply("impossible", "I couldn't build a timetable that passes the safety check, so nothing was changed.")

        items.sort(key=lambda item: item["why"] != "you asked")
        if items not in seen:
            seen.append(items)
            others = {_year(c["section"]) for c in changes} - asked_years - {""} if asked_years else set()
            plans.append({"changes": changes, "items": items, "other_years": sorted(others),
                          "moved_others": sum(item["why"] != "you asked" for item in items)})
        moved = [x[i, c] for i, c in chosen.items() if differs[i, c]]
        if not moved:
            break
        model.add(sum(moved) <= len(moved) - 1)  # ask for a genuinely different option

    notes = ([held_note] if held_note else []) + elsewhere
    if before:
        notes.append(f"Your current timetable already has {len(before)} double-booking(s), for example one teacher "
                     "in two places at once. This change does not add any.")
    if plans:
        return reply("ready", cover + "Here is what would change. Nothing is saved until you press Apply.",
                     plans=plans, notes=notes)
    if status != cp_model.INFEASIBLE:
        return reply("no_change", "Your timetable is already like that, so nothing needs to change.", notes=notes)

    reasons = []
    limit = sorted({d for o in ops for d in o["to_days"]}, key=WEEK.index)
    if limit:
        for section in sections:
            space = sum(z - a for a, z in teaching[section]) * len(limit)
            need = sum(s["e"] - s["s"] for i, s in enumerate(sessions)
                       if i in cands and section in s["sections"] and not s["fixed"]
                       and all(c[0] in limit for c in cands[i]))
            if need > space:
                name = f" for Section {section}" if section else ""
                reasons.append(f"{_and(limit)} has only {_long(space)} of class time{name}, "
                               f"but this would need {_long(need)}.")
    for i in targets - removed:
        s = sessions[i]
        for day, t, room in cands[i][:4]:
            mine = set(_resources(s, room, s["who"]))
            for j, o in enumerate(sessions):
                if j != i and j not in removed and o["orig"] and o["day"] == day and t < o["e"] and o["s"] < t + s["e"] - s["s"]:
                    shared = sorted(mine & set(_resources(o, o["room"], o["who"])))
                    if shared:
                        kind, name = shared[0]
                        busy = {"section": "that section", "teacher": name, "room": "that room"}[kind]
                        reasons.append(f"{day} {to_hhmm(t)}: {busy} already has {o['title']}.")
                        break
    reasons += list(dict.fromkeys(outside_why))[:2]
    full = [x for x in sections
            if x in teaching and sum(z - a for a, z in teaching[x]) * len(used)
            - sum(s["e"] - s["s"] for s in sessions if s["orig"] and not s["fixed"] and x in s["sections"]) < usual]
    if full:
        who = f"Section {_and(full)}" if full[0] else "this class"
        reasons.insert(0, f"The week is completely full for {who}: there is no free period, "
                          "so classes can only trade places.")
    if blocks and len(ops) == 1:
        other_days = [_choice(ops, 0, "Remove those classes instead", drop=True)]
    if day_rules:
        reasons.append("There aren't enough days or free periods to follow that rule.")
    return reply("impossible", "That isn't possible, even after rearranging other classes.",
                 reasons=list(dict.fromkeys(reasons))[:6], notes=notes, options=other_days)


def explain(entries, ident):
    """Where one class sits and whether it could move, in everyday words."""
    sessions, _, _ = _sessions(rows_from(entries))
    mine = next((s for s in sessions if any(r["id"] == ident for r in s["rows"])), None)
    if not mine:
        return reply("impossible", "I couldn't find that class.")
    title, length = mine["title"], mine["e"] - mine["s"]
    when = f"{mine['day']}, {to_hhmm(mine['s'])} to {to_hhmm(mine['e'])}"
    if mine["fixed"]:
        return reply("answer", f"{title} ({when}) is a break, so no classes are placed there.")
    others = [s for s in sessions if s is not mine]

    def clash(day, start):
        near = [o for o in others if o["day"] == day and start < o["e"] and o["s"] < start + length]
        for o in near:
            shared = sorted(set(mine["who"]) & set(o["who"]))
            if shared:
                return f"{_and(shared)} is teaching {o['title']} then"
        for o in near:
            if mine["sections"] & o["sections"]:
                return f"the class already has {o['title']} then"
        for o in near:
            if mine["room"] and key(mine["room"]) == key(o["room"]):
                return f"{mine['room']} is being used for {o['title']} then"
        return ""

    lines = []
    here = clash(mine["day"], mine["s"])
    if here:
        lines.append(f"Warning: there is a clash, because {here}.")
    else:
        if mine["who"]:
            lines.append(f"{_and(mine['who'])} is not teaching anything else at this time.")
        lines.append(f"{'Section ' + _secs(mine) if _secs(mine) else 'The class'} has nothing else at this time.")
        if mine["room"]:
            lines.append(f"No other class needs {mine['room']} at this time.")
    twice = [to_hhmm(o["s"]) for o in others if o["day"] == mine["day"] and key(o["title"]) == key(title)
             and o["sections"] & mine["sections"]]
    lines.append(f"{title} also meets on {mine['day']} at {_and(twice)}." if twice
                 else f"It is the only {title} class on {mine['day']}.")

    teaching = _teaching(sessions)
    starts = sorted({s["s"] for s in sessions if not s["fixed"]})
    ends = {s["e"] for s in sessions if not s["fixed"]}
    free, blocked = [], []
    for day in [d for d in WEEK if any(s["day"] == d for s in sessions)]:
        for t in starts:
            inside = all(any(a <= t and t + length <= z for a, z in teaching[x]) for x in mine["sections"])
            if (day, t) == (mine["day"], mine["s"]) or t + length not in ends or not inside:
                continue
            why = clash(day, t)
            if why:
                blocked.append(f"Not {day} {to_hhmm(t)}: {why}.")
            else:
                free.append(f"{day} {to_hhmm(t)}")
    if free:
        more = f" and {len(free) - 4} more times" if len(free) > 4 else ""
        lines.append(f"It could move to {', '.join(free[:4])}{more} without disturbing other classes.")
    else:
        lines.append("There is no other free time for it, so moving it means another class has to trade places.")
        lines += blocked[:3]
    return reply("answer", f"{title} is on {when}.", lines=lines)


def _with_changes(entries, changes, day, n):
    """One day's classes after an earlier one-day change."""
    by_id = {e["id"]: e for e in entries}
    touched = {c["id"] for c in changes if c["id"]}
    out = [e for e in entries if e["id"] not in touched]
    for i, c in enumerate(changes):
        old = by_id.get(c["id"])
        if not c["to"] or (c["id"] and not old):
            continue
        meta = [m for m in (old or {}).get("metadata") or [] if not str(m).lower().startswith("faculty")]
        if not old and c["section"]:
            meta.append(f"section: {c['section']}")
        meta.append(f"faculty: {c['to']['faculty']}")
        out.append({"id": c["id"] or f"extra-{n}-{i}", "title": c["to"]["title"], "weekday": day,
                    "startTime": c["to"]["start"], "endTime": c["to"]["end"], "venue": c["to"]["venue"], "metadata": meta})
    return out


def _tag(entry, name):
    line = next((str(m) for m in entry.get("metadata") or [] if str(m).lower().startswith(f"{name}:")), "")
    return line.partition(":")[2].strip()


def _cover(todays, ops):
    """Temporary absence: a class with a second teacher still runs, so it need not move."""
    todays, covered = list(todays), {}
    blocks = [o for o in ops if o["kind"] == "block" and o["faculty"] and not o.get("drop")]
    for n, e in enumerate(todays):
        names = split_people(_tag(e, "faculty"))
        if len(names) < 2 or _tag(e, "locked") == "yes":
            continue
        start, end = to_min(e["startTime"]), to_min(e["endTime"])
        absent = [o["faculty"] for o in blocks
                  if start < (to_min(o["avoid_to"]) if o.get("avoid_to") else 24 * 60)
                  and (to_min(o["avoid_from"]) if o.get("avoid_from") else 0) < end]
        if not absent:
            continue
        alias = identities(names + absent)
        stay = [x for x in names if alias[x] not in {alias[a] for a in absent}]
        if not stay or len(stay) == len(names):  # nobody left to take it: it has to move
            continue
        covered[e["id"]] = (e, _tag(e, "faculty"))
        meta = [m for m in e.get("metadata") or [] if not str(m).lower().startswith("faculty:")]
        todays[n] = {**e, "metadata": [*meta, f"faculty: {', '.join(stay)}"]}
    return todays, covered


def _add_cover(result, covered, todays, ops, day):
    left = {e["id"]: _tag(e, "faculty") for e in todays}
    absent = [o["faculty"] for o in ops if o["kind"] == "block" and o["faculty"]]
    names = [x for value in left.values() for x in split_people(value)]
    alias = identities(names + absent)
    elsewhere = any(alias[x] == alias[a] for x in names for a in absent)
    if result["status"] != "ready" and (elsewhere and result["status"] != "no_change"):
        return  # their other classes could not be fitted: report that first
    plans = result["plans"] or [{"changes": [], "items": [], "other_years": [], "moved_others": 0}]
    for one in plans:
        for key, (e, before) in covered.items():
            moved = [c for c in one["changes"] if c["id"] == key]
            if moved:
                moved[0]["from"]["faculty"] = before
                continue
            snap = {"day": day, "start": to_hhmm(to_min(e["startTime"])), "end": to_hhmm(to_min(e["endTime"])),
                    "venue": e.get("venue") or "", "faculty": before, "title": e.get("title") or ""}
            section = _tag(e, "section")
            one["changes"].append({"id": key, "section": section, "from": snap, "to": {**snap, "faculty": left[key]}})
            when = f"{day} {snap['start']}"
            one["items"].append({"title": snap["title"], "section": section, "why": "you asked", "kind": "updated",
                                 "detail": [f"Teacher: {before} \u2192 {left[key]}"], "from": when, "to": when})
    who = ", ".join(sorted({left[k] for k in covered}))
    result.update(status="ready", plans=plans, options=[], reasons=[], message=(
        f"Classes with a second teacher stay at their time, taken by {who}. Please check they can take them alone. "
        + (result["message"] if result["status"] == "ready" else "Nothing is saved until you press Apply.")))


def plan_for_date(entries, ops, on, today, saved, outside=()):
    """Only that date's classes can be rearranged; the weekly timetable is not touched."""
    try:
        when = date.fromisoformat(on)
    except ValueError:
        return reply("ask", "Which date do you mean?")
    day = WEEK[when.weekday()]
    label = f"{day}, {when.day} {when:%B}"
    if on < today:
        return reply("impossible", f"{label} has already passed.")
    if any((o["to_days"] and o["to_days"] != [day]) or (o["kind"] == "move" and day in o["avoid_days"]) for o in ops):
        return reply("impossible", "For a one-day change I can only rearrange classes within that day. "
                                   "Moving a class to another date isn't possible yet.")
    todays = [e for e in entries if str(e.get("weekday") or "").title() == day]
    for n, earlier in enumerate(c for c in saved if c["date"] == on):
        todays = _with_changes(todays, earlier["changes"], day, n)
    if not todays:
        return reply("no_change", f"There are no classes on {label}, so nothing needs to change.")
    todays, covered = _cover(todays, ops)
    ops = [{**o, "day": "" if o["kind"] == "block" else day, "other_day": day if o["other_day"] else "",
            "to_days": [], "avoid_days": [day] if o["kind"] == "block" else []} for o in ops]
    result = plan(todays, ops, outside)
    if covered:
        _add_cover(result, covered, todays, ops, day)
    result["date"] = on
    result["reasons"] = [r.replace("The week is completely full", "That day is completely full") for r in result["reasons"]]
    if result["status"] == "impossible" and len(ops) == 1 and ops[0]["kind"] == "block" and not ops[0]["drop"]:
        result["message"] = f"Those classes can't be fitted elsewhere on {label}."
        result["options"] = [{"label": "Cancel them for that day", "ops": [{**ops[0], "drop": True}]}]
    return result


def answer(entries, op, outside=()):
    """Questions are answered from the timetable itself, so nothing can be made up."""
    rows = rows_from(entries)
    sessions, sections, usual = _sessions(rows)
    if op["kind"] == "show":
        hit = _find(sessions, op)
        if not hit:
            return reply("answer", "There are no classes matching that.")
        lines = [" \u00b7 ".join(x for x in (_label(sessions[i]), sessions[i]["faculty"], sessions[i]["room"]) if x)
                 for i in hit]
        more = f" Showing the first 60." if len(lines) > 60 else ""
        return reply("answer", f"I found {len(lines)} class(es).{more}", lines=lines[:60])

    section = op["section"] or (sections[0] if len(sections) == 1 and not (op["faculty"] or op["room"]) else "")
    if not (op["faculty"] or op["room"] or section or len(sections) == 1):
        return reply("ask", "Free time for whom? Name a teacher, a section or a room.")
    name = op["faculty"] or op["room"] or (f"Section {section}" if section else "The class")
    # Years can run on different timings, so list the periods of the years being asked about.
    asked = {_year(x) for s in sessions if (section and section in s["sections"])
             or (op["faculty"] and op["faculty"] in s["who"]) for x in s["sections"]}
    pool = [r for r in rows if valid(r) and (not asked or _year(r["section"]) in asked)]
    size = Counter(to_min(r["end"]) - to_min(r["start"]) for r in pool).most_common(1)[0][0] if pool else usual
    periods = sorted({(to_min(r["start"]), to_min(r["end"])) for r in pool
                      if to_min(r["end"]) - to_min(r["start"]) == size})
    alias = identities([p for s in sessions for p in s["who"]] + [p for b in outside for p in people(b.get("faculty"))])
    away = [b for b in outside
            if (op["faculty"] and alias.get(op["faculty"]) in {alias.get(p) for p in people(b.get("faculty"))})
            or (op["room"] and key(b.get("venue")) == key(op["room"]))]
    lines = []
    for day in [d for d in WEEK if any(s["day"] == d for s in sessions) and op["day"] in ("", d)]:
        busy = [s for s in sessions if s["day"] == day
                and (not op["faculty"] or op["faculty"] in s["who"])
                and (not op["room"] or key(s["room"]) == key(op["room"]))
                and (not section or section in s["sections"])]
        free = [f"{to_hhmm(a)}\u2013{to_hhmm(z)}" for a, z in periods if not any(s["s"] < z and a < s["e"] for s in busy)
                and not any(b["day"] == day and to_min(b["start"]) < z and a < to_min(b["end"]) for b in away)]
        lines.append(f"{day}: {', '.join(free) or 'no free period'}")
    return reply("answer", f"{name} is free at these times.", lines=lines)