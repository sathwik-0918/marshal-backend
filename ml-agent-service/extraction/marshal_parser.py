"""Deterministic reader for documents written in MARSHAL's own text format:
the "Activity:" / "Entry:" / "Period:" blocks that the "Copy AI instructions"
prompt asks ChatGPT, Gemini or Claude to produce.

That format is already structured, so sending it through an LLM only adds ways
to lose data (chunking, the output-token ceiling, rate limits). This module
reads every block, every time, with no LLM call. parse_marshal_text() returns
None when the text doesn't look like that format; the caller then falls back
to LLM extraction.
"""
import re
from datetime import datetime

from schemas import ExtractedActivityRow, ExtractedReferenceEntry, ScheduleExtraction


_MARKERS = {"activity": "activity", "entry": "entry", "period": "period"}
_UNKNOWN = {"undefined", "n/a", "na", "none", "unknown", "tbd", "tba", "-", "--", "—"}
_DAYS = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday",
         "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}
_WEEKDAY_WORD = re.compile(
    r"\b(mon(?:day)?|tue(?:s(?:day)?)?|wed(?:s|nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?"
    r"|sat(?:urday)?|sun(?:day)?)s?\b")
_FIELD_ALIASES = {
    "type": "type", "activitytype": "type", "category": "type",
    "date": "date", "time": "time", "starttime": "start_time", "endtime": "end_time",
    "durationminutes": "duration", "duration": "duration", "durationmins": "duration",
    "venue": "venue", "location": "venue", "room": "venue",
    "requiredresources": "resources", "resources": "resources",
    "participantemails": "participants", "participants": "participants", "emails": "participants",
    "description": "description",
    "weekday": "weekday", "day": "weekday",
    "startdate": "start_date", "enddate": "end_date",
    "metadata": "metadata",
}
_KEY_LINE = re.compile(r"^([A-Za-z][A-Za-z /&()\-]{0,39}?)\s*:\s*(.*)$")
_CONTEXT_LINE = re.compile(r"^([A-Za-z][^:]{0,60}?)\s*:\s*(.*)$")
_TIME = re.compile(r"(\d{1,2})\s*[:.]\s*(\d{2})\s*([ap]\.?m\.?)?|(\d{1,2})\s*([ap]\.?m\.?)", re.IGNORECASE)
_MIN_VALID_SHARE = 0.8


def _clean(raw: str) -> str:
    """Strip decoration chat AIs add: bullets, bold, code, numbering, table pipes."""
    s = raw.replace("\ufeff", "").replace("\u00a0", " ")
    s = s.replace("**", "").replace("__", "").replace("`", "")
    s = re.sub(r"^\s*(?:[-*•>#|]+\s*)+", "", s)
    s = re.sub(r"^\s*\d{1,3}[.)]\s+(?=[A-Za-z][A-Za-z /&()\-]{0,39}\s*:)", "", s)
    return s.strip().rstrip("|").strip()


def _val(value) -> str:
    text = str(value or "").strip().strip("\"'").strip()
    return "" if text.lower() in _UNKNOWN else text


def _split(value, separators: str) -> list:
    return [p.strip() for p in re.split(separators, str(value or ""))
            if p.strip() and p.strip().lower() not in _UNKNOWN]


