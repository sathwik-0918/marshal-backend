"""
Free text -> ExamSpec. The LLM only reads the text into compact fields. The two
rules that silently break a timetable (free days, exams per day) are also read
here with patterns, so they don't depend on the model. Nothing is guessed
silently: every assumption becomes a note, anything unreadable raises SpecError.
"""
import json
import re
from datetime import date
from typing import Optional

from pydantic import BaseModel, Field

from . import requirement_extractor as rq
from extraction.marshal_parser import _norm_date as normalize_date
from schemas import ExamSpec, ExamItem, ExamSession, DEFAULT_EXAM_SESSIONS


class SpecError(ValueError):
    """A problem the user can fix; the message is shown to them as-is."""


class _CompactExamSpec(BaseModel):
    title: str = ""
    start_date: str = ""
    end_date: str = ""
    skip_weekdays: list[str] = Field(default_factory=list)
    skip_dates: list[str] = Field(default_factory=list)
    sunday_allowed: bool = False
    cohorts: list[str] = Field(default_factory=list)
    sessions: list[str] = Field(default_factory=list)  # "LABEL|HH:MM|minutes"
    min_free_days: Optional[int] = None
    max_exams_per_day: Optional[int] = None
    unsupported: list[str] = Field(default_factory=list)
    rows: list[str] = Field(default_factory=list)  # subject|groups|minutes|fixed_date|fixed_session|not_before|not_after


_PROMPT = (
    "Extract an EXAM TIMETABLE requirement from the text below. Today's date is {today} - "
    "use it only to resolve a date written without a year.\n\n"
    "Return ONE JSON object with:\n"
    "- title: short name\n"
    "- start_date, end_date: YYYY-MM-DD, only if stated, else empty\n"
    "- skip_weekdays: weekday names with no exams, only if stated\n"
    "- skip_dates: every specific date (YYYY-MM-DD) with no exams, listing each day of a range\n"
    "- sunday_allowed: true only if the text says exams may be held on Sunday\n"
    "- cohorts: every section/branch/group named anywhere in the text\n"
    "- sessions: each exam session as 'LABEL|HH:MM|minutes' (24-hour start); empty if none stated\n"
    "- min_free_days: completely free days required between two exams of the same group, "
    "else null\n"
    "- max_exams_per_day: per group, only if stated, else null\n"
    "- unsupported: any other scheduling rule the text states that the fields here can't express, "
    "one short string each\n"
    "- rows: one string per exam/paper, 7 fields separated by '|':\n"
    "  subject|groups|minutes|fixed_date|fixed_session|not_before|not_after\n"
    "  groups = labels sharing this paper separated by ';' (write ALL if it is common to everyone, "
    "empty if the text names no groups); minutes only if this paper's duration differs; dates only "
    "if the text pins or limits this paper.\n"
    "  Example row: Operating Systems|CSE-A;CSE-B|180|||2027-01-10|\n\n"
    "Write a row for EVERY paper named. Never invent a date, session, duration or rule.\n\nText:\n"
)

_WORDS = {"zero": 0, "a": 1, "an": 1, "one": 1, "single": 1, "two": 2, "three": 3,
          "four": 4, "five": 5, "six": 6, "seven": 7}
_N = r"(\d+|zero|one|two|three|four|five|six|seven|single|an|a)"
_QUAL = r"(?:(?:full|clear|free|calendar|whole|complete)[\s-]+)*"
_BETWEEN = (r"between\s+(?:(?:any|two|consecutive|successive|the|a|an|each|every|their)\s+)*"
            r"(?:(?:group|branch|section|class|student)(?:['â€™]s|s['â€™])?\s+)?(?:exams?|papers?|them)\b")


def _rx(pattern):
    return re.compile(pattern, re.I)


