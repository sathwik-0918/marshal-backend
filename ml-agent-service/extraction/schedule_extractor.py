import os
from collections import Counter
import re
import time
from langchain_groq import ChatGroq
import progress
from schemas import ScheduleExtraction
from .marshal_parser import parse_marshal_text, _norm_date as normalize_date

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
# Raised from 3000 now that CHUNK_CHAR_SIZE is halved - each chunk's input is
# roughly half the size it used to be, which frees enough headroom to raise
# the output budget too without approaching the account's TPM ceiling.
_extraction_llm = ChatGroq(api_key=GROQ_API_KEY, model="openai/gpt-oss-120b",
                           temperature=0, max_tokens=3800, reasoning_effort="low")

CHUNK_CHAR_SIZE = 4500
MAX_CHUNKS = 15
CONTEXT_BUDGET = 900   # chars of shared header/legend text repeated on every chunk after the first
LEAD_IN_BUDGET = 150   # chars: last line of the previous chunk, in case it was a heading

_PROMPT_INTRO = (
    "Read this document and extract every distinct, schedulable activity it describes - "
    "a match, class, meal, ceremony, session, exam, or similar. Capture each one's date, "
    "time, duration, venue, and anyone named as involved.\n\n"
)

_RULES = (
    "Rules:\n"
    "- Only extract what the document actually states. Never invent a date, time, venue, "
    "or person not written down.\n"
    "- If a field's value is literally the word UNDEFINED in the source, treat it as "
    "genuinely unknown - output an empty value for that field, never the literal word.\n"
    "- Every date must be written as exactly YYYY-MM-DD. Never 'June 29, 2026', "
    "'29-06-2026', or any other format.\n"
    "- If the document uses relative day labels like 'Day 1' AND states a real calendar "
    "date somewhere, resolve the labels against it. If it gives ONLY relative labels with "
    "no real date anywhere, leave date empty rather than guessing one.\n"
    "- If a time is missing, leave it empty and mark confidence low - never guess.\n"
    "- If the document defines a legend mapping a short code to real clock times (for "
    "example 'FN = 10:00 AM to 12:00 PM'), resolve every row referencing that code into "
    "its real start time, and compute duration_minutes from the legend's start/end.\n"
    "- If a date or date range is stated ONCE as a heading applying to several rows below "
    "or beside it, apply that same date to every one of those rows - for reference "
    "entries just as much as activities.\n"
    "- If the document is a grid where rows are branches/sections and columns are "
    "dates/sessions (exam timetables), and the SAME subject appears for MULTIPLE branches "
    "at the exact same date and session (sometimes marked 'Common to' a list of branches), "
    "combine them into ONE activity, not one per branch. Title it exactly "
    "'<Subject> (<Branch1>, <Branch2>, ...)' listing every branch that shares it. If a "
    "subject appears for only one branch, title it '<Subject> (<Branch>)'. ALWAYS put the "
    "branch(es) directly in the title this way, never only in description.\n"
    "- A name immediately followed by an administrative title - Controller of "
    "Examinations, Principal, Director, HOD, Registrar, Chairman, Coordinator - is "
    "whoever issued the document. NEVER extract them as a participant or resource.\n"
    "- Capture participant references exactly as written. Never invent an email for "
    "someone only named, not emailed.\n"
    "- This document may contain TWO kinds of schedulable content:\n"
    "  ACTIVITY: one specific calendar date and clock time. Put in `activities`.\n"
    "  REFERENCE ENTRY: no single date+time - either (a) repeats weekly on a weekday, "
    "entry_type='recurring_weekly' with weekday + optional start_time/end_time, OR (b) "
    "spans a date range, entry_type='date_range' with start_date + end_date. Put in "
    "`reference_entries`.\n"
    "- For a CLASS TIMETABLE: a subject running in back-to-back periods (a lab, a project) is ONE "
    "entry from its first start to its last end; write no entry for lunch or breaks; put every teacher "
    "of the subject (from the faculty table, keeping initials) in one 'faculty:' value separated by "
    "commas, and the class section in 'section:'.\n"
    "- For a WEEKLY MENU specifically: put the actual food items for each meal into "
    "metadata as one entry starting with exactly 'menu:' then items comma-separated.\n"
    "- When a class or lab has two or more teachers (main and assistant or co-teacher), keep ALL of them in one "
    "'faculty: ' value, separated by ', '.\n"
    "- For any other reference entry, put names/codes/sections/cohorts/faculty into "
    "`metadata` as short 'label: value' strings.\n"
    "- Rules, policies, or instructions that are NOT a schedulable activity go into "
    "additional_notes.\n"
    "- Separately, if the document identifies its organization, extract: org_name, "
    "department, academic_term, location. Leave empty if not stated.\n"
    "- Never return an empty activities list and an empty reference_entries list if the "
    "document describes real content, even with low confidence.\n"
)


