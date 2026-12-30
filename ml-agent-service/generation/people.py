"""One rule for reading teacher and lab-room names, so a second teacher or room is never missed."""
import re

_ROLE = re.compile(r"\((?:[^)]*\b(?:asst|assistant|co-?faculty|in-?charge|coordinator|main|second|2nd)\b[^)]*)\)"
                   r"|\s[-\u2013]\s*(?:lab\s+)?(?:asst\.?|assistant|co-?faculty)\s*$", re.I)
_LEAD = re.compile(r"^\s*(?:(?:lab|faculty)\s+)?(?:asst\.?|assistant|co-?faculty|coordinator)\s*:\s*"
                   r"|^\s*(?:asst\.?|assistant|associate)\s+prof(?:essor\b|\.)?\s*", re.I)
_BETWEEN = re.compile(r"\s*(?:[,;/&+]|\band\b)\s*", re.I)


def split_people(text):
    """'Mrs.Surekha/Mr.Krishna (Asst)' is two people."""
    names = (_LEAD.sub("", _ROLE.sub("", part)).strip() for part in _BETWEEN.split(str(text or "")))
    return [n for n in names if n and n.lower().rstrip(".") not in ("asst", "assistant")]


def venue_keys(venue):
    """'Lab No:3,4' occupies lab 3 and lab 4; 'Lab 3' is the same room as 'Lab No.3'."""
    text = re.sub(r"\b(labs?|room)\s*(?:no\b\.?|number\b)?\s*[:#-]?\s*", r"\1", str(venue or "").lower())
    text = re.sub(r"\s+", "", re.sub(r"\b(?:and|or)\b", ",", text)).replace("labs", "lab")
    parts = re.split(r"[,&+]", text)
    if not all(p.isdigit() or p.startswith(("lab", "room")) for p in parts[1:] if p):
        parts = [text]  # "Block A, Room 101" is one place, not two
    keys, prefix = [], ""
    for part in parts:
        if part.isdigit():
            part = prefix + part
        elif part:
            prefix = re.match(r"\D*", part)[0]
        key = re.sub(r"[^a-z0-9]", "", part)
        if key:
            keys.append(key)
    return keys
