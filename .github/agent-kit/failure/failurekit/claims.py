"""Adapter for the P3.6 work-claims CLI owned by conflicts/.

Contract: `claims check --repo R --pr N --paths P...` exits 0 when every path is
claimed by that PR, 1 when any is not, 2 on error. Anything else, a timeout or
a missing binary counts as an error, and an error stops the fix loop.
"""
from __future__ import annotations

import subprocess
from typing import List, Sequence, Tuple

CLAIMED, UNCLAIMED, ERROR = "claimed", "unclaimed", "error"


class ClaimsChecker:
    def __init__(self, command: Sequence[str], repo: str, pr: int, timeout: float = 30.0):
        self.command = list(command)
        self.repo = repo
        self.pr = int(pr)
        self.timeout = timeout

    def argv(self, paths: Sequence[str]) -> List[str]:
        return self.command + ["check", "--repo", self.repo, "--pr", str(self.pr), "--paths"] + list(paths)

    def check(self, paths: Sequence[str]) -> Tuple[str, str]:
        if not paths:
            return CLAIMED, "no paths"
        try:
            proc = subprocess.run(self.argv(paths), capture_output=True, text=True, timeout=self.timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            return ERROR, "claims CLI did not run: {}".format(type(exc).__name__)
        detail = (proc.stdout or proc.stderr or "").strip()[:500]
        if proc.returncode == 0:
            return CLAIMED, detail
        if proc.returncode == 1:
            return UNCLAIMED, detail
        return ERROR, "exit {}: {}".format(proc.returncode, detail)
