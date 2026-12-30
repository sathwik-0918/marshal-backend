import json
import os
import re
import time

from langchain_groq import ChatGroq
import progress
from pydantic import BaseModel, Field

from schemas import DayStructure, GenerationSpec, SessionRequirement
from .people import split_people

GROQ_API_KEY = os.getenv("GROQ_API_KEY")

# This org allows 8000 tokens per request, input plus reserved output. Output
# room is computed from the actual input size instead of a fixed max_tokens,
# so a longer input trades output headroom for input rather than tripping a 413.
# Raise LLM_TOKENS_PER_REQUEST on a paid Groq plan to read longer requirements in one go.
REQUEST_TOKEN_CEILING = int(os.getenv("LLM_TOKENS_PER_REQUEST") or 7600)
FIXED_OVERHEAD_TOKENS = 1550
CHARS_PER_TOKEN = 3.0
MIN_OUTPUT_TOKENS = 2000
MAX_OUTPUT_TOKENS = 4000
REPAIR_OUTPUT_TOKENS = 1800

_DAYS = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday",
         "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}
_KINDS = {"class": "class", "lecture": "class", "theory": "class",
          "lab": "lab", "practical": "lab", "special": "special"}


class CompactSpec(BaseModel):
    title: str = ""
    working_days: list[str] = Field(default_factory=list)
    period_start_times: list[str] = Field(default_factory=list)
    period_length_minutes: int = 50
    sections: list[str] = Field(default_factory=list)
    section_rooms: list[str] = Field(default_factory=list)
    class_daily_cap_minutes: int = 0
    lab_daily_cap_minutes: int = 0
    rows: list[str] = Field(default_factory=list)
    lab_rooms: list[str] = Field(default_factory=list)
    lab_windows: list[str] = Field(default_factory=list)
    max_continuous_periods: int = 0


class RowsOnly(BaseModel):
    rows: list[str] = Field(default_factory=list)


_PROMPT = (
    "Extract a weekly timetable requirement from the text below.\n\n"
    "Return ONE JSON object (never an array) with:\n"
    "- title: short name for the timetable\n"
    "- working_days: the weekdays it runs\n"
    "- period_start_times: HH:MM (24-hour) start of EVERY teaching period, in order, EXCLUDING "
    "lunch. Lunch is a break between two periods, never a period itself, even when the text "
    "writes it as 'X to Y' like the periods. Example: '9:50-10:40, 10:40-11:30, 11:30-12:20, "
    "12:20-1:10, lunch 1:10-1:50, 1:50-2:40, 2:40-3:30, 3:30-4:20' gives exactly 7 periods: "
    "09:50,10:40,11:30,12:20,13:50,14:40,15:30. Never repeat a start time.\n"
    "- period_length_minutes\n"
    "- sections: every section label the text describes, even if their subjects are listed together\n"
    "- section_rooms: each section's usual classroom as 'A=AV:402', empty list if none\n"
    "- In rows, when a subject has the same teacher, room, length and count for several sections, "
    "write ONE row with their labels joined by commas (A,C,D). Use the short label (A, not CSM A). "
    "Leave venue empty for a kind=class row held in the section's usual classroom.\n"
    "- class_daily_cap_minutes, lab_daily_cap_minutes: a daily limit the text states for subjects or labs in general, in minutes (convert hours or periods). A limit for all subjects fills both. 0 if none\n"
    "- rows: one string per distinct subject/activity PER SECTION, exactly 8 fields separated "
    "by '|':\n"
    "  section|subject|kind|minutes|weekly_count|faculty|venue|daily_cap_minutes\n"
    "  section = label as written (A, B, C...), or empty if the text describes only one "
    "section; kind = class (one period), lab (long practical) or special (research, sports, "
    "seminar, VAP...); minutes = length of ONE occurrence; weekly_count = times per week, read "
    "precisely; faculty = EVERY teacher of that row, main teacher first and then any assistant, co-teacher or second lecturer, separated by ';' (never drop one, no role words), or empty; venue = a specific room or lab only "
    "if stated, else empty; daily_cap_minutes = a per-day limit for this subject only if "
    "explicitly stated, else empty.\n"
    "  Example row: C|Machine Learning|class|50|5|Mrs. Anitha||\n"
    "  A split count such as '5 classes (4 theory + 1 assignment/tutorial)' is TWO rows: the subject with 4 and "
    "'<subject> Assignment/Tut' with 1, same teacher. If every theory subject gets such a period, add that second "
    "row for each theory subject of each section.\n"
    "- lab_rooms: lab rooms to choose from when the text offers several labs for the lab sessions; leave a lab row's "
    "venue empty then\n"
    "- lab_windows: only if the text limits when labs can be held: one string each as "
    "section|subject|days|from HH:MM|to HH:MM|room, days joined by ',', leave a part empty if it applies to all\n"
    "- max_continuous_periods: most periods in a row a teacher may teach, if stated, else 0\n\n"
    "Rules: write a row for EVERY subject of EVERY section - never stop early, "
    "never skip a section because it looks similar to another. Put all sections in "
    "the same rows list. Use the same full subject name for the same subject in every "
    "section, and write each person's name identically every time. Use only what the text "
    "states - never invent counts, durations, names or rooms; leave a field empty rather "
    "than guessing.\n\n"
    "Text:\n"
)