_GAP_PATTERNS = [
    _rx(rf"\b{_N}[\s-]+{_QUAL}days?[\s-]+(?:of\s+)?(?:gap|break)\b"),
    _rx(rf"\b{_N}[\s-]+{_QUAL}days?[\s-]+(?:of\s+)?{_BETWEEN}"),
    _rx(rf"\b(?:gap|break)\s+of\s+(?:at\s+least\s+|a\s+minimum\s+of\s+|minimum\s+)?{_N}[\s-]+{_QUAL}days?\b"),
    _rx(rf"\b{_N}[\s-]+(?:day[\s-]+)?study[\s-]+(?:holiday|leave|day)s?\b"),
]
_NO_CONSECUTIVE = _rx(r"\bno\s+(?:two\s+)?(?:(?:exams?|papers?)\s+(?:(?:are|should\s+be)\s+)?(?:on\s+)?)?"
                      r"(?:consecutive|back[\s-]to[\s-]back)\b|\balternate\s+days\b")
_ZERO_GAP = _rx(r"\bno\s+(?:minimum\s+)?(?:gap|break)\b|\b(?:consecutive\s+days|back[\s-]to[\s-]back"
                r"(?:\s+(?:exams|papers))?)\s+(?:is|are)\s+(?:fine|ok|okay|allowed)\b")
# "1 hour gap between sessions" is not a rule about days - removed before reading.
_HOUR_GAP = _rx(rf"(?:hours?|hrs?|minutes?|mins?)[\s-]+(?:of\s+)?(?:gap|break)(?:\s+{_BETWEEN})?"
                rf"|(?:gap|break)\s+of\s+\S+\s*(?:hours?|hrs?|minutes?|mins?)\b(?:\s+{_BETWEEN})?")
_GAP_TRIGGER = _rx(rf"\bgap\b|\b{_BETWEEN}|\bconsecutive\s+days?\b|\bback[\s-]to[\s-]back\b"
                   r"|\bstudy[\s-]+(?:holiday|leave)s?\b")
_NO_TWO_SAME_DAY = _rx(r"\bno\s+two\s+(?:exams?|papers?)\s+(?:on|in)\s+(?:the\s+same|a\s+single|one)\s+day\b")
_MAX_PATTERNS = [
    _rx(rf"\b{_N}\s+(?:exams?|papers?)\s+(?:(?:per|for\s+each|for\s+a)\s+(?:group|branch|section|class|student)\s+)?"
        r"(?:per|a|each|every|in\s+a|on\s+(?:a|any)(?:\s+single)?)\s+day\b"),
    _rx(rf"\bmax(?:imum)?\s+(?:exams?|papers?)\s+per\s+day\s*(?::|=|is)?\s*{_N}\b"),
]

_EVERYONE = {"all", "allbranches", "allsections", "allgroups", "allstudents", "everyone",
             "common", "commonforall", "allbranchesandsections"}
_MORNING = {"fn", "forenoon", "morning"}
_AFTERNOON = {"an", "afternoon", "evening"}


def _number(token):
    return int(token) if token.isdigit() else _WORDS[token.lower()]


def _read_rules(text):
    """(free_days or None, max_per_day or None, text_talks_about_gaps)"""
    t = _HOUR_GAP.sub(" ", text)
    gaps = [_number(m.group(1)) for p in _GAP_PATTERNS for m in p.finditer(t)]
    if _NO_CONSECUTIVE.search(t):
        gaps.append(1)
    if not gaps and _ZERO_GAP.search(t):
        gaps.append(0)

    caps = []
    if _NO_TWO_SAME_DAY.search(t):
        caps.append(1)
    rest = _NO_TWO_SAME_DAY.sub(" ", t)
    for pattern in _MAX_PATTERNS:
        for m in pattern.finditer(rest):
            n = _number(m.group(1))
            if re.match(r"\s*(?:is|are)?\s*not\s+allowed", rest[m.end():], re.I):
                n -= 1
            caps.append(n)
    return (max(gaps) if gaps else None, min(caps) if caps else None, bool(_GAP_TRIGGER.search(t)))


