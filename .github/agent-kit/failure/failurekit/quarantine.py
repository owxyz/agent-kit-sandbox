"""Reads the P2.4 quarantine list (gates/test-quality/config/quarantine.json).

Same format and rules as gates/test-quality/scripts/suite_gate.py:
{"version": 1, "tests": [{"id": "path::name", "expires": "YYYY-MM-DD", ...}]}.
An expired entry is not quarantined: it blocks again. Read the file from main.

A list that can't be read counts as empty, so no failure is treated as flaky.
That sends quarantined tests down the normal rows, where tests stay protected
paths and the agent can't edit them.
"""
from __future__ import annotations

import datetime as dt
import json
from typing import List, Optional, Tuple

ID_MAX = 1000


def active_ids(text: Optional[str], today: Optional[dt.date] = None) -> Tuple[List[str], List[str]]:
    """Returns (active ids, problems)."""
    if text is None:
        return [], ["quarantine-list-missing"]
    today = today or dt.date.today()
    try:
        data = json.loads(text)
    except ValueError:
        return [], ["quarantine-list-unreadable"]
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("tests"), list):
        return [], ["quarantine-list-unreadable"]
    active, problems = [], []
    for entry in data["tests"]:
        try:
            test_id = entry["id"]
            expired = dt.date.fromisoformat(entry["expires"]) < today
        except (KeyError, TypeError, ValueError):
            # One bad entry voids the list, as suite_gate.py refuses it too.
            return [], ["quarantine-entry-invalid"]
        if not isinstance(test_id, str) or not test_id or len(test_id) > ID_MAX:
            return [], ["quarantine-entry-invalid"]
        if expired:
            problems.append("quarantine-expired:" + test_id)
        else:
            active.append(test_id)
    return active, problems
