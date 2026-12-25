"""Weekly mess menu as a CP-SAT assignment. User rules are hard; variety is the objective."""
import re
from typing import Optional

from ortools.sat.python import cp_model
from pydantic import BaseModel, Field

from .common import WEEK, SpecError, read_days, read_fields, read_time, reply, split
from .schedule_checks import check_menu, mentions


class Meal(BaseModel):
    name: str
    rotating: list[str] = Field(default_factory=list)
    per_day: int = 1
    start: Optional[str] = None
    end: Optional[str] = None
    always: list[str] = Field(default_factory=list)


class Rule(BaseModel):
    dish: str
    kind: str  # only | on | max | min
    days: list[str] = Field(default_factory=list)
    count: Optional[int] = None
    meal: str = ""


class Spec(BaseModel):
    title: str = "Mess menu"
    days: list[str]
    meals: list[Meal]
    rules: list[Rule] = Field(default_factory=list)


CHANGEABLE = {"rules"}


class _Read(BaseModel):
    title: str = ""
    days: list[str] = Field(default_factory=list)
    meals: list[str] = Field(default_factory=list)
    rules: list[str] = Field(default_factory=list)
    unsupported: list[str] = Field(default_factory=list)


_PROMPT = (
    "Extract a hostel mess menu requirement as JSON: title, days (weekdays served), unsupported (other rules), "
    "meals: one string per meal as 'meal|dishes to rotate, separated by ;|how many of those per day|"
    "HH:MM-HH:MM|items served every single time, separated by ;', and rules: one string each as "
    "'dish|rule|value|meal' where rule is only (value: weekdays it is allowed), on (weekdays it must be served), "
    "max, min or exact (value: times per week) or never. meal is empty unless stated."
)


def build_spec(text):
    parsed = read_fields(_Read, _PROMPT, text)
    notes = [f"NOT APPLIED: {u}" for u in parsed.unsupported if u.strip()]
    days = read_days(parsed.days) or list(WEEK)
    if not parsed.days:
        notes.append("Assumed: the menu covers all 7 days.")

    meals = []
    for raw in parsed.meals:
        parts = [p.strip() for p in str(raw).split("|")] + [""] * 5
        name, rotating, count, times, always = parts[:5]
        name = name.title() or "Meal"
        if any(m.name == name for m in meals):
            raise SpecError(f"{name} is listed twice. Put all its dishes in one line.")
        dishes = list({d.casefold(): d for d in split(rotating, r";")}.values())
        fixed = split(always, r";")
        dishes = [d for d in dishes if d.casefold() not in {f.casefold() for f in fixed}]
        found = re.search(r"\d+", count)
        per_day = int(found.group()) if found else (1 if dishes else 0)
        if not found and len(dishes) > 1:
            notes.append(f"Assumed: 1 rotating dish for {name} each day.")
        if per_day > len(dishes):
            raise SpecError(f"{name} asks for {per_day} dishes a day but lists only {len(dishes)}.")
        if not dishes and not fixed:
            raise SpecError(f"{name} has no dishes.")
        start = end = None
        if times:
            pieces = re.split(r"-|–|\bto\b", times)
            if len(pieces) != 2:
                raise SpecError(f"Write the {name} time like 07:30-09:00.")
            start, end = read_time(pieces[0], f"{name} start"), read_time(pieces[1], f"{name} end")
        meals.append(Meal(name=name, rotating=dishes, per_day=per_day, start=start, end=end, always=fixed))
    if not meals:
        raise SpecError("List each meal with its dishes, e.g. 'Breakfast: Idli, Dosa, Upma'.")

    rules = []
    for raw in parsed.rules:
        parts = [p.strip() for p in str(raw).split("|")] + [""] * 4
        dish, kind, value, meal = parts[:4]
        kind = kind.lower()
        if not dish or kind not in {"only", "on", "max", "min", "exact", "never"}:
            notes.append(f"NOT APPLIED: {raw}")
            continue
        scope = [m for m in meals if not meal or m.name.casefold() == meal.casefold()]
        served_daily = any(mentions(dish, f) for m in scope for f in m.always)
        if served_daily and kind in {"only", "max", "never", "exact"}:
            raise SpecError(f"'{dish}' is listed as served every time, so it can't also be limited.")
        if served_daily:
            continue
        if not any(mentions(dish, d) for m in scope for d in m.rotating):
            if kind not in {"on", "min", "exact"}:
                notes.append(f"NOT APPLIED: no dish matching '{dish}'.")
                continue
            if not meal or not scope:
                raise SpecError(f"'{dish}' isn't among any meal's dishes. Say which meal it belongs to.")
            scope[0].rotating.append(dish)
            notes.append(f"Added {dish} to {scope[0].name} because a rule requires it.")
        if kind in {"only", "on"}:
            allowed = read_days([value])
            if not allowed:
                raise SpecError(f"Which days for '{dish}'?")
            rules.append(Rule(dish=dish, kind=kind, days=allowed, meal=meal))
            continue
        number = re.search(r"\d+", value)
        if kind != "never" and not number:
            raise SpecError(f"How many times a week for '{dish}'?")
        n = 0 if kind == "never" else int(number.group())
        if kind in {"max", "never", "exact"}:
            rules.append(Rule(dish=dish, kind="max", count=n, meal=meal))
        if kind in {"min", "exact"}:
            rules.append(Rule(dish=dish, kind="min", count=n, meal=meal))
    return Spec(title=parsed.title or "Mess menu", days=days, meals=meals, rules=rules), notes


