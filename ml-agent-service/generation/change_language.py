"""Turns any English phrasing into operations. The LLM never chooses the new timetable."""
import difflib
import re
from collections import Counter
from datetime import date, timedelta
from functools import lru_cache
from typing import List

from pydantic import BaseModel, Field, model_validator

from . import requirement_extractor as rq
from .change_engine import HONORIFICS, _year, key, rows_from, valid
from .common import WEEK, SpecError, read_days, read_time, to_min

LABELS = {"subject": "subject", "faculty": "teacher", "section": "section", "room": "room"}
UNCLEAR = ("I can change this timetable or answer questions about it. For example: "
           "\"move the last class on Friday to Monday\" or \"when is Section A free?\"")


class Op(BaseModel):
    kind: str = "unclear"
    date: str = ""
    every_match: bool = False
    picked: bool = False
    drop: bool = False
    lab_only: bool = False
    position: str = ""
    subject: str = ""
    faculty: str = ""
    section: str = ""
    year: str = ""
    room: str = ""
    day: str = ""
    start: str = ""
    other_subject: str = ""
    other_faculty: str = ""
    other_section: str = ""
    other_room: str = ""
    other_day: str = ""
    other_start: str = ""
    to_days: List[str] = Field(default_factory=list)
    avoid_days: List[str] = Field(default_factory=list)
    to_start: str = ""
    earliest: str = ""
    latest_end: str = ""
    avoid_from: str = ""
    avoid_to: str = ""
    avoid_room: str = ""
    new_room: str = ""
    new_faculty: str = ""
    new_subject: str = ""
    count: int = 1
    minutes: int = 0

    @model_validator(mode="before")
    @classmethod
    def drop_nulls(cls, data):
        if not isinstance(data, dict):
            return data
        data = {k: v for k, v in data.items() if v not in (None, "")}
        if "year" in data:
            data["year"] = str(data["year"])
        for k in ("to_days", "avoid_days"):
            if isinstance(data.get(k), str):
                data[k] = [data[k]]
        return data


class _Read(BaseModel):
    ops: List[Op] = Field(default_factory=list)
    date_only: bool = False
    date: str = ""
    question: str = ""

    @model_validator(mode="before")
    @classmethod
    def drop_nulls(cls, data):
        return {k: v for k, v in data.items() if v is not None} if isinstance(data, dict) else data


@lru_cache(maxsize=256)
def _ask_model(prompt, text):
    # An identical request is answered from memory, which saves the AI quota.
    """Only filled fields are requested, so the answer stays short."""
    fields = ", ".join(f for f in Op.model_fields if f not in ("kind", "picked", "drop", "date"))
    ask = (f'{prompt}\nReply with one JSON object with keys "ops", "date_only", "date", "question". '
           f'Each op has "kind" plus only the fields that are not empty, out of: {fields}. '
           f'"Move to another day" means put the current day of that class in avoid_days.\n\nMessage: {text}')
    for limit in (2500, 4000):
        try:
            # Someone is waiting on this one: fail clearly instead of sleeping for minutes.
            llm = rq._make_llm(limit, retries=0, timeout=30).bind(response_format={"type": "json_object"})
            return _Read.model_validate_json(rq._strip_fences(rq._invoke_with_backoff(llm, ask, attempts=3, max_wait=20).content))
        except Exception as error:
            print(f"[timetable_change] could not read the reply: {error}")
            if any(x in str(error) for x in ("rate_limit", "429", "Request too large")):
                raise SpecError("The assistant is getting too many requests right now. Please wait a minute and try again.")
    raise SpecError("I couldn't read that one. Try a shorter instruction, "
                    "like \"move Thursday's Data Science class to another day\".")


def _initials(name):
    return "".join(w[0] for w in key(name).split() if w not in {"and", "of", "the", "to", "for", "&"})


def _bare(name):
    words = [w for w in key(name).split() if w not in HONORIFICS]
    return " ".join(w for w in words if len(w) > 1)


