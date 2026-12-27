"""Sits in front of the change engine: resolves "another room/teacher", and explains misses plainly."""
import re
from collections import Counter
from datetime import date as Date

from .change_engine import TEACHER_FIELDS, identities

DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
OTHER = r"(?:another|different|other|alternate|alternative|available|free)\s+(?:(?:available|free)\s+)?"
NOT_TIME = r"(?!\s*(?:period|slot|block|hour|session|time|day))"
ANY_ROOM = re.compile(rf"\b{OTHER}(?:class\s?room|room|laboratory|lab|venue|hall)s?\b{NOT_TIME}", re.I)
ANY_TEACHER = re.compile(rf"\b(?:{OTHER}(?:teacher|lecturer|faculty|professor|staff)|some(?:one|body) else|substitute)\b", re.I)
VAGUE = re.compile(r"\b(?:another|other|different|any|available|free|someone)\b", re.I)
YEAR_SAID = re.compile(r"\b(?:[1-4]\s*(?:st|nd|rd|th)?|first|second|third|fourth|final)[\s-]*year\b"
                      r"|\byear\s*[1-4]\b|\b[1-4]-[a-h]\b|\b(?:all|every|each) years?\b", re.I)


def year_question(text, rows):
    asked = re.search(r"\bsec(?:tion)?\s*-?\s*([a-h])\b", text, re.I)
    if not asked or YEAR_SAID.search(text):
        return None
    letter = asked[1].upper()
    years = sorted({s.split("-")[0] for r in rows for s in r["sections"] if s.endswith(f"-{letter}")})
    if len(years) < 2:
        return None
    return stop("ask", f"Section {letter} exists in years {', '.join(years)}. Which one? "
                       f"For example: 'year {years[0]} section {letter}'.")


