"""P3.7 audit log of agent resolutions. Append-only JSON lines.

  record   one line per agent resolution or redo (also syntax merges and regenerations)
  sample   a seeded random sample of a month's resolutions for the monthly human audit
  judge    record a verdict: correct or not, by tests or human judgment
  report   share of accepted resolutions judged correct, by conflict type, for the autonomy
           register (P0.13)

Resolutions are never scored by text similarity: a record or verdict carrying any
similarity-like field is refused, and the report has no such measure.
"""
import json
import os
import random
import re
import uuid

from common import ToolError, iso

KINDS = ("resolution", "redo", "syntax-merge", "regenerate")
JUDGES = ("tests", "human")
_FORBIDDEN = re.compile(r"simil|bleu|rouge|edit[_-]?distance|levenshtein|codebleu|exact[_-]?match", re.I)


def _forbid_similarity(obj, where="record"):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if _FORBIDDEN.search(str(key)):
                raise ToolError("%s has field %r: resolutions are never scored by text similarity"
                                % (where, key))
            _forbid_similarity(value, where)
    elif isinstance(obj, list):
        for value in obj:
            _forbid_similarity(value, where)


def _read(path):
    entries = []
    if not os.path.exists(path):
        return entries
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            if line.strip():
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    raise ToolError("audit log line %d is corrupt" % number)
    return entries


def _append(path, entry):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def record(path, now, repo, pr, kind, conflict_types, files, checks, accepted, agent=None, details=None):
    if kind not in KINDS:
        raise ToolError("kind must be one of %s" % ", ".join(KINDS))
    entry = {"type": "resolution", "id": uuid.uuid4().hex, "at": iso(now), "repo": repo, "pr": pr,
             "agent": agent, "kind": kind, "conflict_types": sorted(set(conflict_types)), "files": files,
             "checks": checks, "accepted": bool(accepted), "details": details or {}}
    _forbid_similarity(entry)
    _append(path, entry)
    return entry


def redo_count(path, repo, pr):
    return sum(1 for e in _read(path)
               if e.get("type") == "resolution" and e.get("kind") == "redo" and e.get("repo") == repo
               and e.get("pr") == pr)


def judge(path, now, resolution_id, correct, by, judge_name, note=None):
    if by not in JUDGES:
        raise ToolError("a verdict is by tests or by human judgment")
    ids = {e["id"] for e in _read(path) if e.get("type") == "resolution"}
    if resolution_id not in ids:
        raise ToolError("no resolution %s in the audit log" % resolution_id)
    entry = {"type": "verdict", "id": uuid.uuid4().hex, "resolution": resolution_id, "at": iso(now),
             "correct": bool(correct), "by": by, "judge": judge_name, "note": note}
    _forbid_similarity(entry, "verdict")
    _append(path, entry)
    return entry


def _month(entries, month):
    return [e for e in entries if e.get("type") == "resolution" and e["at"].startswith(month)]


def sample(path, month, size, seed=None):
    rows = [e for e in _month(_read(path), month) if e["accepted"]]
    rng = random.Random(seed if seed is not None else month)
    picked = rows if len(rows) <= size else rng.sample(rows, size)
    return {"month": month, "accepted": len(rows), "sampled": [e["id"] for e in picked], "seed": seed or month}


def report(path, month=None):
    entries = _read(path)
    resolutions = [e for e in entries if e.get("type") == "resolution" and (not month or e["at"].startswith(month))]
    verdicts = {}
    for e in entries:
        if e.get("type") == "verdict":
            # A human verdict outranks a test verdict; within a kind, the latest wins.
            prior = verdicts.get(e["resolution"])
            if prior is None or e["by"] == "human" or prior["by"] == "tests":
                verdicts[e["resolution"]] = e
    by_type = {}
    for e in resolutions:
        for kind in e["conflict_types"] or ["unknown"]:
            row = by_type.setdefault(kind, {"resolutions": 0, "accepted": 0, "judged": 0, "correct": 0,
                                            "judged_by_human": 0})
            row["resolutions"] += 1
            if not e["accepted"]:
                continue
            row["accepted"] += 1
            verdict = verdicts.get(e["id"])
            if verdict:
                row["judged"] += 1
                row["correct"] += int(verdict["correct"])
                row["judged_by_human"] += int(verdict["by"] == "human")
    for row in by_type.values():
        row["share_correct"] = round(row["correct"] / row["judged"], 4) if row["judged"] else None
    return {"month": month, "by_conflict_type": by_type,
            "measure": "share of accepted resolutions judged correct, by tests and human judgment",
            "never": "text similarity to a reference resolution"}