def _ymd(year, month, day) -> str:
    try:
        return datetime(int(year), int(month), int(day)).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _norm_date(value) -> str:
    s = _val(value)
    if not s:
        return ""
    s = re.sub(r"(?i)^(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?\b[.,]?\s*", "", s)
    s = re.sub(r"(?i)\s*\([a-z]+day\)\s*$", "", s)
    s = re.sub(r"(?i)(?<=\d)(?:st|nd|rd|th)\b", "", s)
    s = re.sub(r"(?i)\bsept\b", "Sep", s)
    s = re.sub(r"(?i)\b(jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)\.", r"\1", s)
    s = re.sub(r"(?i)\bof\s+", "", s).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return _ymd(*s.split("-"))
    m = re.fullmatch(r"(\d{4})[/.](\d{1,2})[/.](\d{1,2})", s)
    if m:
        return _ymd(m.group(1), m.group(2), m.group(3))
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", s)
    if m:  # day-first (the Indian convention), month-first only if that is impossible
        return _ymd(m.group(3), m.group(2), m.group(1)) or _ymd(m.group(3), m.group(1), m.group(2))
    for fmt in ("%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%d-%b-%Y", "%d-%B-%Y",
                "%d %b, %Y", "%d %B, %Y", "%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""



def _clock(token) -> str:
    m = _TIME.search(str(token or ""))
    if not m:
        return ""
    if m.group(1) is not None:
        hour, minute, suffix = int(m.group(1)), int(m.group(2)), m.group(3) or ""
    else:
        hour, minute, suffix = int(m.group(4)), 0, m.group(5) or ""
    suffix = suffix.lower().replace(".", "")
    if suffix == "pm" and hour < 12:
        hour += 12
    if suffix == "am" and hour == 12:
        hour = 0
    return f"{hour:02d}:{minute:02d}" if 0 <= hour < 24 and 0 <= minute < 60 else ""


def _clock_tokens(value) -> list:
    return [m.group(0) for m in _TIME.finditer(_val(value))]

_RANGE = re.compile(
    r"(?<![\d:.])(\d{1,2})(?:\s*[:.]\s*(\d{2}))?\s*([ap]\.?m\.?)?\s*(?:-|–|—|\bto\b|\btill\b|\buntil\b)\s*"
    r"(\d{1,2})(?:\s*[:.]\s*(\d{2}))?\s*([ap]\.?m\.?)?(?![\d:])", re.IGNORECASE)

def _to_clock(hour, minute, suffix) -> str:
    hour, minute = int(hour), int(minute or 0)
    if suffix == "pm" and hour < 12:
        hour += 12
    if suffix == "am" and hour == 12:
        hour = 0
    return f"{hour:02d}:{minute:02d}" if 0 <= hour < 24 and 0 <= minute < 60 else ""
def _time_range(value):
    """(start, end). "2:00 - 4:00 PM" means both are PM; "11:00 - 1:00 PM" starts in the morning."""
    text = _val(value)
    m = _RANGE.search(text)
    if m and any(m.group(i) for i in (2, 3, 5, 6)):
        h1, m1, s1, h2, m2, s2 = m.groups()
        s1, s2 = ((x or "").lower().replace(".", "") for x in (s1, s2))
        flip = {"am": "pm", "pm": "am"}
        start, end = _to_clock(h1, m1, s1), _to_clock(h2, m2, s2)
        if s2 and not s1 and int(h1) <= 12:
            start = _to_clock(h1, m1, s2)
            if start >= end:
                start = _to_clock(h1, m1, flip[s2])
        elif s1 and not s2 and int(h2) <= 12:
            end = _to_clock(h2, m2, s1)
            if end <= start:
                end = _to_clock(h2, m2, flip[s1])
        if start and end:
            return start, end
    tokens = _clock_tokens(text)
    return (_clock(tokens[0]) if tokens else "", _clock(tokens[1]) if len(tokens) > 1 else "")
def _separate_times(f):
    s, e = _val(f.get("start_time", "")), _val(f.get("end_time", ""))
    return _time_range(f"{s} - {e}") if s and e else (_clock(s), _clock(e))



def _minutes_between(start: str, end: str):
    sh, sm = map(int, start.split(":"))
    eh, em = map(int, end.split(":"))
    diff = (eh * 60 + em) - (sh * 60 + sm)
    return diff if diff > 0 else None


def _parse_duration(value):
    s = _val(value).lower()
    if not s:
        return None
    clock = re.fullmatch(r"(\d{1,2}):([0-5]\d)\s*(?:h|hr|hrs|hours)?", s)
    if clock:
        return int(clock.group(1)) * 60 + int(clock.group(2)) or None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:hours?|hrs?|h)(?![a-z])"
                  r"(?:\s*(?:and\s+|,\s*)?(\d+)\s*(?:minutes?|mins?|m)(?![a-z])|(?<=h)(\d{2})(?!\d))?", s)
    if m:
        return int(round(float(m.group(1)) * 60)) + int(m.group(2) or m.group(3) or 0)
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if m and float(m.group(1)) > 0:
        return int(round(float(m.group(1))))
    return None



def _norm_weekday(value) -> str:
    found = {_DAYS[t[:3]] for t in _WEEKDAY_WORD.findall(_val(value).lower())}
    return found.pop() if len(found) == 1 else ""  # "Mon-Fri" is ambiguous: never guess



def _keep_raw(extras: list, label: str, raw, parsed) -> None:
    text = _val(raw)
    if text and not parsed:
        extras.append(f"{label} (as written): {text}")


def _leftovers(block: dict, used: set) -> list:
    return [f"{name}: {_val(value)}" for name, value in block["fields"].items()
            if name not in used and _val(value)]