def _split_into_chunks(text: str, chunk_size: int = CHUNK_CHAR_SIZE) -> tuple:
    """Prefers a blank-line boundary over a single newline, so a boundary rarely
    lands inside one entry. Returns (chunks, truncated): truncated is True when
    the document needed more pieces than MAX_CHUNKS allows - a known, certain loss."""
    if len(text) <= chunk_size:
        return [text], False
    chunks = []
    remaining = text
    while len(remaining) > chunk_size:
        cut = remaining.rfind('\n\n', 0, chunk_size)
        if cut <= 0:
            cut = remaining.rfind('\n', 0, chunk_size)
        if cut <= 0:
            cut = chunk_size
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip('\n')
    if remaining:
        chunks.append(remaining)
    truncated = len(chunks) > MAX_CHUNKS
    if truncated:
        print(f"[schedule_extractor] {len(chunks)} chunks exceeds the {MAX_CHUNKS} safety cap, truncating")
        chunks = chunks[:MAX_CHUNKS]
    return chunks, truncated


_LEGEND_TIME_RANGE = re.compile(r"\d{1,2}[:.]\d{2}\s*(?:[AaPp][Mm])?\s*(?:-|\u2013|\u2014|to)\s*\d{1,2}[:.]\d{2}")
_LEGEND_WORDS = re.compile(r"\b(?:forenoon|afternoon|sessions?|timings?|legend|common to|notes?)\b", re.IGNORECASE)
_LEGEND_CODES = re.compile(r"\b(?:FN|AN)\b")  # case-sensitive on purpose: "an" is an ordinary word
_ENTRY_MARKER = re.compile(r"^\s*(?:Entry|Activity|Period):", re.MULTILINE)