def _date(raw, what):
    text = str(raw or "").strip()
    if not text or text.lower() in {"none", "null", "n/a", "-"}:
        return None
    parsed = normalize_date(text)
    if not parsed:
        raise SpecError(f"I couldn't read the {what} '{text}'. Write it like 11 January 2027.")
    return parsed


def _sessions(raw_sessions, notes):
    if not raw_sessions:
        notes.append("Assumed: sessions FN 10:00 and AN 14:00, 2 hours each (none stated).")
        return [s.model_copy() for s in DEFAULT_EXAM_SESSIONS]
    sessions, seen, assumed_length = [], {}, False
    for line in raw_sessions:
        parts = [p.strip() for p in str(line).split("|")] + ["", ""]
        label, start, minutes = parts[:3]
        start_time = rq._norm_time(start)
        if not start_time:
            raise SpecError(f"I couldn't read the start time of session '{line}'. Write it like 10:00 or 2:00 PM.")
        label = label or f"S{len(sessions) + 1}"
        m = re.search(r"\d+", minutes)
        assumed_length = assumed_length or not m
        duration = int(m.group()) if m else 120
        if not 15 <= duration <= 480:
            raise SpecError(f"Session '{label}' has a duration of {duration} minutes. State it in hours or minutes.")
        key = label.casefold()
        if key in seen:
            if seen[key] != (start_time, duration):
                raise SpecError(f"Two different sessions are both called '{label}'. Give them different names.")
            continue
        seen[key] = (start_time, duration)
        sessions.append(ExamSession(label=label, start_time=start_time, duration_minutes=duration))
    if assumed_length:
        notes.append("Assumed: 2-hour sessions where no duration was stated.")
    return sorted(sessions, key=lambda s: s.start_time)


def _match_session(value, sessions, subject):
    if not value:
        return None
    wanted = value.strip().casefold()
    for s in sessions:
        if s.label.casefold() == wanted:
            return s.label
    if wanted in _MORNING:
        found = [s for s in sessions if s.label.casefold() in _MORNING] or \
                [s for s in sessions if s.start_time < "12:00"]
    elif wanted in _AFTERNOON:
        found = [s for s in sessions if s.label.casefold() in _AFTERNOON] or \
                [s for s in sessions if s.start_time >= "12:00"]
    else:
        found = [s for s in sessions if s.start_time == rq._norm_time(value)]
    if len(found) != 1:
        raise SpecError(f"'{subject}' is pinned to session '{value}', which doesn't match exactly one session.")
    return found[0].label


def _key(name):
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def _read_rows(raw_rows, sessions):
    items = []
    for raw in raw_rows:
        line = str(raw).strip().strip("`").strip()
        parts = [p.strip() for p in line.split("|")] + [""] * 7
        subject, groups_raw, minutes, fixed_date, fixed_session, not_before, not_after = parts[:7]
        if not subject or subject.casefold() == "subject":
            continue
        m = re.search(r"\d+", minutes)
        duration = int(m.group()) if m else None
        if duration is not None and not 15 <= duration <= 480:
            raise SpecError(f"'{subject}' has a duration of {duration} minutes. State it in hours or minutes.")
        items.append({
            "subject": " ".join(subject.split()),
            "groups": [g.strip() for g in re.split(r"[;,]", groups_raw) if g.strip()],
            "duration_minutes": duration,
            "fixed_date": _date(fixed_date, f"fixed date of {subject}"),
            "fixed_session": _match_session(fixed_session, sessions, subject),
            "not_before": _date(not_before, f"earliest date of {subject}"),
            "not_after": _date(not_after, f"latest date of {subject}"),
        })
    return items