def _candidates(value, choices, field):
    wanted = key(value)
    tries = [[c for c in choices if key(c) == wanted]]
    if field == "faculty":
        tries.append([c for c in choices if _bare(value) and _bare(value) == _bare(c)])
    if field == "subject":
        tries.append([c for c in choices if _initials(c) == wanted.replace(" ", "")])
    tries.append([c for c in choices if re.search(rf"\b{re.escape(wanted)}\b", key(c))])
    for found in tries:
        if found:
            return found
    close = difflib.get_close_matches(wanted, [key(c) for c in choices], 3, 0.8)
    return [c for c in choices if key(c) in close]


def _relevant(said, names, limit=30):
    """Schema linking: with many names, send the AI only the ones the message could mean,
    best matches first. Whatever it answers is still matched against the full list here."""
    if len(names) <= limit:
        return names, False
    words = {w[:-2] if w.endswith("'s") else w for w in re.findall(r"[\w']+", key(said))}
    longer = {w for w in words if len(w) > 2 and w not in {"and", "the", "for", "class", "classes"}}

    def score(name):
        mine = [w for w in re.findall(r"\w+", key(name)) if w not in HONORIFICS]
        short = _initials(name)
        exact = " ".join(mine) in words or (len(short) > 1 and short in words)  # "OS", "ML"
        close = sum(any(difflib.SequenceMatcher(None, a, b).ratio() > 0.78 or (len(a) > 3 and b.startswith(a))
                        for a in longer) for b in mine if len(b) > 1)
        return close + 3 * exact

    ranked = sorted(((score(n), n) for n in names), key=lambda pair: (-pair[0], pair[1]))
    return [n for points, n in ranked if points][:limit], True


def _shape(rows):
    """Periods and lunch break of one set of classes."""
    length = Counter(to_min(r["end"]) - to_min(r["start"]) for r in rows).most_common(1)[0][0]
    periods = tuple(sorted({(r["start"], r["end"]) for r in rows if to_min(r["end"]) - to_min(r["start"]) == length}))
    gaps = [(to_min(b[0]) - to_min(a[1]), a[1], b[0]) for a, b in zip(periods, periods[1:])]
    lunch = max(gaps, default=(0, "", ""))
    return periods, (lunch[1:] if lunch[0] > 15 else ())


def _day_lines(rows):
    years = sorted({_year(r["section"]) for r in rows} - {""})
    shapes = {y: _shape([r for r in rows if _year(r["section"]) == y]) for y in years} or {"": _shape(rows)}
    same = len(set(shapes.values())) == 1
    lines = [] if same else ["Years differ in timing. Use the year the message means."]
    for year, (periods, lunch) in list(shapes.items())[:1 if same else None]:
        who = "" if same else f"Year {year} "
        lines.append(f"{who}Periods: {', '.join(f'{n}={a}-{b}' for n, (a, b) in enumerate(periods, 1))}")
        if lunch:
            lines.append(f'{who}Lunch break: {lunch[0]} to {lunch[1]}. "After lunch" means earliest {lunch[1]}; '
                         f'"before lunch" means latest_end {lunch[0]}.')
    return "\n".join(lines)


MODE_HINTS = {
    "ask": "The user only wants information: use kind show or free unless they clearly ask for a change.",
    "day": "Any change is temporary, for dates the app already knows. Never ask for a date.",
    "week": "Any change is permanent, for the weekly timetable: date_only is false.",
}


