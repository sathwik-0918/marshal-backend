"""Shared pieces of the generators. The LLM only turns text into fields;
dates, placement and checking are deterministic."""
import json
import re
from datetime import date

from . import requirement_extractor as rq
from extraction.marshal_parser import _norm_date

WEEK = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


class SpecError(ValueError):
    """A problem the user can fix; the message is shown as-is."""


def read_fields(schema, instructions, text):
    text = text.strip()
    limit = int((rq.REQUEST_TOKEN_CEILING - rq.FIXED_OVERHEAD_TOKENS - rq.MIN_OUTPUT_TOKENS) * rq.CHARS_PER_TOKEN)
    if len(text) > limit:
        raise SpecError(f"Your text is {len(text):,} characters; the limit is {limit:,}. Split it.")
    room = rq.REQUEST_TOKEN_CEILING - rq.FIXED_OVERHEAD_TOKENS - int(len(text) / rq.CHARS_PER_TOKEN)
    llm = rq._make_llm(max(rq.MIN_OUTPUT_TOKENS, min(rq.MAX_OUTPUT_TOKENS, room)))
    structured = llm.with_structured_output(schema, method="json_schema", strict=False, include_raw=True)
    prompt = (f"{instructions}\n\nToday is {date.today().isoformat()}; use it only for a date written without a year. "
              f"Dates are YYYY-MM-DD, times HH:MM 24-hour. Never invent anything the text doesn't state; "
              f"leave it empty or null.\n\nText:\n{text}")
    out = rq._invoke_with_backoff(structured, prompt)
    if out.get("parsed") is not None:
        return out["parsed"]
    try:
        data = json.loads(rq._strip_fences(out["raw"].content))
        return schema.model_validate({k: v for k, v in data.items() if v is not None})
    except Exception:
        raise SpecError("Couldn't read that. Put each item on its own line and try again.")


def read_date(raw, what):
    text = str(raw or "").strip()
    if not text or text.lower() in {"none", "null", "n/a", "-"}:
        return None
    parsed = _norm_date(text)
    if not parsed:
        raise SpecError(f"I couldn't read the {what} '{text}'. Write it like 11 January 2027.")
    return parsed


def read_time(raw, what):
    if not str(raw or "").strip():
        return None
    parsed = rq._norm_time(raw)
    if not parsed:
        raise SpecError(f"I couldn't read the {what} '{raw}'. Write it like 9:00 or 17:00.")
    return parsed


def read_days(values):
    found = set()
    for value in values:
        lower = str(value).lower()
        if "weekend" in lower:
            found.update(WEEK[5:])
            continue
        days = [rq._DAYS[w[:3]] for w in re.findall(r"[a-z]+", lower) if w[:3] in rq._DAYS]
        if len(days) == 2 and re.search(r"-|–|\bto\b", lower) and WEEK.index(days[0]) <= WEEK.index(days[1]):
            found.update(WEEK[WEEK.index(days[0]):WEEK.index(days[1]) + 1])
        else:
            found.update(days)
    return [d for d in WEEK if d in found]


def split(value, separators=r"[;,]"):
    return [p.strip() for p in re.split(separators, str(value or "")) if p.strip()]


def to_min(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def to_hhmm(total):
    return f"{total // 60:02d}:{total % 60:02d}"


def nice(iso):
    return date.fromisoformat(iso).strftime("%a %d %b %Y")


def reply(feasible, message, **extra):
    base = {"feasible": feasible, "message": message, "diagnostics": [], "suggestions": [], "notes": [],
            "understood": [], "preview": [], "rows": [], "referenceEntries": [], "additionalNotes": "",
            "detectedScheduleType": "", "startDate": "", "endDate": ""}
    base.update(extra)
    return base