def _resolve_groups(items, named_cohorts, notes):
    """One spelling per group; common papers expand to every group; 'CSE' means CSE-A and CSE-B."""
    display = {}
    for name in list(named_cohorts) + [g for item in items for g in item["groups"]]:
        key = _key(name)
        if key and key not in _EVERYONE:
            display.setdefault(key, name.strip())

    expand = {}
    for key, name in display.items():
        child = re.compile(re.escape(name) + r"[\s\-_]+[A-Za-z0-9]{1,2}", re.I)
        children = [k for k, n in display.items() if child.fullmatch(n)]
        if children:
            expand[key] = children
            notes.append(f"Read '{name}' as {', '.join(display[k] for k in children)}.")
    everyone = [name for key, name in display.items() if key not in expand]

    for item in items:
        keys = [_key(g) for g in item["groups"]]
        if not keys or any(k in _EVERYONE for k in keys):
            item["groups"] = list(everyone)
        else:
            resolved = [display[c] for k in keys if k for c in expand.get(k, [k])]
            item["groups"] = list(dict.fromkeys(resolved))


def _merge(items, notes):
    def limits(i):
        return (i["duration_minutes"], i["fixed_date"], i["fixed_session"], i["not_before"], i["not_after"])

    merged = []
    for item in items:
        same_name = [o for o in merged if o["subject"].casefold() == item["subject"].casefold()]
        for other in same_name:
            overlap = not other["groups"] or not item["groups"] or set(other["groups"]) & set(item["groups"])
            if limits(other) != limits(item) and overlap:
                raise SpecError(f"'{item['subject']}' is listed twice with different date/session/duration for "
                                f"the same students. Keep one, or rename them (e.g. '{item['subject']} Paper 2').")
        twin = next((o for o in same_name if limits(o) == limits(item)), None)
        if twin is None:
            merged.append(item)
        elif set(item["groups"]) != set(twin["groups"]):
            twin["groups"] = list(dict.fromkeys(twin["groups"] + item["groups"]))
            notes.append(f"'{twin['subject']}' treated as one common paper for {', '.join(twin['groups'])}. "
                         f"If these are different papers, give them different names.")
    return [ExamItem(**i) for i in merged]


def _choose(ui, from_text, from_model, what, notes):
    if ui not in (None, ""):
        if from_text is not None and from_text != int(ui):
            notes.append(f"Used your dropdown value for {what} ({int(ui)}), though the text says {from_text}.")
        return int(ui)
    if from_text is not None:
        return from_text
    if from_model is not None:
        notes.append(f"{what.capitalize()} read as {from_model} by the language model - please check it.")
    return from_model


