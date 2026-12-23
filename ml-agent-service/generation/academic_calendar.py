"""Academic calendar: a forward pass over working days, phase after phase."""
import re
from datetime import date, timedelta
from typing import Optional

from pydantic import BaseModel, Field

from .common import WEEK, SpecError, nice, read_date, read_days, read_fields, reply
from .schedule_checks import check_calendar


class Phase(BaseModel):
    kind: str  # instruction | exam | break
    name: str
    length: int
    unit: str = "days"


class Span(BaseModel):
    name: str
    start: str
    end: str


class Spec(BaseModel):
    title: str = "Academic calendar"
    start_date: str
    end_date: Optional[str] = None
    phases: list[Phase]
    events: list[Span] = Field(default_factory=list)
    holidays: list[Span] = Field(default_factory=list)
    weekly_off: list[str] = Field(default_factory=lambda: ["Sunday"])
    second_saturday_off: bool = False
    min_instruction_days: Optional[int] = None


CHANGEABLE = {"end_date", "phases"}


class _Read(BaseModel):
    title: str = ""
    start_date: str = ""
    end_date: str = ""
    phases: list[str] = Field(default_factory=list)
    events: list[str] = Field(default_factory=list)
    holidays: list[str] = Field(default_factory=list)
    weekly_off: list[str] = Field(default_factory=list)
    min_instruction_days: Optional[int] = None
    unsupported: list[str] = Field(default_factory=list)


_PROMPT = (
    "Extract an academic calendar requirement as JSON: title, start_date, end_date, weekly_off (weekdays), "
    "min_instruction_days, unsupported (other rules), phases in the order they happen, each as "
    "'kind|name|length|unit' (kind: instruction, exam or break; unit: days or weeks), events as "
    "'name|start date|end date', and holidays as 'name|start date|end date' (end empty for one day)."
)


def _spans(rows, what):
    out = []
    for raw in rows:
        parts = [p.strip() for p in str(raw).split("|")] + [""] * 3
        name, start, end = parts[:3]
        begin = read_date(start, f"{what} date")
        if not begin:
            raise SpecError(f"I need a date for the {what} '{name}'.")
        finish = read_date(end, f"{what} end date") or begin
        if finish < begin:
            raise SpecError(f"'{name}' ends before it starts.")
        out.append(Span(name=name or what.title(), start=begin, end=finish))
    return out


def build_spec(text):
    parsed = read_fields(_Read, _PROMPT, text)
    notes = [f"NOT APPLIED: {u}" for u in parsed.unsupported if u.strip()]
    start = read_date(parsed.start_date, "start date")
    if not start:
        raise SpecError("State when the term starts, e.g. 'Term starts 11 January 2027'.")
    phases = []
    for raw in parsed.phases:
        parts = [p.strip() for p in str(raw).split("|")] + [""] * 4
        kind, name, length, unit = parts[:4]
        label = f"{kind} {name}".lower()
        if re.search(r"exam|assess|\bmid", label):
            kind = "exam"
        elif re.search(r"break|vacation|holiday|preparation", label):
            kind = "break"
        else:
            kind = "instruction"
        found = re.search(r"\d+", length)
        unit = "weeks" if "week" in unit.lower() else "days"
        if not found or not 1 <= int(found.group()) <= (60 if unit == "weeks" else 365):
            raise SpecError(f"How long is '{name or kind}'? Give days or weeks.")
        phases.append(Phase(kind=kind, name=name or kind.title(), length=int(found.group()), unit=unit))
    if not phases:
        raise SpecError("List the phases in order, e.g. 'Instruction 8 weeks, Mid exams 6 days'.")
    weekly_off = read_days(parsed.weekly_off)
    if not weekly_off:
        weekly_off = ["Sunday"]
        notes.append("Assumed: Sundays off.")
    if len(weekly_off) == 7:
        raise SpecError("Every weekday is marked off.")
    return Spec(title=parsed.title or "Academic calendar", start_date=start,
                end_date=read_date(parsed.end_date, "end date"), phases=phases,
                events=_spans(parsed.events, "event"), holidays=_spans(parsed.holidays, "holiday"),
                weekly_off=weekly_off,
                second_saturday_off=bool(re.search(r"(second|2nd)\s+saturday", text, re.I)),
                min_instruction_days=parsed.min_instruction_days), notes


def _working(spec, d):
    iso = d.isoformat()
    if WEEK[d.weekday()] in spec.weekly_off:
        return False
    if spec.second_saturday_off and d.weekday() == 5 and 8 <= d.day <= 14:
        return False
    return not any(h.start <= iso <= h.end for h in spec.holidays)


