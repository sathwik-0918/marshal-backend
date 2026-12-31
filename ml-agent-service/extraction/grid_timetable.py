"""Exact reader for class timetables drawn as a ruled grid (days down, periods across).

No LLM. A language model reading such a PDF has to guess which column a word sits
in, and it moves classes to the wrong period. Here the answer is geometric: the
period columns come from the ruled lines, and a class that spans several periods
is simply a cell with no line inside it.

read_grid_pdf() returns None for anything it cannot read with confidence, and the
caller falls back to the normal extraction.
"""
import re
from collections import Counter

import pymupdf

from schemas import ExtractedReferenceEntry, ScheduleExtraction

_DAYS = {"MON": "Monday", "TUE": "Tuesday", "WED": "Wednesday", "THU": "Thursday",
         "FRI": "Friday", "SAT": "Saturday", "SUN": "Sunday"}
_DAY_WORD = re.compile(r"^(MON|TUE|TUES|WED|THU|THUR|THURS|FRI|SAT|SUN)(DAY|NESDAY|RSDAY|URDAY)?$", re.I)
_CLOCK = re.compile(r"(?<![\d.])(\d{1,2})[.:](\d{2})(?![\d.])")
_TITLE = re.compile(r"^\s*(?:(?:mr|mrs|ms|miss|dr|prof|smt)\b\.?\s*)+", re.I)
_LAB_NO = re.compile(r"\(?\s*Lab\s*\.?\s*No\.?\s*:?\s*([\d,&\s]+)\)*", re.I)
_EXPAND = {"lib": "Library", "tut": "Tutorial", "assig": "Assignment", "assign": "Assignment"}


# ---------------------------------------------------------------- geometry
def _ruled_lines(page):
    """Vertical and horizontal lines, however the PDF draws them (strokes or thin boxes)."""
    vertical, horizontal = [], []

    def add(x0, y0, x1, y1):
        if abs(x1 - x0) < 2 and abs(y1 - y0) > 3:
            vertical.append(((x0 + x1) / 2, min(y0, y1), max(y0, y1)))
        elif abs(y1 - y0) < 2 and abs(x1 - x0) > 3:
            horizontal.append(((y0 + y1) / 2, min(x0, x1), max(x0, x1)))

    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] == "l":
                add(item[1].x, item[1].y, item[2].x, item[2].y)
            elif item[0] == "re":
                r = item[1]
                if r.width < 2 or r.height < 2:
                    add(r.x0, r.y0, r.x1, r.y1)
                else:  # a cell drawn as a box: its four sides are lines
                    for x in (r.x0, r.x1):
                        add(x, r.y0, x, r.y1)
                    for y in (r.y0, r.y1):
                        add(r.x0, y, r.x1, y)
    return vertical, horizontal


def _distinct(values, gap=2.5):
    out = []
    for v in sorted(values):
        if not out or v - out[-1] > gap:
            out.append(v)
    return out


def _visible(words):
    """Drop text printed twice in one place (an edited PDF keeps the old run under the new one),
    or 'Dr. K. Shirisha Reddy' is read as two half-names."""
    kept = []
    for w in sorted(words, key=lambda w: -len(w[4])):
        x, y = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
        if not any(k[0] - 1 <= w[0] and w[2] <= k[2] + 1 and k[1] < y < k[3] and k[0] < x < k[2]
                   and w[4] in k[4] for k in kept):
            kept.append(w)
    return kept


def _text_in(words, x0, x1, y0, y1):
    """Words whose centre is inside the box, as lines."""
    inside = [w for w in words if x0 < (w[0] + w[2]) / 2 < x1 and y0 < (w[1] + w[3]) / 2 < y1]
    lines = []
    for w in sorted(inside, key=lambda w: ((w[1] + w[3]) / 2, w[0])):
        middle = (w[1] + w[3]) / 2
        if lines and abs(middle - lines[-1][0]) < 3:
            lines[-1][1].append(w)
        else:
            lines.append((middle, [w]))
    return [" ".join(w[4] for w in sorted(ws, key=lambda w: w[0])) for _, ws in lines]


def _join_wrapped(lines):
    """A narrow cell breaks words: 'Sales' / 'force)' and 'SPORTS/L' / 'IB/MENTO'."""
    text = ""
    for line in lines:
        if not text:
            text = line
            continue
        tight = (text.endswith(("/", "(", "-")) or line.startswith(("/", ")"))
                 or (text[-1].isalpha() and line[0].islower())
                 or re.search(r"/[A-Za-z]{1,2}$", text))
        text += line if tight else f" {line}"
    return text


