"""P3.3 handoff-quality metric: share of handoffs resolved without asking the agent again.

Reads a JSONL ledger of events, one object per line:
  {"event": "handoff", "handoff_id": "...", "failure_type": "...", "at": "ISO-8601"}
  {"event": "agent-asked-again", "handoff_id": "...", "at": "..."}
  {"event": "resolved", "handoff_id": "...", "at": "..."}
  {"event": "abandoned", "handoff_id": "...", "at": "..."}   # PR closed unresolved

A handoff counts once it is resolved or abandoned. It is a success only if it
was resolved with no agent-asked-again event before the resolution.
Target 80% (plan, P3.3).

Exit codes for --check: 0 meets target, 1 below target, 2 too few closed handoffs or bad input.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from typing import Any, Dict, Iterable, List

EVENTS = ("handoff", "agent-asked-again", "resolved", "abandoned")


def compute(events: Iterable[Dict[str, Any]], target: float = 0.8) -> Dict[str, Any]:
    by_id: Dict[str, Dict[str, Any]] = {}
    for e in sorted(events, key=lambda e: (str(e.get("at", "")),)):
        kind, hid = e.get("event"), e.get("handoff_id")
        if kind not in EVENTS or not hid:
            continue
        h = by_id.setdefault(hid, {"type": None, "asked": False, "end": None})
        if kind == "handoff":
            h["type"] = e.get("failure_type") or "unknown"
        elif h["end"] is not None:
            continue  # events after the end don't change the outcome
        elif kind == "agent-asked-again":
            h["asked"] = True
        else:
            h["end"] = kind
    closed = [h for h in by_id.values() if h["type"] and h["end"]]
    good = [h for h in closed if h["end"] == "resolved" and not h["asked"]]
    per_type: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
    for h in closed:
        per_type[h["type"]][1] += 1
        if h in good:
            per_type[h["type"]][0] += 1
    rate = len(good) / len(closed) if closed else None
    return {
        "closed": len(closed), "resolved_without_asking": len(good),
        "open": sum(1 for h in by_id.values() if h["type"] and not h["end"]),
        "rate": rate, "target": target, "meets_target": rate is not None and rate >= target,
        "by_failure_type": {k: {"good": v[0], "closed": v[1]} for k, v in sorted(per_type.items())},
    }


def read_ledger(path: str) -> List[Dict[str, Any]]:
    out = []
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    raise ValueError("line {} is not JSON".format(n))
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--ledger", required=True)
    p.add_argument("--target", type=float, default=0.8)
    p.add_argument("--min-samples", type=int, default=20)
    p.add_argument("--check", action="store_true")
    a = p.parse_args(argv)
    try:
        report = compute(read_ledger(a.ledger), a.target)
    except (OSError, ValueError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    if not a.check:
        return 0
    if report["closed"] < a.min_samples:
        return 2
    return 0 if report["meets_target"] else 1


if __name__ == "__main__":
    sys.exit(main())