_REPAIR_PROMPT = (
    "The text below describes timetable requirements for several sections. For Section "
    "{section}, only these subjects were found so far: {have}.\n"
    "Find every OTHER subject or activity the text describes for Section {section} and "
    "return them as rows in this exact 8-field format (section field = {section}):\n"
    "section|subject|kind|minutes|weekly_count|faculty|venue|daily_cap_minutes\n"
    "Do NOT repeat subjects already listed. If there are none, return an empty list. "
    "Never invent anything the text doesn't state.\n\n"
    "Text:\n"
)


def _make_llm(max_tokens, retries=3, timeout=None):
    return ChatGroq(
        api_key=GROQ_API_KEY, model=os.getenv("LLM_MODEL", "openai/gpt-oss-120b"), temperature=0,
        max_tokens=max_tokens, reasoning_effort="low", max_retries=retries, timeout=timeout,
    )


def _retry_after_seconds(message):
    if "Request too large" in message:
        return None  # permanent for this request size - waiting won't change it
    if "rate_limit_exceeded" not in message and "429" not in message:
        return None
    m = re.search(r"try again in\s+(?:(\d+)m)?([\d.]+)(ms|s)", message)
    if not m:
        return None
    seconds = float(m.group(2)) / (1000 if m.group(3) == "ms" else 1)
    return int(m.group(1) or 0) * 60 + seconds


def _invoke_with_backoff(structured_llm, prompt, attempts=5, max_wait=None):
    for attempt in range(attempts):
        progress.step("Understanding what you wrote")
        try:
            return structured_llm.invoke(prompt)
        except Exception as error:
            wait = _retry_after_seconds(str(error))
            if wait is None or attempt == attempts - 1 or (max_wait is not None and wait > max_wait):
                raise
            print(f"[requirement_extractor] rate limited, waiting {wait:.0f}s before retry")
            progress.step("Waiting for the free AI limit to reset")
            time.sleep(min(wait + 1, 45))


def _strip_fences(text):
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.strip("`").strip()
        if t.lower().startswith("json"):
            t = t[4:].strip()
    return t


def _norm_time(value):
    m = re.search(r"(\d{1,2})\s*[:.\-]\s*(\d{2})\s*([ap]m)?", str(value or ""), re.I)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    suffix = (m.group(3) or "").lower()
    if suffix == "pm" and h < 12:
        h += 12
    if suffix == "am" and h == 12:
        h = 0
    if not (0 <= h < 24 and 0 <= mi < 60):
        return None
    return f"{h:02d}:{mi:02d}"