def _describe(rule):
    where = f" at {rule.meal}" if rule.meal else ""
    if rule.kind == "only":
        return f"{rule.dish} only on {', '.join(rule.days)}{where}"
    if rule.kind == "on":
        return f"{rule.dish} on {', '.join(rule.days)}{where}"
    return f"{rule.dish} at {'most' if rule.kind == 'max' else 'least'} {rule.count} times a week{where}"


def _build(spec, with_objective):
    model = cp_model.CpModel()
    x = {(mi, dish, day): model.new_bool_var(f"x{mi}_{k}_{day}")
         for mi, meal in enumerate(spec.meals) for k, dish in enumerate(meal.rotating) for day in spec.days}
    for mi, meal in enumerate(spec.meals):
        for day in spec.days:
            model.add(sum(x[mi, d, day] for d in meal.rotating) == meal.per_day)

    literals = []
    for ri, rule in enumerate(spec.rules):
        lit = model.new_bool_var(f"rule{ri}")
        literals.append(lit)
        hits = [(day, var) for (mi, dish, day), var in x.items()
                if mentions(rule.dish, dish) and (not rule.meal or spec.meals[mi].name.casefold() == rule.meal.casefold())]
        if rule.kind == "only":
            for day, var in hits:
                if day not in rule.days:
                    model.add(var == 0).only_enforce_if(lit)
        elif rule.kind == "on":
            for day in rule.days:
                model.add_bool_or([var for d, var in hits if d == day]).only_enforce_if(lit)
        elif rule.kind == "max":
            model.add(sum(var for _, var in hits) <= rule.count).only_enforce_if(lit)
        else:
            model.add(sum(var for _, var in hits) >= rule.count).only_enforce_if(lit)

    if not with_objective:
        model.add_assumptions(literals)
        return model, x, literals
    for lit in literals:
        model.add(lit == 1)

    penalty = []
    pairs = list(zip(spec.days, spec.days[1:]))
    if len(spec.days) == 7:
        pairs.append((spec.days[-1], spec.days[0]))  # the menu repeats weekly
    for mi, meal in enumerate(spec.meals):
        for k, dish in enumerate(meal.rotating):
            for a, b in pairs:
                both = model.new_bool_var(f"c{mi}_{k}_{a}")
                model.add_bool_or([x[mi, dish, a].Not(), x[mi, dish, b].Not(), both])
                penalty.append(10 * both)
        free = [d for d in meal.rotating if not any(mentions(r.dish, d) for r in spec.rules)]
        if len(free) > 1:
            high = model.new_int_var(0, len(spec.days), f"hi{mi}")
            low = model.new_int_var(0, len(spec.days), f"lo{mi}")
            for dish in free:
                count = sum(x[mi, dish, day] for day in spec.days)
                model.add(high >= count)
                model.add(low <= count)
            penalty.append(5 * (high - low))
    for di, day in enumerate(spec.days):
        same = {}
        for mi, meal in enumerate(spec.meals):
            for dish in meal.rotating:
                same.setdefault(dish.casefold(), []).append(x[mi, dish, day])
        for k, lits in enumerate(same.values()):
            if len(lits) > 1:
                extra = model.new_int_var(0, len(lits), f"same{di}_{k}")
                model.add(extra >= sum(lits) - 1)
                penalty.append(3 * extra)
    model.minimize(sum(penalty))
    return model, x, literals