def norm(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def person(name):
    return norm(re.sub(r"^\s*(?:mrs|mr|ms|dr|prof)\b\.?", "", str(name or ""), flags=re.I))


def tag(entry, name):
    for item in entry.get("metadata") or []:
        label_, _, value = str(item).partition(":")
        if label_.strip().lower() == name:
            return value.strip()
    return ""


def _clock(value):
    return str(value).zfill(5) if value else ""  # "9:00" must sort before "10:40"


def read(entries):
    return [{"title": e.get("title") or "", "day": e.get("weekday") or "",
             "start": _clock(e.get("startTime")), "end": _clock(e.get("endTime")), "room": e.get("venue") or "",
             "teachers": [t for t in re.split(r"\s*(?:,|&|/)\s*", tag(e, "faculty")) if t],
             "sections": [s.strip().upper() for s in tag(e, "section").split(",") if s.strip()],
             "locked": tag(e, "locked") == "yes"}
            for e in entries if e.get("weekday")]


def is_lab(title):
    return bool(re.search(r"\blab", title, re.I))


def same_subject(row, subject, lab_only):
    if lab_only:
        return is_lab(row["title"]) and norm(row["title"]).startswith(norm(subject).removesuffix("lab"))
    return norm(row["title"]) == norm(subject)


def minutes_long(row):
    (h1, m1), (h2, m2) = (map(int, t.split(":")[:2]) for t in (row["start"], row["end"]))
    return (h2 - h1) * 60 + m2 - m1


def slots(rows):
    order = sorted(rows, key=lambda r: (DAYS.index(r["day"]) if r["day"] in DAYS else 7, r["start"]))
    return ", ".join(dict.fromkeys(f"{r['day']} {r['start']}" for r in order))


def label(op):
    who = f"Section {op['section']}'s " if op.get("section") else "the "
    name = f"{op['subject']} class" if op.get("subject") else "class"
    return who + name + (f" on {op['day']}" if op.get("day") else "")


def stop(status, message):
    return {"status": status, "message": message, "plans": [], "options": [], "reasons": [], "notes": [], "lines": []}


def narrow(rows, op, side="", date=""):
    """Apply the filters one at a time, so we can say which one matched nothing."""
    get = lambda name: op.get(side + name) or ""
    section = str(get("section") or op.get("section") or "").upper()
    who = f"Section {section}" if section else "This timetable"
    found = [r for r in rows if not section or section in r["sections"]]
    if not found:
        return [], f"There is no Section {section} in this timetable."
    year = str(op.get("year") or "")
    if year and not section:
        found, who = [r for r in found if any(s.startswith(year + "-") for s in r["sections"])], f"Year {year}"
    subject = get("subject")
    lab_only = op.get("lab_only") and not side
    if subject:
        same = [r for r in found if same_subject(r, subject, lab_only)]
        if not same:
            return [], f"{who} has no {subject}. Its subjects are: {', '.join(sorted({r['title'] for r in found}))}."
        found = same
    elif lab_only:
        found = [r for r in found if is_lab(r["title"])]
    teacher = get("faculty")
    if teacher:
        same = [r for r in found if person(teacher) in map(person, r["teachers"])]
        if not same:
            others = ", ".join(sorted({t for r in found for t in r["teachers"]})) or "no one"
            return [], f"{teacher} does not take that class for {who}. It is taken by {others}."
        found = same
    day = get("day") or (DAYS[Date.fromisoformat(date).weekday()] if date and not side else "")
    if day:
        same = [r for r in found if r["day"][:3].lower() == day[:3].lower()]
        if not same:
            extra = " You can also name the class you want to swap with." if side else ""
            return [], (f"{who} has no {subject or 'class'} on {day}. It is on {slots(found)}. "
                        f"Ask again with one of those days.{extra}")
        found = same
    if get("room"):
        same = [r for r in found if norm(r["room"]) == norm(get("room"))]
        if not same:
            return [], f"{who} has no {subject or 'class'} in {get('room')}. It is on {slots(found)}."
        found = same
    if get("start"):
        found = [r for r in found if norm(r["start"]) == norm(get("start"))] or found
    end = op.get("position")
    if end in ("first", "last") and not side and not subject:
        groups = {}
        for r in found:
            groups.setdefault((r["day"], tuple(r["sections"])), []).append(r)
        found = [(min if end == "first" else max)(g, key=lambda r: r["start"]) for g in groups.values()]
    return found, ""


def busy(rows, targets, value, values, clean):
    return any(r["day"] == t["day"] and r["start"] < t["end"] and t["start"] < r["end"]
               and clean(value) in map(clean, values(r))
               for t in targets for r in rows if r is not t)


def fix_limit(op, text, rows):
    what = op.get("subject") or op.get("faculty") or "that subject"
    where = f" for Section {op['section']}" if op.get("section") else ""
    asked = re.search(r"(\d+)\s*(?:minutes?|mins?)\b", text, re.I)
    zero = re.search(r"\b(?:0|zero)\s+(?:class|period|hour|minute|min)", text, re.I)
    if zero:
        return stop("impossible", f"A limit of zero would remove {what} completely. If you want that, "
                                  f"say: 'Cancel all {what} classes{where}'.")
    if asked:
        lengths = Counter(minutes_long(r) for r in rows if not is_lab(r["title"]))
        period = lengths.most_common(1)[0][0] if lengths else 50
        if int(asked[1]) < period:
            return stop("impossible", f"One class is {period} minutes long, so a daily limit below that is not possible.")
        op["count"] = int(asked[1]) // period
    return None


def fill(op, text, rows, date, away=()):
    """Completes the operation in place. Returns (reply to send instead, note to show)."""
    kind = op.get("kind")
    if op.get("to_days"):
        op["avoid_days"] = []
    if kind == "swap":
        if (op.get("subject") and not any(op.get(k) for k in ("other_subject", "other_faculty", "other_start"))
                and not re.search(r"\bwith\b.*\b(?:first|last)\b", text, re.I)):
            op["other_subject"] = op["subject"]
        return None, ""
    if kind == "limit":
        return fix_limit(op, text, rows), ""
    if kind not in ("change", "move"):
        return None, ""

    for name in ("new_room", "new_faculty"):
        if VAGUE.search(str(op.get(name) or "")):
            op[name] = ""
    if person(op.get("faculty")) and person(op.get("faculty")) == person(op.get("new_faculty")):
        op["faculty"] = ""
    if norm(op.get("room")) and norm(op.get("room")) == norm(op.get("new_room")):
        op["room"] = ""
    if kind == "move" and any(op.get(k) for k in ("to_days", "to_start", "avoid_days", "earliest",
                                                  "latest_end", "avoid_from", "avoid_to")):
        return None, ""

    new_teacher = op.get("new_faculty")
    if new_teacher and not op.get("new_room") and not op.get("new_subject"):
        targets, _ = narrow(rows, op, date=date)
        if targets and all(person(new_teacher) in map(person, t["teachers"]) for t in targets):
            return stop("no_change", f"{new_teacher} already takes {label(op)}, so nothing needs to change."), ""
    if any(op.get(k) for k in ("new_room", "new_faculty", "new_subject")):
        return None, ""

    any_room, any_teacher = ANY_ROOM.search(text), ANY_TEACHER.search(text)
    says_room = kind == "change" and re.search(r"\b(?:room|venue|laboratory)\b", text, re.I)
    says_teacher = kind == "change" and re.search(r"\b(?:teacher|lecturer|faculty|professor)\b", text, re.I)
    teacher_case = any_teacher or (says_teacher and not any_room and not says_room)
    if not (teacher_case or any_room or says_room):
        return None, ""
    targets, _ = narrow(rows, op, date=date)
    if not targets:
        return None, ""
    one_day = " To change only one of them, say the day." if len(targets) > 1 else ""

    if teacher_case:
        current = {person(t) for row in targets for t in row["teachers"]}
        everyone = {person(t): t for row in rows for t in row["teachers"]}
        free = sorted(name for key, name in everyone.items()
                      if key not in current and not busy([*rows, *away], targets, name, lambda r: r["teachers"], person))
        subjects = {norm(row["title"]) for row in targets}
        know = [n for n in free if any(norm(r["title"]) in subjects and person(n) in map(person, r["teachers"]) for r in rows)]
        if not free:
            return stop("impossible", f"No other teacher is free at the time of {label(op)}.{one_day}"), ""
        if not know:
            return stop("ask", f"No other teacher of this subject is free then. Free teachers: {', '.join(free[:6])}. "
                               f"Say, for example: '{free[0]} will take {label(op)}'."), ""
        if not any_teacher:
            return stop("ask", f"Who should take it? Free then: {', '.join(know)}. "
                               f"Say, for example: '{know[0]} will take {label(op)}'."), ""
        op["kind"], op["new_faculty"] = "change", know[0]
        also = f" Also free: {', '.join(know[1:4])}." if len(know) > 1 else ""
        return None, f"I picked {know[0]}, who teaches this subject and is free then.{also}"

    lab = all(is_lab(row["title"]) for row in targets)
    word = "lab" if lab else "room"
    current = {norm(row["room"]) for row in targets}
    pool = {r["room"] for r in rows if r["room"] and is_lab(r["title"]) == lab}
    free = sorted(v for v in pool
                  if norm(v) not in current and not busy([*rows, *away], targets, v, lambda r: [r["room"]], norm))
    if not free:
        return stop("impossible", f"No other {word} in this timetable is free at the time of {label(op)}.{one_day} "
                                  f"If there is another {word}, name it: 'Change the room of {label(op)} to <name>'."), ""
    if not any_room:
        return stop("ask", f"Which {word} should it be? Free then: {', '.join(free)}. "
                           f"Say, for example: 'Change the room of {label(op)} to {free[0]}'."), ""
    op["kind"], op["new_room"], op["avoid_room"] = "change", free[0], ""
    also = f" Also free: {', '.join(free[1:4])}." if len(free) > 1 else ""
    return None, f"I picked {free[0]} because it is free then.{also}"


def _merge_names(rows, away, ops):
    """"Mrs.aparna" in one year and "Mrs.M.Aparna" in another must count as one busy person."""
    named = [o[f] for o in ops for f in TEACHER_FIELDS if o.get(f)]
    mine = [t for r in rows for t in r["teachers"]] + named
    same = identities(mine)
    wide = identities(mine + [t for r in away for t in r["teachers"]])
    back = {wide[name]: same[name] for name in same}
    for r in rows:
        r["teachers"] = [same[t] for t in r["teachers"]]
    for r in away:
        r["teachers"] = [back.get(wide[t], t) for t in r["teachers"]]
    return [{**o, **{f: same[o[f]] for f in TEACHER_FIELDS if o.get(f)}} for o in ops]


def smart(text, ops, entries, run, date="", outside=()):
    rows = read(entries)
    away = read([{"weekday": b["day"], "startTime": b["start"], "endTime": b["end"], "venue": b.get("venue"),
                  "metadata": [f"faculty: {b.get('faculty') or ''}"]} for b in outside])
    question = year_question(text, rows)
    if question:
        return question
    ops = _merge_names(rows, away, ops)
    notes = []
    for op in ops:
        instead, note = fill(op, text, rows, date, away)
        if instead:
            return instead
        if note:
            notes.append(note)
    for op in ops:
        if op.get("kind") in ("move", "cancel", "change", "swap"):
            targets, _ = narrow(rows, op, date=date)
            if targets and all(t["locked"] for t in targets):
                return stop("impossible", "That class belongs to a year you can't change here. "
                                      "Its coordinator can change it, or change it after saving.")

    result = run(ops)
    message, status = result.get("message") or "", result.get("status")
    if status != "ready" and "couldn" in message and "find" in message:
        for op in ops:
            for side in (("", "other_") if op.get("kind") == "swap" else ("",)):
                _, problem = narrow(rows, op, side, date)
                if problem:
                    result["message"] = problem
                    return result
    if notes and status in ("ready", "ask"):
        message = " ".join([*notes, message])
    result["message"] = re.sub(r"\b1 class\(es\)", "1 class", message).replace("class(es)", "classes")
    return result