def build_spec(requirement_text, options=None):
    """Returns (ExamSpec, notes). options: {min_gap_days, max_per_day, objective}."""
    options = options or {}
    notes = []
    text = requirement_text.strip()
    max_chars = int((rq.REQUEST_TOKEN_CEILING - rq.FIXED_OVERHEAD_TOKENS - rq.MIN_OUTPUT_TOKENS) * rq.CHARS_PER_TOKEN)
    if len(text) > max_chars:
        raise SpecError(f"Your text is {len(text):,} characters; the limit is {max_chars:,}. "
                        f"Generate one exam series at a time.")

    today = date.today().isoformat()
    est_input = rq.FIXED_OVERHEAD_TOKENS + int(len(text) / rq.CHARS_PER_TOKEN)
    max_tokens = max(rq.MIN_OUTPUT_TOKENS, min(rq.MAX_OUTPUT_TOKENS, rq.REQUEST_TOKEN_CEILING - est_input))
    structured = rq._make_llm(max_tokens).with_structured_output(
        _CompactExamSpec, method="json_schema", strict=False, include_raw=True
    )
    out = rq._invoke_with_backoff(structured, _PROMPT.format(today=today) + text)
    parsed = out.get("parsed") if isinstance(out, dict) else out
    if parsed is None:
        raw = out.get("raw") if isinstance(out, dict) else None
        try:
            data = json.loads(rq._strip_fences(getattr(raw, "content", "") or ""))
            parsed = _CompactExamSpec.model_validate({k: v for k, v in data.items() if v is not None})
        except Exception:
            raise SpecError("Couldn't read an exam schedule out of that text. List the window and each subject.")

    sessions = _sessions(parsed.sessions, notes)
    items = _read_rows(parsed.rows, sessions)
    _resolve_groups(items, parsed.cohorts, notes)
    exams = _merge(items, notes)

    start_date = _date(parsed.start_date, "start date")
    end_date = _date(parsed.end_date, "end date")
    if not start_date:
        if not exams or not all(e.fixed_date for e in exams):
            raise SpecError("State the first exam date, e.g. 'Exams start 11 January 2027'.")
        start_date = min(e.fixed_date for e in exams)
        notes.append(f"Window starts at the first pinned date ({start_date}).")
    if end_date and end_date < start_date:
        raise SpecError(f"The end date {end_date} is before the start date {start_date}.")
    if start_date < today:
        notes.append(f"Note: the window starts on {start_date}, which is already past.")

    skip_dates = [d for d in (_date(x, "holiday date") for x in parsed.skip_dates) if d]
    skip_weekdays = []
    for raw in parsed.skip_weekdays:
        word = raw.strip().lower()
        if not word:
            continue
        if word.startswith("weekend"):
            skip_weekdays += ["Saturday", "Sunday"]
        elif word[:3] in rq._DAYS:
            skip_weekdays.append(rq._DAYS[word[:3]])
        else:
            raise SpecError(f"I couldn't read the day off '{raw}'. Use a weekday name.")
    without_study = re.sub(r"study[\s-]+holidays?", " ", text, flags=re.I)
    if re.search(r"\bholidays?\b", without_study, re.I) and not skip_dates and not skip_weekdays:
        raise SpecError("Your text mentions a holiday but I couldn't read which day. "
                        "Write it like 'No exam on 14 January 2027'.")
    sunday_allowed = parsed.sunday_allowed and "sunday" in text.lower()
    if "Sunday" not in skip_weekdays and not sunday_allowed:
        skip_weekdays.append("Sunday")
        notes.append("Assumed: no exams on Sundays.")
    skip_weekdays = list(dict.fromkeys(skip_weekdays))
    if skip_dates:
        notes.append(f"No exams on: {', '.join(skip_dates)}.")

    text_gap, text_cap, mentions_gap = _read_rules(text)
    ui_gap = options.get("min_gap_days")
    if ui_gap in (None, "") and text_gap is None and mentions_gap and not parsed.min_free_days:
        raise SpecError("Your text mentions a gap between exams but I couldn't read how many days. "
                        "Pick it in the 'Free days' dropdown.")
    gap = _choose(ui_gap, text_gap, parsed.min_free_days, "free days between a group's exams", notes)
    cap = _choose(options.get("max_per_day"), text_cap, parsed.max_exams_per_day, "exams per day", notes)
    if gap is None:
        gap = 0
        notes.append("No free days required between exams (none stated).")
    elif gap > 0:
        notes.append(f"Rule applied: at least {gap} free day(s) between a group's exams.")
    if cap is None:
        cap = 1
        notes.append("Assumed: at most 1 exam per group per day.")
    if not 0 <= gap <= 7:
        raise SpecError(f"Free days between exams must be 0 to 7, not {gap}.")
    if not 1 <= cap <= 4:
        raise SpecError(f"Exams per day must be 1 to 4, not {cap}.")
    if gap > 0 and cap > 1:
        cap = 1
        notes.append("Because a free day is required, each group gets only 1 exam on a day.")

    for rule in parsed.unsupported:
        found_gap, found_cap, _ = _read_rules(rule)
        if rule.strip() and found_gap is None and found_cap is None:
            notes.append(f"NOT APPLIED: {rule.strip()}")

    spec = ExamSpec(
        title=parsed.title or "Exam Timetable",
        start_date=start_date, end_date=end_date,
        skip_weekdays=skip_weekdays, skip_dates=skip_dates,
        sessions=sessions, exams=exams,
        min_gap_days=gap, max_per_day=cap,
        objective="spread" if options.get("objective") == "spread" else "compact",
    )
    print(f"[exam_requirements] exams={len(exams)} window={start_date}..{end_date} "
          f"gap={gap} per_day={cap} notes={len(notes)}")
    return spec, notes