def _norm_section(label):
    s = re.sub(r"^\s*(section|sec\.?|batch|group)\s*[-:]?\s*", "", str(label or ""), flags=re.I).strip()
    return s.upper() if len(s) <= 3 else s


def _subject_key(name):
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def _parse_rows(rows, period_len, everyone=()):
    sessions, notes, seen = [], [], set()
    for raw in _expand(rows, everyone):
        line = str(raw).strip().strip("`").strip()
        if "|" not in line:
            continue
        parts = [p.strip() for p in line.split("|")]
        parts += [""] * (8 - len(parts))
        section, subject, kind, minutes, count, faculty, venue, cap = parts[:8]
        if subject.lower() == "subject" or section.lower() == "section":
            continue  # a header row the model echoed
        m, c = re.search(r"\d+", minutes), re.search(r"\d+", count)
        if not subject or not m or not c:
            notes.append(f"Skipped a row I couldn't read: {line[:70]}")
            continue
        duration, weekly = int(m.group()), int(c.group())
        if duration <= 0 or weekly <= 0:
            continue
        section = _norm_section(section)
        resolved_kind = _KINDS.get(kind.lower()) or ("class" if duration <= period_len else "special")
        key = (section.lower(), _subject_key(subject), resolved_kind, duration)
        if key in seen:
            # The same subject listed again with a bigger count: keep the bigger one, never drop it silently.
            for n, old in enumerate(sessions):
                if (old.section.lower(), _subject_key(old.subject_name), old.session_kind, old.duration_minutes) == key:
                    if weekly > old.weekly_count:
                        sessions[n] = old.model_copy(update={"weekly_count": weekly})
            continue
        seen.add(key)
        cap_match = re.search(r"\d+", cap)
        sessions.append(SessionRequirement(
            subject_name=subject, session_kind=resolved_kind, duration_minutes=duration,
            weekly_count=weekly, faculty=split_people(faculty),
            max_same_day_minutes=int(cap_match.group()) if cap_match else None,
            section=section, venue=venue,
        ))
    theory = {(s.section, _subject_key(s.subject_name)) for s in sessions if s.session_kind != "lab"}
    sessions = [s.model_copy(update={"subject_name": f"{s.subject_name} Lab"})
                if s.session_kind == "lab" and (s.section, _subject_key(s.subject_name)) in theory else s
                for s in sessions]
    return sessions, notes


def _resolve_section_labels(sessions, notes):
    """An unlabeled session used to silently become an invisible extra section."""
    labels = {s.section for s in sessions if s.section}
    unlabeled = [s for s in sessions if not s.section]
    if not unlabeled or not labels:
        return sessions
    if len(labels) == 1:
        only = next(iter(labels))
        return [s if s.section else s.model_copy(update={"section": only}) for s in sessions]
    names = ", ".join(s.subject_name for s in unlabeled[:4])
    notes.append(f"{len(unlabeled)} row(s) had no section label and were left out ({names}"
                 f"{'...' if len(unlabeled) > 4 else ''}). Name the section next to each subject if they matter.")
    return [s for s in sessions if s.section]


def _section_sizes(sessions):
    sizes = {}
    for s in sessions:
        if s.section:
            sizes.setdefault(s.section, set()).add(_subject_key(s.subject_name))
    return sizes


def _incomplete_sections(sessions):
    sizes = _section_sizes(sessions)
    if len(sizes) < 2:
        return []
    largest = max(len(v) for v in sizes.values())
    return [sec for sec, subs in sizes.items() if len(subs) < max(2, 0.7 * largest)]


