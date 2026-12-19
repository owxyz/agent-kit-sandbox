"""Builds the handoff-quality ledger events (P3.3) from a PR's history.

Events, as metrics.py reads them:
  handoff            a comment by the trusted bot carrying the handoff marker
  agent-asked-again  after a handoff and before resolution: a person's comment
                     that triggers the agent, or a commit by an agent login
  resolved           a later run of the same workflow where that job succeeded,
                     or the PR merged
  abandoned          the PR closed without merging, unresolved

Only the bot's own comments count as handoffs, so a PR author can't post a
fake marker. Comment text is untrusted, but here it only feeds a measurement.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

from .handoff import MARKER_RE

CLASS_RE = re.compile(r"\| Failure class \| `([a-z-]+)`")


def _code_free(text: str) -> str:
    return re.sub(r"(?s)`{3,}.*?`{3,}|`[^`\n]*`", " ", text or "")


def collect(repo: str, pr: Dict[str, Any], comments: Iterable[Dict[str, Any]], commits: Iterable[Dict[str, Any]],
            later_runs: Iterable[Dict[str, Any]], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """later_runs: [{"id", "created_at", "workflow_id", "jobs": [{"name", "conclusion", "completed_at"}]}]"""
    cc = cfg.get("collector") or {}
    bot = cc.get("handoff_bot_login")
    agents = set(cc.get("agent_logins") or [])
    triggers = [re.compile(p, re.I) for p in cc.get("agent_trigger_patterns") or []]
    number = pr.get("number")
    comments = sorted(comments, key=lambda c: c.get("created_at") or "")
    handoffs = []
    for c in comments:
        if (c.get("user") or {}).get("login") != bot or not bot:
            continue
        m = MARKER_RE.search(c.get("body") or "")
        if not m:
            continue
        cls = CLASS_RE.search(c.get("body") or "")
        handoffs.append({"id": "{}#{}:{}:{}".format(repo, number, m.group(1), m.group(2)), "run_id": int(m.group(1)),
                         "job": m.group(2), "at": c.get("created_at"), "failure_type": cls.group(1) if cls else "unknown"})
    events: List[Dict[str, Any]] = []
    for h in handoffs:
        events.append({"event": "handoff", "handoff_id": h["id"], "failure_type": h["failure_type"], "at": h["at"]})
        end = _resolution(h, pr, later_runs)
        end_at = end["at"] if end else None
        for c in comments:
            login = (c.get("user") or {}).get("login")
            at = c.get("created_at") or ""
            if login in agents or login == bot or at <= h["at"] or (end_at and at >= end_at):
                continue
            body = _code_free(c.get("body") or "")
            if any(t.search(body) for t in triggers):
                events.append({"event": "agent-asked-again", "handoff_id": h["id"], "at": at, "via": "comment"})
                break
        for k in commits:
            login = (k.get("author") or {}).get("login")
            at = ((k.get("commit") or {}).get("committer") or {}).get("date") or ""
            if login in agents and at > h["at"] and not (end_at and at >= end_at):
                events.append({"event": "agent-asked-again", "handoff_id": h["id"], "at": at, "via": "agent-commit"})
                break
        if end:
            events.append({"event": end["event"], "handoff_id": h["id"], "at": end["at"]})
    return events


def _resolution(h: Dict[str, Any], pr: Dict[str, Any], later_runs: Iterable[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    best = None
    for r in later_runs:
        if (r.get("created_at") or "") <= h["at"]:
            continue
        for j in r.get("jobs") or []:
            if j.get("name") == h["job"] and j.get("conclusion") == "success":
                at = j.get("completed_at") or r.get("created_at")
                if best is None or at < best["at"]:
                    best = {"event": "resolved", "at": at}
    if pr.get("merged_at") and pr["merged_at"] > h["at"] and (best is None or pr["merged_at"] < best["at"]):
        best = {"event": "resolved", "at": pr["merged_at"]}
    if best is None and pr.get("state") == "closed" and not pr.get("merged_at") and (pr.get("closed_at") or "") > h["at"]:
        best = {"event": "abandoned", "at": pr["closed_at"]}
    return best