# ---------------------------------------------------------------- the grid
def _minutes(clocks):
    """'9.50 ... 12.20 1.10' on a 12-hour clock: time only moves forward through the day."""
    out, last = [], 0
    for hour, minute in clocks:
        value = int(hour) * 60 + int(minute)
        if not out and int(hour) < 7:
            value += 12 * 60
        while value < last:
            value += 12 * 60
        out.append(value)
        last = value
    return out


def _hhmm(value):
    return f"{value // 60:02d}:{value % 60:02d}"


def _read_grid(page):
    words = _visible(page.get_text("words"))
    vertical, horizontal = _ruled_lines(page)
    days = [w for w in words if _DAY_WORD.match(w[4])]
    if len(days) < 4 or not vertical:
        return None
    first_day_top = min(w[1] for w in days)
    day_right = max(w[2] for w in days)

    # The header line with the most clock times above the first day.
    rows = Counter()
    for w in words:
        if w[1] < first_day_top and w[0] > day_right:
            found = len(_CLOCK.findall(w[4]))
            if found:
                rows[round((w[1] + w[3]) / 2 / 3)] += found
    if not rows or max(rows.values()) < 4:
        return None
    anchor = max(rows, key=rows.get) * 3

    columns = _distinct([x for x, top, bottom in vertical if top - 1 <= anchor <= bottom + 1])
    columns = [x for x in columns if x > day_right - 1]
    if len(columns) < 4:
        return None

    bands = []
    for day in sorted(days, key=lambda w: w[1]):
        middle = (day[1] + day[3]) / 2
        cx = (day[0] + day[2]) / 2
        ys = [y for y, left, right in horizontal if left - 2 <= cx <= right + 2]
        above = [y for y in ys if y < middle - 1]
        below = [y for y in ys if y > middle + 1]
        if above and below:
            bands.append((_DAYS[day[4][:3].upper()], max(above), min(below)))
    if len(bands) < 4:
        return None

    # Header text of each column: the clock times. LUNCH columns are not periods.
    header_top = anchor - 7
    periods = {}
    for i in range(len(columns) - 1):
        x0, x1 = columns[i], columns[i + 1]
        clocks = _CLOCK.findall(" ".join(_text_in(words, x0, x1, header_top, bands[0][1])))
        body = "".join(t for _, y0, y1 in bands for t in _text_in(words, x0, x1, y0, y1))
        letters = re.sub(r"[^A-Z]", "", body.upper())
        is_break = bool(letters) and (set(letters) <= set("LUNCH") or letters.startswith(("LUNCH", "BREAK")))
        if len(clocks) >= 2 and not is_break:
            periods[i] = clocks[:2]
    if len(periods) < 3:
        return None
    order = sorted(periods)
    flat = _minutes([c for i in order for c in periods[i]])
    times = {i: (flat[2 * n], flat[2 * n + 1]) for n, i in enumerate(order)}

    cells, empty = [], []
    for day, y0, y1 in bands:
        middle = (y0 + y1) / 2
        ruled = [x for x, top, bottom in vertical if top - 1 <= middle <= bottom + 1]
        group = []
        for n, i in enumerate(order):
            group.append(i)
            last = n == len(order) - 1
            # Merged only when the next period touches this one and no line separates them.
            joined = (not last and order[n + 1] == i + 1
                      and not any(abs(x - columns[i + 1]) < 2.5 for x in ruled))
            if joined:
                continue
            lines = _text_in(words, columns[group[0]], columns[group[-1] + 1], y0, y1)
            if lines:
                cells.append((day, times[group[0]][0], times[group[-1]][1], _join_wrapped(lines)))
            else:
                empty.extend((day, *times[g]) for g in group)
            group = []
    bottom = max(y for _, _, y in bands)
    return {"cells": cells, "empty": empty, "subjects": _read_subjects(words, vertical, horizontal, bottom),
            "text": page.get_text("text")}


# ---------------------------------------------------------------- subjects and teachers
def _tokens(text):
    return [t for t in re.split(r"[^a-z0-9]+", text.lower()) if t]


def _compact(text):
    return "".join(_tokens(text))


def _teachers(cell):
    text = re.sub(r"\([^)]*\)", "", (cell or "").replace("\n", " "))
    text = re.sub(r"(?i)faculty\s*co-?ordinator\s*:?", "/", text)
    names = []
    for part in re.split(r"[/,;&]", text):
        name = _TITLE.sub("", part.strip())
        name = re.sub(r"\s+\.", ".", name)
        name = re.sub(r"\.(?=[A-Za-z])", ". ", name)
        name = re.sub(r"\s+", " ", name).strip(" .:-")
        if len(name) > 1 and name not in names:
            names.append(name)
    return names