def _repair_section(text, section, sessions, period_len, notes):
    have = sorted({s.subject_name for s in sessions if s.section == section})
    prompt = _REPAIR_PROMPT.format(section=section, have="; ".join(have) or "none") + text
    try:
        structured = _make_llm(REPAIR_OUTPUT_TOKENS).with_structured_output(RowsOnly, method="json_schema", strict=False)
        out = _invoke_with_backoff(structured, prompt)
    except Exception as error:
        print(f"[requirement_extractor] repair read for section {section} failed: {error}")
        return sessions
    new_sessions, parse_notes = _parse_rows(out.rows, period_len)
    notes.extend(parse_notes)
    existing = {_subject_key(s.subject_name) for s in sessions if s.section == section}
    added = []
    for s in new_sessions:
        if s.section and s.section != section:
            continue
        s = s if s.section else s.model_copy(update={"section": section})
        if _subject_key(s.subject_name) in existing:
            continue
        existing.add(_subject_key(s.subject_name))
        added.append(s)
    if added:
        notes.append(f"Section {section} first came back with only {len(have)} subjects, so I re-read "
                     f"your text for it and found {len(added)} more.")
    return sessions + added


def _recover_compact(raw_message):
    data = json.loads(_strip_fences(getattr(raw_message, "content", "") or ""))
    items = [i for i in (data if isinstance(data, list) else [data]) if isinstance(i, dict)]
    if not items:
        raise ValueError("Unrecognized output shape from the model")
    first = items[0]
    return CompactSpec(
        title=str(first.get("title") or ""),
        working_days=[str(d) for d in (first.get("working_days") or [])],
        period_start_times=[str(t) for t in (first.get("period_start_times") or [])],
        period_length_minutes=int(first.get("period_length_minutes") or 50),
        sections=[str(s) for s in (first.get("sections") or [])],
        section_rooms=[str(s) for s in (first.get("section_rooms") or [])],
        class_daily_cap_minutes=int(first.get("class_daily_cap_minutes") or 0),
        lab_rooms=[str(r) for r in first.get("lab_rooms") or []],
        lab_windows=[str(w) for w in first.get("lab_windows") or []],
        max_continuous_periods=int(first.get("max_continuous_periods") or 0),
        lab_daily_cap_minutes=int(first.get("lab_daily_cap_minutes") or 0),
        rows=[str(r) for item in items for r in (item.get("rows") or [])],
    )


def _call_compact(text, only=None):
    prompt = _PROMPT
    if only is not None:
        ask = f"Return rows ONLY for section(s) {', '.join(only)}." if only else "Return an empty rows list."
        prompt = prompt.replace("Text:\n", f"IMPORTANT: {ask} Fill every other field as usual.\n\nText:\n")
    est_input = FIXED_OVERHEAD_TOKENS + int(len(text) / CHARS_PER_TOKEN)
    max_tokens = max(MIN_OUTPUT_TOKENS, min(MAX_OUTPUT_TOKENS, REQUEST_TOKEN_CEILING - est_input))
    structured = _make_llm(max_tokens).with_structured_output(CompactSpec, method="json_schema", strict=False, include_raw=True)
    out = _invoke_with_backoff(structured, prompt + text)
    parsed = out.get("parsed") if isinstance(out, dict) else out
    if parsed is not None:
        return parsed
    print(f"[requirement_extractor] schema parse failed ({out.get('parsing_error')}) - recovering from raw output")
    return _recover_compact(out["raw"])


SECTIONS_PER_READ = 3
SINGLE_READ_CHARS = 9000
_HEADING = re.compile(r"^(#*)\s*(?:\d+[.)]\s*)?(.*)$")
_SECTION_HEAD = re.compile(r"^section\s+([A-Z]|\d{1,2})\b(?!\s*(?:,|&|and\b|to\b))", re.I)


def _max_chars():
    return int((REQUEST_TOKEN_CEILING - FIXED_OVERHEAD_TOKENS - MIN_OUTPUT_TOKENS) * CHARS_PER_TOKEN)


def _tidy(text):
    """Drops formatting that costs reading room and carries no information."""
    lines = []
    for line in text.replace("**", "").splitlines():
        line = re.sub(r"[ \t]+", " ", line).strip()
        if not line or re.fullmatch(r"[|:\-\s=_*]+", line):
            continue
        if line.startswith("|"):
            line = re.sub(r"\s*\|\s*", "|", line).strip("|")
        lines.append(line)
    return "\n".join(lines)