def _read_blocks(text: str):
    context, notes, blocks = [], [], []
    current = None
    in_notes = False
    prev_blank = True
    for raw in text.splitlines():
        line = _clean(raw)
        if not line:
            prev_blank = True
            if current is not None:
                current["last"] = None
            continue
        m = _KEY_LINE.match(line)
        key = re.sub(r"[^a-z]", "", m.group(1).lower()) if m else ""
        value = m.group(2).strip() if m else ""
        if key in _MARKERS:
            current = {"kind": _MARKERS[key], "title": value, "fields": {}, "extras": [], "last": "title"}
            blocks.append(current)
            in_notes = False
        elif key in ("notes", "note") and (prev_blank or _val(value) == ""):
            in_notes = True
            current = None
            if _val(value):
                notes.append(value)
        elif in_notes:
            notes.append(line)
        elif current is None:
            context.append(line)
        elif key in _FIELD_ALIASES:
            name = _FIELD_ALIASES[key]
            current["fields"][name] = value
            current["last"] = name
        elif m:
            current["extras"].append(f"{m.group(1).strip()}: {value}".strip())
            current["last"] = None
        elif current["last"] == "title":
            current["title"] = (current["title"] + " " + line).strip()
        elif current["last"]:
            fields = current["fields"]
            fields[current["last"]] = (fields.get(current["last"], "") + " " + line).strip()
        else:
            current["extras"].append(line)
        prev_blank = False
    return context, blocks, notes


def _looks_valid(block: dict) -> bool:
    fields = block["fields"]
    if block["kind"] == "activity":
        return any(k in fields for k in ("date", "time", "start_time", "duration", "venue", "type"))
    if block["kind"] == "entry":
        return "weekday" in fields
    return any(k in fields for k in ("start_date", "end_date", "date"))


def _activity_confidence(date: str, start: str, duration) -> str:
    """Confidence follows what was actually parsed, never a blanket 'high'."""
    if not date or not start:
        return "low"      # cannot be placed on the calendar - the preview must flag it
    if duration is None:
        return "medium"   # placeable, but its length is unknown
    return "high"


def _activity_row(block: dict) -> ExtractedActivityRow:
    f, extras = block["fields"], list(block["extras"])
    date_raw, time_raw = _val(f.get("date", "")), _val(f.get("time", ""))
    inline = re.match(r"^(\d{4}-\d{2}-\d{2})[T\s]+(\S.*)$", date_raw)
    if inline:
        date_raw, time_raw = inline.group(1), time_raw or inline.group(2)
    date = _norm_date(date_raw)
    start, end = _time_range(time_raw)
    other_start, other_end = _separate_times(f)
    start, end = start or other_start, end or other_end
    duration = _parse_duration(f.get("duration", ""))
    if duration is None and start and end:
        duration = _minutes_between(start, end)
    _keep_raw(extras, "Date", date_raw, date)
    _keep_raw(extras, "Time", time_raw or f.get("start_time", ""), start)
    extras += _leftovers(block, {"type", "date", "time", "start_time", "end_time", "duration",
                                 "venue", "resources", "participants", "description"})
    description = " | ".join(p for p in [_val(f.get("description", ""))] + extras if p)
    return ExtractedActivityRow(
        title=block["title"].strip(),
        activity_type=(_val(f.get("type", "")) or "session").lower(),
        date=date, time=start, duration_minutes=duration,
        venue=_val(f.get("venue", "")), description=description,
        participant_references=_split(f.get("participants", ""), r"[;,]"),
        required_resources=_split(f.get("resources", ""), r";"),
        confidence=_activity_confidence(date, start, duration),
    )



def _entry_row(block: dict) -> ExtractedReferenceEntry:
    f, extras = block["fields"], list(block["extras"])
    weekday = _norm_weekday(f.get("weekday", ""))
    start, end = _separate_times(f)
    if not start and f.get("time"):
        time_start, time_end = _time_range(f["time"])
        start, end = time_start, end or time_end
    _keep_raw(extras, "Weekday", f.get("weekday", ""), weekday)
    _keep_raw(extras, "Start time", f.get("start_time", ""), start)
    _keep_raw(extras, "End time", f.get("end_time", ""), end)
    extras += _leftovers(block, {"weekday", "start_time", "end_time", "time", "venue", "metadata", "description"})
    return ExtractedReferenceEntry(
        title=block["title"].strip(), entry_type="recurring_weekly",
        description=_val(f.get("description", "")),
        weekday=weekday or None, start_time=start or None, end_time=end or None,
        venue=_val(f.get("venue", "")),
        metadata=_split(f.get("metadata", ""), r";") + extras,
    )



def _period_row(block: dict) -> ExtractedReferenceEntry:
    f, extras = block["fields"], list(block["extras"])
    start = _norm_date(f.get("start_date", "")) or _norm_date(f.get("date", ""))
    end_raw = _val(f.get("end_date", ""))
    end = _norm_date(end_raw) if end_raw else start  # only a MISSING end means one day
    _keep_raw(extras, "Start date", f.get("start_date", ""), start)
    _keep_raw(extras, "End date", end_raw, end)
    extras += _leftovers(block, {"start_date", "end_date", "date", "description", "metadata", "venue"})
    return ExtractedReferenceEntry(
        title=block["title"].strip(), entry_type="date_range",
        description=_val(f.get("description", "")),
        start_date=start or None, end_date=end or None,
        venue=_val(f.get("venue", "")),
        metadata=_split(f.get("metadata", ""), r";") + extras,
    )



