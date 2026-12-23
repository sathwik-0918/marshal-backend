"""What the generator understood, for the user to check."""
from datetime import date


def _nice(iso):
    return date.fromisoformat(iso).strftime("%a %d %b %Y")


def summarize(spec, notes):
    def assumed(*prefixes):
        return any(n.startswith(prefixes) for n in notes)

    end = _nice(spec.end_date) if spec.end_date else "no end date given"
    days_off = spec.skip_weekdays + [_nice(d) for d in spec.skip_dates]
    rules = [
        ("Window", f"{_nice(spec.start_date)} to {end}", not spec.end_date),
        ("Days off", ", ".join(days_off) or "none", assumed("Assumed: no exams on Sundays")),
        ("Sessions", " · ".join(f"{s.label} {s.start_time} ({s.duration_minutes} min)" for s in spec.sessions),
         assumed("Assumed: sessions", "Assumed: 2-hour")),
        ("Free days between", str(spec.min_gap_days), assumed("No free days required")),
        ("Papers per day", "1" if spec.min_gap_days else str(spec.max_per_day), assumed("Assumed: at most 1")),
        ("Layout", "spread out" if spec.objective == "spread" else "finish early", False),
    ]
    papers = []
    for e in spec.exams:
        limits = [
            f"on {_nice(e.fixed_date)}" if e.fixed_date else "",
            f"session {e.fixed_session}" if e.fixed_session else "",
            f"from {_nice(e.not_before)}" if e.not_before else "",
            f"by {_nice(e.not_after)}" if e.not_after else "",
            f"{e.duration_minutes} min" if e.duration_minutes else "",
        ]
        papers.append({"subject": e.subject, "groups": ", ".join(e.groups) or "everyone",
                       "limits": ", ".join(x for x in limits if x)})
    return {"rules": [{"label": a, "value": b, "assumed": c} for a, b, c in rules], "papers": papers}