def _split_sections(text):
    """(shared lines, {label: that section's lines}), following 'Section X' headings."""
    shared, blocks, current, level = [], {}, None, 0
    for line in text.splitlines():
        heading = _HEADING.match(line)
        marks, rest = heading.groups() if heading else ("", line)
        found = _SECTION_HEAD.match(rest) if len(rest) <= 80 else None
        if found:
            if found[1].upper() != current:
                current, level = found[1].upper(), len(marks)
        elif marks and len(marks) <= level:
            current = None
        (blocks.setdefault(current, []) if current else shared).append(line)
    if blocks and level == 0:  # plain text: shared rules may sit after the last section
        shared = shared + list(blocks.values())[-1]
    return shared, blocks


def _expand(rows, everyone=()):
    """'A,C,D|DAA|...' means one row each for A, C and D."""
    out = []
    for raw in rows:
        line = str(raw).strip().strip("`").strip()
        head, bar, rest = line.partition("|")
        if head.strip().lower() in ("all", "all sections"):
            labels = list(everyone)
        else:
            labels = [p for p in re.split(r"\s*(?:[,&+/]|\band\b)\s*", head.strip()) if p]
        out += [f"{label}|{rest}" for label in labels] if bar and len(labels) > 1 else [line]
    return out


def _read_part(text, labels):
    """Rows for these sections. Halves the request if the reply would not fit."""
    try:
        return _call_compact(text, only=labels)
    except Exception as error:
        if len(labels) < 2 or _retry_after_seconds(str(error)) is not None:
            raise
        half = len(labels) // 2
        first, second = _read_part(text, labels[:half]), _read_part(text, labels[half:])
        first.rows += second.rows
        first.section_rooms += second.section_rooms
        return first


def _read_all(text, notes):
    shared, blocks = _split_sections(text) if len(text) > SINGLE_READ_CHARS else ([], {})
    if len(blocks) > 1:
        labels, result = list(blocks), None
        for i in range(0, len(labels), SECTIONS_PER_READ):
            chunk = labels[i:i + SECTIONS_PER_READ]
            own = "\n".join(line for k in chunk for line in blocks[k])
            # "Section D: same as Section A" needs A's text too.
            cited = {m.upper() for m in re.findall(r"\bsection\s+([A-Z]|\d{1,2})\b", own, re.I)}
            part = "\n".join(shared + [line for k in labels if k in chunk or k in cited for line in blocks[k]])
            if len(part) > _max_chars():
                notes.append(f"The text for sections {', '.join(chunk)} is too long and was cut. Shorten the shared rules.")
            compact = _read_part(part[:_max_chars()], chunk)
            if result is None:
                result = compact
            else:
                result.rows += compact.rows
                result.section_rooms += compact.section_rooms
                result.lab_rooms += compact.lab_rooms
                result.lab_windows += compact.lab_windows
                result.max_continuous_periods = result.max_continuous_periods or compact.max_continuous_periods
        result.sections = labels
        return result

    if len(text) > _max_chars():
        notes.append("Your text is too long and the end was not read. Give each section its own 'Section A' heading.")
        text = text[:_max_chars()]
    try:
        compact = _call_compact(text)
    except Exception as error:
        if _retry_after_seconds(str(error)) is not None:
            raise
        compact = _call_compact(text, only=[])
        compact.rows = []
        if len(compact.sections) < 2:
            raise
    labels = list(dict.fromkeys(l for l in map(_norm_section, compact.sections) if l))
    if len(labels) > 1:
        have = {_norm_section(r.split("|")[0]) for r in _expand(compact.rows, labels)}
        missing = [l for l in labels if l not in have]
        for i in range(0, len(missing), SECTIONS_PER_READ):
            compact.rows += _read_part(text, missing[i:i + SECTIONS_PER_READ]).rows
    return compact