def _build_context(text: str) -> str:
    """Collect document headings and legend/timing lines for later chunks."""
    head = text[:CONTEXT_BUDGET // 2]
    newline = head.rfind("\n")
    if newline > 0:
        head = head[:newline]
    used = len(head)
    picked = []
    for line in text[len(head):].splitlines():
        s = line.strip()
        if not s or len(s) > 200:
            continue
        if _LEGEND_TIME_RANGE.search(s) or _LEGEND_WORDS.search(s) or _LEGEND_CODES.search(s):
            if used + len(s) + 1 > CONTEXT_BUDGET:
                break
            picked.append(s)
            used += len(s) + 1
    return "\n".join([head.strip()] + picked).strip()


def _lead_in(previous_chunk: str) -> str:
    lines = [l.strip() for l in previous_chunk.strip().splitlines() if l.strip()]
    return lines[-1][:LEAD_IN_BUDGET] if lines else ""


def _retry_after_seconds(message: str):
    if "Request too large" in message:
        return None
    if "rate_limit_exceeded" not in message and "429" not in message:
        return None
    m = re.search(r"try again in\s+(?:(\d+)m)?([\d.]+)(ms|s)", message)
    if not m:
        return 20.0
    seconds = float(m.group(2)) / (1000 if m.group(3) == "ms" else 1)
    return int(m.group(1) or 0) * 60 + seconds


def _invoke_with_backoff(structured_llm, prompt: str, attempts: int = 4):
    for attempt in range(attempts):
        try:
            return structured_llm.invoke(prompt)
        except Exception as error:
            wait = _retry_after_seconds(str(error))
            if wait is None or attempt == attempts - 1:
                raise
            print(f"[schedule_extractor] rate limited, waiting {wait:.0f}s before retry")
            progress.step("Waiting for the free AI limit to reset")
            time.sleep(min(wait + 1, 60))


def _extract_single_chunk(text: str, context: str = "", lead_in: str = "") -> ScheduleExtraction:
    structured_llm = _extraction_llm.with_structured_output(ScheduleExtraction, method="json_schema", strict=False)
    prompt = _PROMPT_INTRO + _RULES
    if context:
        prompt += (
            "\nSHARED CONTEXT - lines from elsewhere in this SAME document (headings, legends, session "
            "timings). Use it ONLY to interpret codes, dates and headings in the document section below. "
            "NEVER extract an entry from this context block itself:\n" + context + "\n"
        )
    if lead_in:
        prompt += (
            "\nThe previous section of the document ended with this line - it may be a heading that also "
            "applies to the start of this section. Do not extract it as an entry:\n" + lead_in + "\n"
        )
    return _invoke_with_backoff(structured_llm, prompt + f"\nDocument:\n{text}")


def _dedupe(items: list, key_fn) -> list:
    seen, unique = set(), []
    for item in items:
        key = key_fn(item)
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def _activity_key(a):
    return (str(a.title).strip().lower(), a.date or "", a.time or "", str(a.venue or "").strip().lower(),
            str(a.duration_minutes or ""), str(getattr(a, "description", "") or "").strip().lower())


def _reference_key(r):
    # metadata is part of the key so section A and section B of the same class stay separate
    return (str(r.title).strip().lower(), r.entry_type or "", r.weekday or "", r.start_time or "",
            r.end_time or "", r.start_date or "", r.end_date or "", str(r.venue or "").strip().lower(),
            tuple(sorted(r.metadata or [])))


def _merge_extractions(results: list) -> ScheduleExtraction:
    all_activities, all_references, all_notes = [], [], []
    detected_type = org_name = department = academic_term = location = ""
    for r in results:
        all_activities.extend(r.activities)
        all_references.extend(r.reference_entries)
        if r.additional_notes:
            all_notes.append(r.additional_notes)
        detected_type = detected_type or r.detected_schedule_type
        org_name = org_name or r.org_name
        department = department or r.department
        academic_term = academic_term or r.academic_term
        location = location or r.location
    kinds = Counter(r.detected_schedule_type for r in results if r.detected_schedule_type)
    detected_type = kinds.most_common(1)[0][0] if kinds else ""
    return ScheduleExtraction(
        detected_schedule_type=detected_type,
        activities=_dedupe(all_activities, _activity_key),
        reference_entries=_dedupe(all_references, _reference_key),
        additional_notes="\n".join(all_notes), org_name=org_name, department=department,
        academic_term=academic_term, location=location,
    )


_SOURCE_DATE = re.compile(
    r"\b(\d{1,2}[-/.]\d{1,2}[-/.]\d{4}|\d{4}-\d{2}-\d{2}"
    r"|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9},?\s+\d{4})\b"
)


_CODE_ANCHOR = re.compile(r"\b(?:[A-Z]{2,5}-?\d{3,4}[A-Z]?|\d{2}-[A-Z]{2,8})\b")


def _check_dates_present(text: str, result: ScheduleExtraction) -> str:
    """Presence only: every date in the document should be used by some row.
    It cannot tell whether every entry on that date was read."""
    if not (result.activities or any(r.entry_type == "date_range" for r in result.reference_entries)):
        return ""  # weekly timetables and menus carry no dates to check
    in_source = {normalize_date(raw) for raw in _SOURCE_DATE.findall(text)} - {""}
    used = {a.date for a in result.activities if a.date}
    for r in result.reference_entries:
        used.update(d for d in (r.start_date, r.end_date) if d)
    missing = sorted(in_source - used)
    if not missing:
        return ""
    shown = ", ".join(missing[:6]) + (f" and {len(missing) - 6} more" if len(missing) > 6 else "")
    return (f"Date check: no extracted row uses {shown}. Entries may be missing, or these are "
            f"notice dates. (This checks dates only, not every entry.)")


def _check_code_counts(text: str, result: ScheduleExtraction) -> str:
    """Subject/branch codes should appear about as often in the rows as in the document."""
    in_source = Counter(_CODE_ANCHOR.findall(text))
    if not in_source:
        return ""
    parts = [result.additional_notes or ""]
    for a in result.activities:
        parts += [a.title, a.venue, a.description, " ".join(a.required_resources or [])]
    for r in result.reference_entries:
        parts += [r.title, r.venue, r.description, " ".join(r.metadata or [])]
    found = Counter(_CODE_ANCHOR.findall("\n".join(p or "" for p in parts)))
    short = [(code, n, found[code]) for code, n in in_source.items() if n > found[code]]
    if sum(n - got for _, n, got in short) <= 1:
        return ""
    shown = ", ".join(f"{code} (document {n}, rows {got})" for code, n, got in short[:5])
    return f"Code check: {shown}. Rows may be missing, or the extra ones are headings."


def extract_from_text(raw_text: str) -> ScheduleExtraction:
    text = raw_text.strip()

    # 1) MARSHAL-format files are already structured: read them exactly, no LLM.
    parsed = parse_marshal_text(text)
    if parsed is not None:
        print(f"[schedule_extractor] MARSHAL format read directly (no LLM): type={parsed.detected_schedule_type!r} "
              f"activities={len(parsed.activities)} references={len(parsed.reference_entries)}")
        return parsed

    # 2) Anything else (raw PDFs, free text) is read by the LLM, chunk by chunk.
    expected_entries = len(_ENTRY_MARKER.findall(text))
    context = ""
    if len(text) <= CHUNK_CHAR_SIZE:
        chunks, truncated = [text], False
    else:
        context = _build_context(text)
        chunks, truncated = _split_into_chunks(text, CHUNK_CHAR_SIZE - len(context) - LEAD_IN_BUDGET)
    chunk_failures = 0

    if len(chunks) == 1:
        result = _extract_single_chunk(chunks[0])
        print(f"[schedule_extractor] type={result.detected_schedule_type!r} "
              f"activities={len(result.activities)} references={len(result.reference_entries)}")
    else:
        print(f"[schedule_extractor] {len(text)} chars - splitting into {len(chunks)} chunks "
              f"(shared context: {len(context)} chars)")
        results = []
        for i, chunk in enumerate(chunks):
            progress.step(f"Reading part {i + 1} of {len(chunks)}", i, len(chunks))
            try:
                results.append(_extract_single_chunk(
                    chunk, context if i > 0 else "", _lead_in(chunks[i - 1]) if i > 0 else ""))
                print(f"[schedule_extractor] chunk {i + 1}/{len(chunks)}: "
                      f"activities={len(results[-1].activities)} references={len(results[-1].reference_entries)}")
            except Exception as error:
                chunk_failures += 1
                print(f"[schedule_extractor] chunk {i + 1}/{len(chunks)} failed ({error}) - skipping")
        if not results:
            raise RuntimeError("Every chunk failed to extract")
        result = _merge_extractions(results)
        print(f"[schedule_extractor] merged {len(results)} chunk(s): "
              f"activities={len(result.activities)} references={len(result.reference_entries)}")

    total = len(result.activities) + len(result.reference_entries)
    if truncated:
        result.extraction_warning = (
            f"This document is larger than MARSHAL can fully process in one import ({MAX_CHUNKS}+ sections) - "
            f"content beyond the first {MAX_CHUNKS} sections was never read. Split the document and import the rest separately."
        )
    elif chunk_failures:
        result.extraction_warning = (
            f"{chunk_failures} of {len(chunks)} document section(s) failed to extract and were skipped - "
            f"this result is very likely missing entries. Check the preview carefully before creating the schedule."
        )
    elif expected_entries and total < expected_entries:
        result.extraction_warning = (
            f"The source document looks like it describes {expected_entries} entries, but only {total} were "
            f"extracted - some may be missing. Check the preview carefully before creating the schedule."
        )
    for warning in (_check_dates_present(text, result), _check_code_counts(text, result)):
        if warning:
            result.extraction_warning = f"{result.extraction_warning or ''} {warning}".strip()
    return result


def extract_from_pdf(pdf_bytes: bytes, filename: str = "document.pdf") -> ScheduleExtraction:
    from knowledge import pdf_utils
    # A ruled timetable grid is read from its lines, exactly. Anything else goes on to the LLM.
    try:
        from .grid_timetable import read_grid_pdf
        exact = read_grid_pdf(pdf_bytes)
    except Exception as error:
        print(f"[schedule_extractor] grid reader failed, using the normal path: {error!r}")
        exact = None
    if exact is not None:
        print(f"[schedule_extractor] timetable grid read directly (no LLM): references={len(exact.reference_entries)}")
        return exact
    return extract_from_text(pdf_utils.extract_text(pdf_bytes, filename))
