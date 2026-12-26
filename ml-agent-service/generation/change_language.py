"""Turns any English phrasing into operations. The LLM never chooses the new timetable."""
import difflib
import re
from collections import Counter
from datetime import date, timedelta
from typing import List

from pydantic import BaseModel, Field, model_validator

from . import requirement_extractor as rq
from .change_engine import HONORIFICS, key, rows_from, valid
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


def _ask_model(prompt, text):
    """Only filled fields are requested, so the answer stays short."""
    fields = ", ".join(f for f in Op.model_fields if f not in ("kind", "picked", "drop", "date"))
    ask = (f'{prompt}\nReply with one JSON object with keys "ops", "date_only", "date", "question". '
           f'Each op has "kind" plus only the fields that are not empty, out of: {fields}. '
           f'"Move to another day" means put the current day of that class in avoid_days.\n\nMessage: {text}')
    for limit in (2500, 4000):
        try:
            llm = rq._make_llm(limit).bind(response_format={"type": "json_object"})
            return _Read.model_validate_json(rq._strip_fences(rq._invoke_with_backoff(llm, ask).content))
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


def interpret(text, entries, previous="", today=""):
    rows = [r for r in rows_from(entries) if valid(r)]
    if not rows:
        raise SpecError("This timetable has no classes to change yet.")
    names = {
        "subject": sorted({r["title"] for r in rows}),
        "faculty": sorted({p for r in rows for p in r["who"]}),
        "section": sorted({r["section"] for r in rows if r["section"]}),
        "room": sorted({r["venue"] for r in rows if r["venue"]}),
    }
    length = Counter(to_min(r["end"]) - to_min(r["start"]) for r in rows).most_common(1)[0][0]
    periods = sorted({(r["start"], r["end"]) for r in rows if to_min(r["end"]) - to_min(r["start"]) == length})
    gaps = [(to_min(b[0]) - to_min(a[1]), a[1], b[0]) for a, b in zip(periods, periods[1:])]
    lunch = max(gaps, default=(0, "", ""))
    start = date.fromisoformat(today) if today else date.today()
    coming = ", ".join(f"{WEEK[(start + timedelta(i)).weekday()]} {start + timedelta(i)}" for i in range(14))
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
Sections like 2-A mean year 2 section A ("2nd year A", "second year section A"). For "all 2nd year sections", give one operation per section.
lab_only: true when labs are meant.
to_days, to_start, earliest, latest_end say where classes should go. avoid_days, avoid_from, avoid_to say when they must not be. For block, put days and hours in the avoid_* fields.
Times are 24-hour HH:MM. In this college, "3" or "after 3" means 15:00.
date_only: true only when a change is for one particular date (today, tomorrow, next Monday, 29 Dec, this week only). Then put that date in date as YYYY-MM-DD, using these coming days: {coming}. "Every Monday" is not date_only.
If you cannot tell what is wanted, use kind unclear and put one short friendly question in question.
Days with classes: {', '.join(d for d in WEEK if any(r['day'] == d for r in rows))}
Subjects: {'; '.join(names['subject'])}
Teachers: {'; '.join(names['faculty'])}
Sections: {', '.join(names['section']) or 'only one section'}
Rooms: {', '.join(names['room'])}
Periods: {', '.join(f'{n}={a}-{b}' for n, (a, b) in enumerate(periods, 1))}
{f'Lunch break: {lunch[1]} to {lunch[2]}. "After lunch" means earliest {lunch[2]}; "before lunch" means latest_end {lunch[1]}.' if lunch[0] > 15 else ''}
{f'Earlier in this chat (the new message may answer it):{chr(10)}{previous}' if previous else ''}"""
    data = _ask_model(prompt, text)

    ops, unsure = [], None
    for op in data.ops:
        d = op.model_dump()
        d["picked"] = False
        d["drop"] = False
        d["date"] = data.date.strip() if data.date_only else ""
        d["position"] = d["position"].lower() if d["position"].lower() in {"first", "last"} else ""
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
    elif data.date_only and not data.date and any(o["kind"] not in ("show", "free") for o in ops):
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
        who = op["faculty"] or op["subject"] or op["room"] or (f"Section {op['section']}" if op["section"] else "everyone")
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