def friendly_error(error):
    detail = str(error)
    if "max completion tokens" in detail or "Request too large" in detail:
        return ("This is more than MARSHAL can read in one go. Give each section its own heading, "
                "like 'Section A', and write shared rules only once.")
    if "rate_limit" in detail or "429" in detail:
        return "The AI reading service has reached its free limit for now. Wait a little and try again."
    return "Couldn't generate a timetable from this. Try stating weekly counts and durations more explicitly."


_SPLIT = re.compile(r"(\d)\s*(?:theory|lectures?|classes?)(?:\s+classes?)?\s*(?:\+|&|and|plus)\s*(\d)\s*"
                    r"(?:class(?:es)?\s*(?:of|for)?\s*)?(?:assignment|tutorial|tut\b)", re.I)
_EACH = re.compile(r"\b(?:each|every|all)\b[^.\n]{0,90}?\b(?:theory|subjects?)\b[^.\n]{0,90}?\b(?:assignment|tutorial)", re.I)
_TUT = re.compile(r"assignment|tutorial|\btut\b", re.I)


def _own_words(text, subject):
    """The pieces of the request that talk about this subject, by name or initials."""
    words = re.findall(r"[A-Za-z0-9]+", subject)
    initials = "".join(w[0] for w in words if w.lower() not in ("and", "of", "the")).lower()
    found = []
    for piece in re.split(r"[\n;]|,(?![^()\n]*\))", text):
        named = _subject_key(subject) in _subject_key(piece)
        if named or (len(initials) > 1 and re.search(rf"\b{initials}\b", piece, re.I)):
            found.append(piece)
    return found


def _add_tutorials(text, sessions, notes):
    """'4 theory + 1 assignment tutorial' must never lose the tutorial period."""
    splits = [(int(a), int(b)) for a, b in _SPLIT.findall(text)]
    general = bool(_EACH.search(text))
    if not splits and not general:
        return sessions
    done = {(s.section, _subject_key(_TUT.sub("", s.subject_name))) for s in sessions if _TUT.search(s.subject_name)}
    out, added = [], []
    for s in sessions:
        out.append(s)
        name = s.subject_name
        if s.session_kind != "class" or _TUT.search(name) or (s.section, _subject_key(name)) in done:
            continue
        pieces = _own_words(text, name)
        said = [(int(a), int(b)) for piece in pieces for a, b in _SPLIT.findall(piece)]
        if pieces and not said and not general and any(re.search(r"\d", p) for p in pieces):
            continue  # this subject's own line gives a plain count
        choices = said or splits
        theory, extra = next((c for c in choices if s.weekly_count == sum(c)), (0, 0))
        if extra:
            out[-1] = s.model_copy(update={"weekly_count": theory})
        else:
            extra = next((b for a, b in choices if a == s.weekly_count), 1 if general and not choices else 0)
        if extra:
            out.append(s.model_copy(update={"subject_name": f"{name} Assignment/Tut", "weekly_count": extra,
                                            "max_same_day_minutes": None}))
            added.append(f"{name} ({s.section})" if s.section else name)
    if added:
        notes.append(f"Kept a separate Assignment/Tut period for: {', '.join(added[:12])}"
                     f"{' and more' if len(added) > 12 else ''}.")
    return out


def _college_minutes(value, default):
    """'1:50' on a timetable means the afternoon."""
    clock = _norm_time(value) if value else None
    if not clock:
        return default
    minutes = int(clock[:2]) * 60 + int(clock[3:])
    return minutes + 12 * 60 if minutes < 8 * 60 and "am" not in value.lower() else minutes