def _read_subjects(words, vertical, horizontal, grid_bottom):
    """The subject and teacher table under the grid, read from its own ruled lines.

    Not page.find_tables(): it joins this table to the grid on some pages (and differently
    between library versions), and the teachers of a whole section then go missing.
    """
    heads = [w for w in words if w[1] > grid_bottom and w[4].lower().startswith("faculty")]
    for head in sorted(heads, key=lambda w: w[1]):
        middle = (head[1] + head[3]) / 2
        xs = _distinct([x for x, top, bottom in vertical if top - 1 <= middle <= bottom + 1])
        left = [x for x in xs if x < (head[0] + head[2]) / 2]
        right = [x for x in xs if x > (head[0] + head[2]) / 2]
        if len(left) < 2 or not right:
            continue
        first, teachers_left, teachers_right = left[0], left[-1], right[0]
        centre = (teachers_left + teachers_right) / 2
        ys = _distinct([y for y, x0, x1 in horizontal if x0 - 2 <= centre <= x1 + 2 and y > middle])
        subjects = []
        for top, bottom in zip(ys, ys[1:]):
            name = " ".join(_text_in(words, first, teachers_left, top, bottom))
            name = re.sub(r"\b\d{2}[A-Z]{2}\d{3,4}[A-Z]?\b", "", name).strip()
            if name:
                cell = "\n".join(_text_in(words, teachers_left, teachers_right, top, bottom))
                subjects.append({"name": name, "teachers": _teachers(cell)})
        if subjects:
            return subjects
    return []


def _abbreviations(name):
    """'Machine Learning(ML)' -> 'ML'. Longer bracket text is a description, not a short name."""
    return [a for a in re.findall(r"\(([^()]*)\)", name) if 1 < len(_compact(a)) <= 8]


def _covers(label, name):
    """Every word of the grid label starts a word of the subject name ('ASSIG/TUT')."""
    words = _tokens(name)
    return all(any(w.startswith(t) for w in words) for t in _tokens(label))


def _match(label, subjects):
    key = _compact(label)
    for s in subjects:
        if key == _compact(s["name"]) or any(key == _compact(a) for a in _abbreviations(s["name"])):
            return s
    best, score = None, 0.0
    wanted = [t for t in _tokens(label) if t not in ("lab", "of")]
    for s in subjects:
        words = _tokens(s["name"])
        hits = sum(1 for t in wanted if any(
            w == t or (min(len(w), len(t)) >= 3 and (w.startswith(t) or t.startswith(w)))
            or (len(t) >= 5 and w[:5] == t[:5]) for w in words))
        same_kind = ("lab" in _tokens(label)) == ("lab" in words)
        value = (hits / len(wanted) if wanted else 0) + (0.1 if hits and same_kind else 0)
        if hits and value > score:
            best, score = s, value
    return best if score >= 0.25 else None


def _pretty(text, acronyms):
    text = re.sub(r"\s*\(", " (", text.strip())

    def word(m):
        w = m.group(0)
        if w.lower() in _EXPAND:
            return _EXPAND[w.lower()]
        if w.upper() in acronyms:
            return w.upper()
        if not w.isupper():
            return w
        return w.lower() if w in ("OF", "AND", "FOR") else w.capitalize()

    return re.sub(r"[A-Za-z]+", word, text)


def _title_for(label, subject, acronyms):
    if subject:
        for a in _abbreviations(subject["name"]):
            if _compact(a) == _compact(label):
                return _pretty(label, acronyms)  # the grid's own words
        # 'ASSIG/TUT' is short for the whole name; 'FLUTTER LAB' is not a short 'Skill Development Course'.
        if len(_tokens(label)) == len(_tokens(subject["name"])) and _covers(label, subject["name"]):
            return _pretty(re.sub(r"\s*\([A-Za-z ]{0,8}\)\s*$", "", subject["name"]), acronyms)
    return _pretty(label, acronyms)


def _sound(name):
    """'Lal Bahadhur' and 'Lalbahadur' are one spelling of the same teacher."""
    tokens = [t for t in re.split(r"[\s.]+", name.lower()) if t]
    words = re.sub(r"([dt])h", r"\1", "".join(t for t in tokens if len(t) > 1))
    return words, "".join(t for t in tokens if len(t) == 1)


def _roman(text):
    return {"I": "1", "II": "2", "III": "3", "IV": "4"}.get(text.upper(), "")


def _first(pattern, text):
    m = re.search(pattern, text, re.I)
    return m.group(1).strip() if m else ""