def interpret(text, entries, previous="", today="", mode=""):
    rows = [r for r in rows_from(entries) if valid(r)]
    if not rows:
        raise SpecError("This timetable has no classes to change yet.")
    names = {
        "subject": sorted({r["title"] for r in rows}),
        "faculty": sorted({p for r in rows for p in r["who"]}),
        "section": sorted({r["section"] for r in rows if r["section"]}),
        "room": sorted({r["venue"] for r in rows if r["venue"]}),
    }
    start = date.fromisoformat(today) if today else date.today()
    coming = ", ".join(f"{WEEK[(start + timedelta(i)).weekday()]} {start + timedelta(i)}" for i in range(14))
    def listed(label, field):
        shown, cut = _relevant(f"{previous} {text}", names[field])
        if not cut:
            return f"{label}: {'; '.join(shown)}"
        return f"{label} that look relevant (if the one meant is missing, copy it as written): {'; '.join(shown) or 'none'}"

    prompt = f"""You turn a message about a weekly class timetable into operations. Understand the meaning in any wording, slang or typos.
Kinds:
move = particular classes go to another day or time
swap = two classes trade places
cancel = remove classes for good
change = same class, new teacher, room or subject
add = new classes
block = a teacher, room, section or everyone cannot be used on certain days or hours (someone being absent, on leave or unavailable is a block)
separate = two subjects must not be on the same day (subject and other_subject)
limit = a teacher, section or subject may have at most count classes in one day
show = the user asks which classes, when, where or who (no change wanted)
free = the user asks when a teacher, section or room is free
unclear = anything else
subject, faculty, section, room, day, start pick WHICH classes. other_* pick the second class of a swap. Copy names exactly from the lists below and leave a field empty if the message doesn't restrict it.
position: "first" or "last" when the message means the first or last class of a day.
every_match: true when all matching classes are meant ("all", "every", "for all sections").
year: "1" to "4" only when a whole year is meant ("all 2nd years", "third year", "final year" is 4). For one section use section, written like 2-A ("2nd year A"). An absent teacher gets no year or section unless the message names one.
lab_only: true when labs are meant.
to_days, to_start, earliest, latest_end say where classes should go. avoid_days, avoid_from, avoid_to say when they must not be. For block, put days and hours in the avoid_* fields.
Times are 24-hour HH:MM. In this college, "3" or "after 3" means 15:00.
date_only: true only when a change is for one particular date (today, tomorrow, next Monday, 29 Dec, this week only). Then put that date in date as YYYY-MM-DD, using these coming days: {coming}. "Every Monday" is not date_only.
{MODE_HINTS.get(mode, "")}
If you cannot tell what is wanted, use kind unclear and put one short friendly question in question.
Days with classes: {', '.join(d for d in WEEK if any(r['day'] == d for r in rows))}
{listed('Subjects', 'subject')}
{listed('Teachers', 'faculty')}
Sections: {', '.join(names['section']) or 'only one section'}
{listed('Rooms', 'room')}
{_day_lines(rows)}
{f'Earlier in this chat (the new message may answer it):{chr(10)}{previous}' if previous else ''}"""
    data = _ask_model(prompt, text)

    ops, unsure = [], None
    for op in data.ops:
        d = op.model_dump()
        d["picked"] = False
        d["drop"] = False
        d["date"] = data.date.strip() if data.date_only else ""
        d["position"] = d["position"].lower() if d["position"].lower() in {"first", "last"} else ""
        years = sorted({_year(x) for x in names["section"]} - {""})
        year = re.sub(r"\D", "", d["year"])[:1]
        if year and years and year not in years:
            raise SpecError(f"There is no year {year} in this timetable. It has year {', '.join(years)}.")
        d["year"] = year if years else ""
        for p in ("", "other_"):
            letter = re.fullmatch(r"(?:sec(?:tion)?\s*)?([a-h])", d[p + "section"].strip(), re.I)
            if d["year"] and letter:
                d[p + "section"] = f"{d['year']}-{letter[1].upper()}"
        for p in ("", "other_"):
            for field in LABELS:
                value = d[p + field].strip()
                if not value:
                    d[p + field] = ""
                    continue
                found = _candidates(value, names[field], field)
                if len(found) == 1:
                    d[p + field] = found[0]
                elif d["kind"] == "add" and field != "section" and not found:
                    d[p + field] = value
                elif found:
                    unsure = unsure or (len(ops), p + field, LABELS[field], value, found)
                else:
                    raise SpecError(f"I couldn't find the {LABELS[field]} \"{value}\" in this timetable. "
                                    f"It has: {', '.join(names[field][:12]) or 'none'}.")
            day = read_days([d[p + "day"]])
            d[p + "day"] = day[0] if day else ""
        if d["section"]:
            d["year"] = ""
        if d["new_faculty"]:
            found = _candidates(d["new_faculty"], names["faculty"], "faculty")
            d["new_faculty"] = found[0] if len(found) == 1 else d["new_faculty"]
        d["to_days"], d["avoid_days"] = read_days(d["to_days"]), read_days(d["avoid_days"])
        if d["kind"] == "block" and d["day"]:
            d["avoid_days"], d["day"] = d["avoid_days"] or [d["day"]], ""
        for field in ("start", "other_start", "to_start", "earliest", "latest_end", "avoid_from", "avoid_to"):
            d[field] = read_time(d[field], "time") or ""
        if d["kind"] == "add":
            d["to_days"] = d["to_days"] or ([d["day"]] if d["day"] else [])
            d["to_start"] = d["to_start"] or d["start"]
            d["day"] = d["start"] = ""
        ops.append(d)

    out = {"ops": ops, "date_only": data.date_only, "ask": "", "options": []}
    if not ops or any(o["kind"] == "unclear" for o in ops):
        out["ask"] = data.question or UNCLEAR
    elif mode != "day" and data.date_only and not data.date and any(o["kind"] not in ("show", "free") for o in ops):
        out["ask"] = "Which date is this for? You can say tomorrow, next Monday or 29 December."
    elif unsure:
        index, field, label, value, found = unsure
        out["ask"] = f"Which {label} do you mean by \"{value}\"?"
        out["options"] = [{"label": c, "ops": ops[:index] + [{**ops[index], field: c}] + ops[index + 1:]}
                          for c in found[:8]]
    return out