def _windows(items):
    out = []
    for item in items:
        section, subject, days, start, end, room = ([v.strip() for v in str(item).split("|")] + [""] * 6)[:6]
        days = [_DAYS[d.strip()[:3].lower()] for d in re.split(r"[,;/&]", days) if d.strip()[:3].lower() in _DAYS]
        low, high = _college_minutes(start, 0), _college_minutes(end, 24 * 60)
        section = "" if section.lower() in ("all", "any") else _norm_section(section)
        subject = "" if subject.lower() in ("all", "any", "lab", "labs") else subject
        if days or low or high < 24 * 60 or room:
            out.append({"section": section, "subject": subject, "days": days, "start": low, "end": high, "room": room})
    return out


def extract_spec(requirement_text):
    notes = []
    text = _tidy(requirement_text)
    compact = _read_all(text, notes)
    text = text[:_max_chars()]
    period_len = compact.period_length_minutes if compact.period_length_minutes > 0 else 50
    sessions, parse_notes = _parse_rows(compact.rows, period_len, compact.sections)
    notes.extend(parse_notes)
    sessions = _resolve_section_labels(sessions, notes)

    for section in _incomplete_sections(sessions):
        sessions = _repair_section(text, section, sessions, period_len, notes)

    read = {s.section for s in sessions}
    for label in dict.fromkeys(map(_norm_section, compact.sections)):
        if len(compact.sections) > 1 and label and label not in read:
            notes.append(f"Section {label} is mentioned, but none of its subjects could be read.")

    sessions = _add_tutorials(text, sessions, notes)

    for i, s in enumerate(sessions):
        cap = (compact.lab_daily_cap_minutes if s.session_kind == "lab"
               else compact.class_daily_cap_minutes if s.session_kind == "class" else 0)
        if cap and s.max_same_day_minutes is None:
            if cap >= s.duration_minutes:
                sessions[i] = s.model_copy(update={"max_same_day_minutes": cap})
            else:
                notes.append(f"{s.subject_name}: your {cap}-minute daily limit is shorter than one "
                             f"{s.duration_minutes}-minute session, so it was not applied.")

    rooms = {}
    for item in compact.section_rooms:
        label, equals, room = str(item).partition("=")
        if equals:
            rooms[_norm_section(label)] = room.strip()
    sessions = [s.model_copy(update={"venue": rooms[s.section]})
                if s.session_kind == "class" and not s.venue and s.section in rooms else s
                for s in sessions]

    sizes = _section_sizes(sessions)
    if sizes:
        largest = max(len(v) for v in sizes.values())
        for section in _incomplete_sections(sessions):
            notes.append(f"Section {section} has only {len(sizes[section])} subjects while another has {largest} - "
                         f"check that your text for Section {section} lists everything.")

    times = list(dict.fromkeys(t for t in (_norm_time(x) for x in compact.period_start_times) if t))
    days = list(dict.fromkeys(_DAYS.get(d.strip()[:3].lower(), d.strip().title()) for d in compact.working_days if d.strip()))
    spec = GenerationSpec(
        title=compact.title or "Generated timetable", working_days=days,
        day_structure=DayStructure(period_start_times=times, period_length_minutes=period_len, lunch_after_period_index=None),
        sessions=sessions,
        lab_windows=_windows(compact.lab_windows),
        lab_rooms=list(dict.fromkeys(r.strip() for r in compact.lab_rooms if r.strip())),
        max_consecutive=max(0, compact.max_continuous_periods),
    )
    if spec.lab_rooms:
        notes.append(f"Labs without a fixed room are shared between: {', '.join(spec.lab_rooms)}.")
    for w in spec.lab_windows:
        when = f"{w['start'] // 60:02d}:{w['start'] % 60:02d}-{w['end'] // 60:02d}:{w['end'] % 60:02d}"
        notes.append(f"Labs{' for section ' + w['section'] if w['section'] else ''} only on "
                     f"{', '.join(w['days']) or 'any day'}, {'any time' if when == '00:00-24:00' else when}"
                     f"{' in ' + w['room'] if w['room'] else ''}.")
    print(f"[requirement_extractor] title={spec.title!r} days={days} sessions={len(sessions)} "
          f"sections={sorted(sizes)} periods={len(times)} notes={len(notes)}")
    return spec, notes