# ---------------------------------------------------------------- entry point
def read_grid_pdf(pdf_bytes: bytes):
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        if doc.page_count > 60:
            return None
        sections, skipped = [], []
        for number, page in enumerate(doc, 1):
            grid = _read_grid(page)
            if not grid:
                if page.get_text("text").strip():
                    skipped.append(number)
                continue
            sections.append(grid)
    if not sections:
        return None

    acronyms = {"VAP", "NPTEL", "AI", "ML"}
    for s in sections:
        for subject in s["subjects"]:
            for a in _abbreviations(subject["name"]):
                acronyms.update(w for w in re.findall(r"[A-Z]{2,}", a) if w != "LAB")

    spellings = Counter(n for s in sections for subject in s["subjects"] for n in subject["teachers"])
    best = {}
    for name, count in spellings.most_common():
        best.setdefault(_sound(name), name)

    entries, notes, incharges, years, unknown, unread = [], [], [], set(), [], []
    for s in sections:
        text = s["text"]
        letter = _first(r"Section\s*[:\-]?\s*([A-Z])\b", text)
        year = _roman(_first(r"\b(IV|III|II|I)\s*(?:Yr|Year)\b", text))
        section = f"{year}-{letter}" if year and letter else letter
        where = f"Section {section}" if section else "The class"
        room = _first(r"Room\s*(?:No\.?)?\s*[:\-]?\s*([A-Za-z]{0,4}\s*[:\-]?\s*\d{2,4})", text)
        incharge = _first(r"Class\s*In-?charge\s*:?\s*([^\n]*?)\s*(?:Room|Section|w\.e\.f|\n)", text)
        if incharge:
            incharges.append(f"{where}: {', '.join(_teachers(incharge))}")
        academic = _first(r"ACADEMIC\s*YEAR\s*(\d{4}\s*[\-\u2013]\s*\d{2,4})", text)
        if academic:
            years.add(re.sub(r"\s+", "", academic).replace("\u2013", "-"))

        for day, start, end, raw in s["cells"]:
            lab_numbers = _LAB_NO.search(raw)
            label = _LAB_NO.sub("", raw).strip() if lab_numbers else raw
            subject = _match(label, s["subjects"])
            teachers = list(dict.fromkeys(best[_sound(n)] for n in subject["teachers"])) if subject else []
            if not teachers:
                unknown.append(f"{where}: {label}")
            if lab_numbers:
                venue = "Lab No:" + re.sub(r"\s+", "", lab_numbers.group(1)).strip(",")
            else:  # a lab with no number: say nothing rather than invent the classroom
                venue = "" if re.search(r"\blab\b", label, re.I) else room
            metadata = ([f"faculty: {', '.join(teachers)}"] if teachers else []) + ([f"section: {section}"] if section else [])
            entries.append(ExtractedReferenceEntry(
                title=_title_for(label, subject, acronyms), entry_type="recurring_weekly", weekday=day,
                start_time=_hhmm(start), end_time=_hhmm(end), venue=venue, metadata=metadata))
        if not any(n for subject in s["subjects"] for n in subject["teachers"]):
            unread.append(where)
        for day, start, end in s["empty"]:
            notes.append(f"{where}: {day} {_hhmm(start)}-{_hhmm(end)} is empty in the document.")

    if not entries:
        return None
    # 'SPORTS/LIB/MENTO' cut short by a narrow cell takes the full spelling from another page.
    titles = {e.title for e in entries}
    for e in entries:
        longer = [t for t in titles if len(t) > len(e.title) and len(e.title) > 12 and t.startswith(e.title)]
        if longer:
            e.title = max(longer, key=len)

    for sound, name in best.items():
        others = sorted(n for n in spellings if _sound(n) == sound and n != name)
        if others:
            notes.append(f"Teacher written two ways, read as '{name}': also '{', '.join(others)}'.")
    if incharges:
        notes.append("Class in-charges: " + "; ".join(incharges) + ".")
    if len(years) > 1:
        notes.append(f"The pages show different academic years ({', '.join(sorted(years))}). Check the document.")

    whole = sections[0]["text"]
    term = _first(r"(B\.?\s*Tech[^\n]*?(?:SEM|Semester))", whole)
    warning = []
    if unread:
        warning.append(f"INCOMPLETE: the teacher table could not be read for {', '.join(unread)}. "
                       "Do not create this timetable without checking.")
    missing = sorted({u for u in unknown if u.split(":")[0] not in unread})
    if missing:  # every one of them: a shortened list looks complete
        warning.append(f"No teacher was found for: {'; '.join(missing)}.")
    if skipped:
        warning.append(f"Page {', '.join(map(str, skipped))} had no timetable grid and was not read.")
    return ScheduleExtraction(
        detected_schedule_type="Class Timetable",
        reference_entries=entries,
        additional_notes="\n".join(notes),
        department=_first(r"(Department\s+of[^\n]+)", whole),
        academic_term=" ".join(x for x in [max(years) if years else "", term] if x),
        extraction_warning=" ".join(warning),
    )