def _what(op, p=""):
    words = ["" if p else op["position"], op[p + "day"], op[p + "start"],
             op[p + "subject"] or ("lab" if op["lab_only"] else "class")]
    if op[p + "faculty"]:
        words.append(f"by {op[p + 'faculty']}")
    if op[p + "section"]:
        words.append(f"of Section {op[p + 'section']}")
    elif op.get("year"):
        words.append(f"of Year {op['year']}")
    if op[p + "room"]:
        words.append(f"in {op[p + 'room']}")
    return " ".join(w for w in words if w)


def describe(op):
    """A plain sentence so the user can check they were understood."""
    days = ", ".join(op["avoid_days"])
    hours = " ".join(x for x in (f"on {days}" if days else "",
                                 f"after {op['avoid_from']}" if op["avoid_from"] else "",
                                 f"before {op['avoid_to']}" if op["avoid_to"] else "") if x)
    kind = op["kind"]
    if kind == "block":
        who = op["faculty"] or op["subject"] or op["room"] or (f"Section {op['section']}" if op["section"] else f"Year {op['year']}" if op.get("year") else "everyone")
        return f"Keep {who} free {hours}"
    if kind == "cancel":
        return f"Remove the {_what(op)}"
    if kind == "swap":
        return f"Swap the {_what(op)} with the {_what(op, 'other_')}"
    if kind == "move":
        goal = " ".join(x for x in (f"to {', '.join(op['to_days'])}" if op["to_days"] else "",
                                    f"at {op['to_start']}" if op["to_start"] else "",
                                    f"after {op['earliest']}" if op["earliest"] else "",
                                    f"ending by {op['latest_end']}" if op["latest_end"] else "",
                                    f"not {hours}" if hours else "") if x)
        return f"Move the {_what(op)} {goal or 'to another time'}"
    if kind == "change":
        new = ", ".join(f"{label} {op[f]}" for label, f in
                        (("teacher", "new_faculty"), ("room", "new_room"), ("subject", "new_subject")) if op[f])
        return f"Change the {_what(op)} to {new}" if new else ""
    if kind == "add":
        section = f" for Section {op['section']}" if op["section"] else ""
        return f"Add {op['count']} {op['new_subject'] or op['subject']} class(es){section}"
    if kind == "separate":
        return f"Keep {op['subject']} and {op['other_subject']} on different days"
    if kind == "limit":
        who = ", ".join(p for p in (op["subject"] or op["faculty"], f"Section {op['section']}" if op["section"] else "") if p)
        return f"At most {op['count']} {'class' if op['count'] == 1 else 'classes'} a day for {who or 'each section'}"
    return ""