def _short(text, limit: int = 48) -> str:
    s = (text or "untitled").strip()
    return s if len(s) <= limit else s[: limit - 1] + "?"


def _incomplete_records(activities: list, references: list) -> list:
    """One readable line per record that is missing something the importer needs."""
    problems = []
    for a in activities:
        missing = [label for label, value in (("date", a.date), ("time", a.time),
                                              ("duration", a.duration_minutes)) if not value]
        if missing:
            problems.append(f"'{_short(a.title)}' (missing {', '.join(missing)})")
    for r in references:
        if r.entry_type == "recurring_weekly" and not r.weekday:
            problems.append(f"'{_short(r.title)}' (missing weekday)")
        elif r.entry_type == "date_range":
            if not r.start_date:
                problems.append(f"'{_short(r.title)}' (missing start date)")
            elif not r.end_date:
                problems.append(f"'{_short(r.title)}' (end date unreadable)")
            elif r.end_date < r.start_date:
                problems.append(f"'{_short(r.title)}' (ends before it starts)")
    return problems



def _infer_type(activities: list, references: list) -> str:
    if references and not activities:
        if any(m.lower().startswith("menu") for r in references for m in r.metadata):
            return "Hostel / Mess Menu"
        if all(r.entry_type == "date_range" for r in references):
            return "Academic Calendar / Date Ranges"
        return "Class Timetable"
    if activities and not references:
        blobs = [f"{a.activity_type} {a.title}".lower() for a in activities]
        exams = sum(1 for b in blobs if "exam" in b)
        if exams and exams >= len(blobs) / 2:
            return "Exam Timetable"
        for kind, words in (("CRT / Training Program", r"crt|aptitude|soft skills|placement training"),
                            ("Project / Work Schedule", r"milestone|task|sprint|deliverable"),
                            ("Cultural / College Events", r"dance|music|drama|skit|singing|cultural|inauguration")):
            if sum(bool(re.search(rf"\b(?:{words})\b", b)) for b in blobs) * 2 >= len(blobs):
                return kind
        sports = sum(1 for b in blobs if _SPORT_WORDS.search(b))
        if sports and sports * 3 >= len(blobs):
            return "Sports / Event Schedule"
        return "Event Schedule"
    return "Mixed Schedule"



_SPORT_WORDS = re.compile(r"\b(?:match|tournament|finals?|semi ?final|quarter ?final|league|cricket|football|volleyball|"
                          r"basketball|badminton|kabaddi|kho ?kho|chess|carrom|athletics|relay|throwball|table tennis|sports?)\b")


def _read_context(lines: list) -> dict:
    found = {"org_name": "", "department": "", "academic_term": "", "location": ""}
    for line in lines:
        m = _CONTEXT_LINE.match(line)
        if not m:
            continue
        label, value = m.group(1).lower(), _val(m.group(2))
        if not value:
            continue
        if re.search(r"organi|college|institut|universit", label):
            field = "org_name"
        elif re.search(r"depart|branch", label):
            field = "department"
        elif re.search(r"academic|term|semester|year", label):
            field = "academic_term"
        elif re.search(r"location|city|campus|place", label):
            field = "location"
        else:
            continue
        found[field] = found[field] or value
    return found


def parse_marshal_text(text: str):
    """Returns a ScheduleExtraction, or None if this isn't MARSHAL-format text."""
    context, blocks, notes = _read_blocks(text)
    if not blocks:
        return None
    valid = sum(1 for b in blocks if _looks_valid(b))
    if valid == 0 or valid < _MIN_VALID_SHARE * len(blocks):
        return None
    if len(context) > 25 or sum(len(c) for c in context) > 2000:
        return None
    activities = [_activity_row(b) for b in blocks if b["kind"] == "activity"]
    references = [_entry_row(b) if b["kind"] == "entry" else _period_row(b)
                  for b in blocks if b["kind"] in ("entry", "period")]
    parts = []
    invalid = len(blocks) - valid
    if invalid:
        parts.append(f"{invalid} block(s) in this file didn't match the MARSHAL format cleanly.")
    problems = _incomplete_records(activities, references)
    if problems:
        shown = "; ".join(problems[:6]) + (f"; and {len(problems) - 6} more" if len(problems) > 6 else "")
        parts.append(f"{len(problems)} record(s) are incomplete and will be held back until fixed in the preview: {shown}.")
    if parts:
        parts.append("Check them before creating the schedule.")
    warning = " ".join(parts)
    return ScheduleExtraction(
        detected_schedule_type=_infer_type(activities, references),
        activities=activities, reference_entries=references,
        additional_notes="\n".join(n for n in (_val(x) for x in notes) if n),
        extraction_warning=warning,
        **_read_context(context),
    )