def _layout(spec):
    rows, cursor, one = [], date.fromisoformat(spec.start_date), timedelta(days=1)
    for p in spec.phases:
        if p.kind == "break":
            begin = cursor
            end = begin + timedelta(days=p.length * (7 if p.unit == "weeks" else 1) - 1)
        else:
            begin, guard = cursor, 0
            while not _working(spec, begin):
                begin, guard = begin + one, guard + 1
                if guard > 400:
                    raise SpecError("The holidays leave no working days.")
            if p.unit == "weeks":
                end = begin + timedelta(days=7 * p.length - 1)
                while end > begin and not _working(spec, end):
                    end -= one
            else:
                end, left, guard = begin, p.length - 1, 0
                while left:
                    end, guard = end + one, guard + 1
                    if guard > 1500:
                        raise SpecError("The holidays leave too few working days.")
                    if _working(spec, end):
                        left -= 1
        count = sum(_working(spec, begin + timedelta(days=k)) for k in range((end - begin).days + 1))
        rows.append((p, begin, end, count))
        cursor = end + one
    return rows


def _instruction_days(rows):
    return sum(count for p, _, _, count in rows if p.kind == "instruction")


def solve(spec):
    rows = _layout(spec)
    finish, taught = rows[-1][2].isoformat(), _instruction_days(rows)
    understood = [["Term starts", nice(spec.start_date)],
                  ["Must end by", nice(spec.end_date) if spec.end_date else "not stated"],
                  ["Weekly off", ", ".join(spec.weekly_off) + (" + second Saturdays" if spec.second_saturday_off else "")],
                  ["Holidays", str(len(spec.holidays))], ["Instruction days", str(taught)]]
    preview = [{"heading": "Calendar", "columns": ["Phase", "From", "To", "Working days"],
                "rows": [[p.name, nice(b.isoformat()), nice(e.isoformat()), "-" if p.kind == "break" else str(n)]
                         for p, b, e, n in rows]}]

    diagnostics, suggestions = [], []
    if spec.end_date and finish > spec.end_date:
        over = (date.fromisoformat(finish) - date.fromisoformat(spec.end_date)).days
        diagnostics.append(f"The phases run until {nice(finish)}, {over} day(s) past your end date.")
        suggestions.append({"label": f"Move end date to {nice(finish)}", "changes": {"end_date": finish}})
    if spec.min_instruction_days and taught < spec.min_instruction_days:
        short = spec.min_instruction_days - taught
        diagnostics.append(f"Only {taught} instruction days; {short} short of {spec.min_instruction_days}.")
        last = max((i for i, r in enumerate(rows) if r[0].kind == "instruction"), default=None)
        if last is not None:
            phases = [p.model_dump() for p in spec.phases]
            phases[last].update(unit="days", length=rows[last][3] + short)
            probe = Spec(**{**spec.model_dump(), "phases": phases})
            new_finish = _layout(probe)[-1][2].isoformat()
            changes = {"phases": phases}
            if spec.end_date and new_finish > spec.end_date:
                changes["end_date"] = new_finish
            suggestions.append({"label": f"Add {short} days to {rows[last][0].name} (ends {nice(new_finish)})",
                                "changes": changes})
    if diagnostics:
        return reply(False, "This calendar breaks a stated limit.", diagnostics=diagnostics,
                     suggestions=suggestions, understood=understood, preview=preview)
    problems = check_calendar(spec, rows)
    if problems:
        return reply(False, "The calendar failed the independent check.", diagnostics=problems[:5])

    def entry(title, start, end, metadata):
        return {"title": title, "entry_type": "date_range", "start_date": start, "end_date": end,
                "venue": "", "description": "", "metadata": metadata}

    entries = [entry(p.name, b.isoformat(), e.isoformat(),
                     [f"type: {p.kind}"] + ([f"working days: {n}"] if p.kind != "break" else []))
               for p, b, e, n in rows]
    entries += [entry(s.name, s.start, s.end, ["type: event"]) for s in spec.events]
    entries += [entry(s.name, s.start, s.end, ["type: holiday"]) for s in spec.holidays]
    entries.sort(key=lambda x: x["start_date"])
    notes = [f"Note: '{s.name}' falls outside the term." for s in spec.events
             if s.end < spec.start_date or s.start > finish]
    return reply(True, "Calendar generated.", understood=understood, preview=preview, notes=notes,
                 referenceEntries=entries, detectedScheduleType="Academic Calendar / Date Ranges",
                 startDate=spec.start_date, endDate=finish)
