"""Mechanical checks. V13 needs only `scope` (work scope, forbidden paths, SPEC status area)."""
import fnmatch
import re

START, END = "<!-- impl-status:start -->", "<!-- impl-status:end -->"
_BLOCK = re.compile(rf"^{re.escape(START)}$(.*?)^{re.escape(END)}$", re.M | re.S)


def status_only_change(old, new):
    """True only if every difference between the two SPEC texts lies inside a status block."""
    if old is None or new is None:
        return False
    counts = {(t.count(START), t.count(END), len(_BLOCK.findall(t))) for t in (old, new)}
    if len(counts) != 1:
        return False
    starts, ends, blocks = counts.pop()
    if not (starts == ends == blocks and blocks > 0):
        return False
    return _BLOCK.sub(START + "\n" + END, old) == _BLOCK.sub(START + "\n" + END, new)


def scope(changes, allowed, forbidden, spec_paths, read_old, read_new):
    """changes: [(status, path)]. Returns (violations, notes).

    SPEC files are judged only by the status-area function: a change outside the area does not
    stop the stage here, it is reported so that it gets the strict treatment later.
    """
    violations, notes = [], []
    for status, path in changes:
        if any(fnmatch.fnmatch(path, pat) for pat in forbidden):
            violations.append(f"forbidden path: {path}")
        elif any(fnmatch.fnmatch(path, pat) for pat in spec_paths):
            if status != "M" or not status_only_change(read_old(path), read_new(path)):
                notes.append(f"spec_outside_status: {path}")
        elif path not in allowed:
            violations.append(f"outside work scope: {path}")
    return violations, notes
