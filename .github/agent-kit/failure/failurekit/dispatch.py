"""Decide whether the collector should start the fix loop.

The collector stays read-only. A follow-up job reads the classification and
dispatches agent-fix-loop only when at least one job is routed to the fix loop
and the run is allowed to be fixed.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional


def allowlisted_fix_jobs(classification: Dict[str, Any], allowlist: Iterable[str]) -> List[Dict[str, Any]]:
    allowed = set(allowlist)
    jobs = []
    for record in classification.get("jobs") or []:
        if not isinstance(record, dict):
            continue
        if record.get("route") == "fix-loop" and record.get("failure_type") in allowed:
            jobs.append(record)
    return jobs


def should_dispatch(classification: Dict[str, Any], allowlist: Optional[Iterable[str]] = None) -> bool:
    if not isinstance(classification, dict):
        return False
    if not classification.get("pr_number"):
        return False
    if classification.get("fixing_allowed") is False:
        return False
    if classification.get("stop_reason"):
        return False
    allow = list(allowlist) if allowlist is not None else ["test-quality-gate"]
    return bool(allowlisted_fix_jobs(classification, allow))
