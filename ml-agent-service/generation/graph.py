"""Shared algorithms: name linking, Kahn topological sort, critical path, calendars."""
import re
from datetime import date, timedelta

from .common import WEEK, SpecError, read_time, to_min


def columns(line, count):
    parts = [p.strip() for p in str(line).split("|")]
    return (parts + [""] * count)[:count]


def link(items):
    """Turn each item's 'after' names into exact item names."""
    names = {}
    for item in items:
        if item.name.casefold() in names:
            raise SpecError(f"'{item.name}' is listed twice. Give each its own name.")
        names[item.name.casefold()] = item.name
    for item in items:
        fixed = []
        for ref in item.after:
            target = names.get(ref.casefold())
            if not target:
                raise SpecError(f"'{item.name}' waits for '{ref}', but nothing is called '{ref}'.")
            if target not in fixed:
                fixed.append(target)
        item.after = fixed
    return {item.name: item.after for item in items}


def topo_order(after):
    """Kahn's algorithm. Names one loop if the order is impossible."""
    waiting = {n: len(preds) for n, preds in after.items()}
    follows = {n: [] for n in after}
    for n, preds in after.items():
        for p in preds:
            follows[p].append(n)
    order = [n for n in after if not waiting[n]]
    for n in order:  # the list grows while we walk it
        for s in follows[n]:
            waiting[s] -= 1
            if not waiting[s]:
                order.append(s)
    if len(order) < len(after):
        node, seen = next(n for n in after if waiting[n]), []
        while node not in seen:
            seen.append(node)
            node = next(p for p in after[node] if waiting[p])
        loop = seen[seen.index(node):][::-1]
        raise SpecError(f"These wait on each other in a loop: {' → '.join(loop + loop[:1])}.")
    return order


def cpm(length, after, order):
    """Critical path method: earliest start/finish and slack."""
    es, ef = {}, {}
    for n in order:
        es[n] = max((ef[p] for p in after[n]), default=0)
        ef[n] = es[n] + length[n]
    end = max(ef.values())
    lf = {n: end for n in order}
    for n in reversed(order):
        for p in after[n]:
            lf[p] = min(lf[p], lf[n] - length[n])
    return es, ef, {n: lf[n] - ef[n] for n in order}, end


def critical_chain(es, ef, after):
    node = next(n for n in ef if ef[n] == max(ef.values()))
    chain = [node]
    while True:
        node = next((p for p in after[node] if ef[p] == es[node]), None)
        if node is None:
            return chain[::-1]
        chain.append(node)


def working_days(start, off, holidays=(), count=None, end=None):
    if set(off) >= set(WEEK):
        raise SpecError("Every weekday is marked as off.")
    day, out = date.fromisoformat(start), []
    while (len(out) < count) if count is not None else day.isoformat() <= end:
        if WEEK[day.weekday()] not in off and day.isoformat() not in holidays:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def read_span(text, what):
    parts = re.split(r"\s*(?:-|–|\bto\b)\s*", str(text).strip(), maxsplit=1)
    if len(parts) != 2:
        raise SpecError(f"Write the {what} like 09:30-12:30.")
    start, end = read_time(parts[0], what), read_time(parts[1], what)
    if not start or not end or to_min(end) <= to_min(start):
        raise SpecError(f"The {what} '{text}' isn't a valid range.")
    return f"{start}-{end}"
