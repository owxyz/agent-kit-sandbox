"""Loaded by Python at startup when conflicts/scripts/_trace is on PYTHONPATH.
Records which lines of the target files run, and writes them at exit.
Used only by linecheck.py, in a scratch copy of the tree."""
import atexit
import json
import os
import sys
import threading

_TARGETS = set(json.loads(os.environ.get("CONFLICTS_TRACE_TARGETS", "[]")))
_OUT = os.environ.get("CONFLICTS_TRACE_OUT")
_SEEN = {}


def _local(frame, event, arg):
    if event == "line":
        _SEEN[frame.f_code.co_filename].add(frame.f_lineno)
    return _local


def _global(frame, event, arg):
    name = frame.f_code.co_filename
    real = _REAL.get(name)
    if real is None:
        real = _REAL[name] = os.path.realpath(name) if not name.startswith("<") else ""
    if real in _TARGETS:
        _SEEN.setdefault(name, set()).add(frame.f_lineno)
        return _local
    return None


def _dump():
    sys.settrace(None)
    out = {}
    for name, lines in _SEEN.items():
        out.setdefault(_REAL.get(name) or os.path.realpath(name), []).extend(sorted(lines))
    path = os.path.join(_OUT, "trace-%d.json" % os.getpid())
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(out, handle)


_REAL = {}
if _TARGETS and _OUT:
    sys.settrace(_global)
    threading.settrace(_global)
    atexit.register(_dump)