def _run(model, seconds, workers):
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = seconds
    solver.parameters.num_workers = workers
    solver.parameters.random_seed = 42
    return solver, solver.solve(model)


def solve(spec):
    for m in spec.meals:
        fixed = {d.casefold() for d in m.always}
        m.rotating = list({d.casefold(): d for d in m.rotating if d.casefold() not in fixed}.values())
        m.per_day = min(m.per_day, len(m.rotating))
    understood = [["Days", ", ".join(spec.days)]]
    for m in spec.meals:
        text = f"{m.per_day} of {len(m.rotating)} rotating"
        text += f", always {', '.join(m.always)}" if m.always else ""
        text += f", {m.start}-{m.end}" if m.start else ""
        understood.append([m.name, text])
    understood += [["Rule", _describe(r)] for r in spec.rules]

    model, x, _ = _build(spec, True)
    solver, status = _run(model, 10, 8)
    if status == cp_model.INFEASIBLE:
        probe, _, literals = _build(spec, False)
        explainer, _ = _run(probe, 10, 1)
        bad = set(explainer.sufficient_assumptions_for_infeasibility())
        culprits = [i for i, lit in enumerate(literals) if lit.index in bad]
        suggestions = []
        for i in culprits:
            rest = [r for j, r in enumerate(spec.rules) if j != i]
            _, state = _run(_build(spec.model_copy(update={"rules": rest}), True)[0], 8, 8)
            if state in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                suggestions.append({"label": f"Drop: {_describe(spec.rules[i])}",
                                    "changes": {"rules": [r.model_dump() for r in rest]}})
        return reply(False, "These rules contradict each other.", understood=understood, suggestions=suggestions,
                     diagnostics=[f"Conflicting: {_describe(spec.rules[i])}" for i in culprits])
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return reply(False, "The solver ran out of time. Try again.", understood=understood)

    table = {(meal.name, day): meal.always + [d for d in meal.rotating if solver.value(x[mi, d, day])]
             for mi, meal in enumerate(spec.meals) for day in spec.days}
    problems = check_menu(spec, table)
    if problems:
        return reply(False, "The menu failed the independent check, so nothing is shown.", diagnostics=problems[:5])
    entries = [{"title": meal.name, "entry_type": "recurring_weekly", "weekday": day, "start_time": meal.start,
                "end_time": meal.end, "venue": "", "description": "",
                "metadata": [f"menu: {', '.join(table[meal.name, day])}"]}
               for meal in spec.meals for day in spec.days]
    preview = [{"heading": "Weekly menu", "columns": ["Meal"] + [d[:3] for d in spec.days],
                "rows": [[m.name] + [", ".join(table[m.name, d]) for d in spec.days] for m in spec.meals]}]
    return reply(True, "Menu generated.", understood=understood, preview=preview, referenceEntries=entries,
                 detectedScheduleType="Hostel / Mess Menu")
