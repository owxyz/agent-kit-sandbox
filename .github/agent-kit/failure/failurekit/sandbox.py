"""Reproduction and verification in runtime/'s sandbox (P1.1).

The fix loop talks to a `Sandbox` with three calls. `RuntimeSandbox` runs each
one through `runtime/sandbox/runner.py`, so every command gets a fresh
container on an internal network. The command inside is the repository's own
CI command for the job, followed by the harness's report parser, which prints
one line:

    FAILURE_EVIDENCE {"job": ..., "conclusion": ..., "report": {...}, ...}

That line is written inside the sandbox, where PR code runs, so the fix loop
uses it only to stop early or to spend another attempt within the caps. It can
never unlock the fix loop, and every push still faces every gate in CI.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence

MARKER = "FAILURE_EVIDENCE "
DEFAULT_RUNNER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "runtime", "sandbox", "runner.py"
)


class SandboxError(RuntimeError):
    pass


class Patch:
    """Files a fix changes, and its unified diff."""

    def __init__(self, files: Sequence[str], diff: str = "", cost_usd: float = 0.0, source: str = "agent"):
        self.files = sorted(set(files))
        self.diff = diff
        self.cost_usd = float(cost_usd)
        self.source = source

    def to_json(self) -> Dict[str, Any]:
        return {"files": self.files, "cost_usd": self.cost_usd, "source": self.source}


class Sandbox:
    """Interface. Each method returns job evidence in the classifier's shape."""

    def reproduce(self, job: str) -> Dict[str, Any]:
        raise NotImplementedError

    def run_fix_mode(self, job: str, tool: Optional[str]) -> Optional[Patch]:
        raise NotImplementedError

    def verify(self, job: str, patch: Patch) -> Dict[str, Any]:
        raise NotImplementedError


def parse_evidence(output: str) -> Dict[str, Any]:
    found = None
    for line in output.splitlines():
        if line.startswith(MARKER):
            found = line[len(MARKER):]
    if found is None:
        raise SandboxError("no FAILURE_EVIDENCE line in sandbox output")
    try:
        data = json.loads(found)
    except ValueError as exc:
        raise SandboxError("bad FAILURE_EVIDENCE json: {}".format(exc))
    if not isinstance(data, dict):
        raise SandboxError("FAILURE_EVIDENCE must be an object")
    return data


class RuntimeSandbox(Sandbox):
    """Runs job commands with runtime/sandbox/runner.py. Needs Docker and an image."""

    def __init__(self, task_prefix: str, agent: str, image: str, allowlist: str,
                 job_commands: Dict[str, Dict[str, List[str]]], runner: str = DEFAULT_RUNNER,
                 repo: Optional[str] = None, timeout: int = 1800, python: str = sys.executable,
                 extra_args: Optional[Sequence[str]] = None, allow_unpinned: bool = False):
        self.task_prefix = task_prefix
        self.agent = agent
        self.image = image
        self.allowlist = allowlist
        self.job_commands = job_commands
        self.runner = runner
        self.repo = repo
        self.timeout = timeout
        self.python = python
        self.extra_args = list(extra_args or [])
        self.allow_unpinned = allow_unpinned
        self.counter = 0
        self.task_file: Optional[str] = None
        self.task_payload: Optional[Dict[str, Any]] = None

    def argv(self, command: Sequence[str]) -> List[str]:
        self.counter += 1
        argv = [self.python, self.runner, "--task-id", "{}-{}".format(self.task_prefix, self.counter),
                "--agent", self.agent, "--image", self.image, "--allowlist", self.allowlist,
                "--timeout", str(self.timeout)]
        if self.repo:
            argv += ["--repo", self.repo]
        if self.allow_unpinned:
            argv.append("--allow-unpinned")
        argv += list(self.extra_args)
        if self.task_file:
            argv += ["--task-file", self.task_file]
        return argv + ["--"] + list(command)

    def write_task(self, payload: Dict[str, Any]) -> str:
        import tempfile
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, prefix="fixloop-task-")
        json.dump(payload, handle)
        handle.close()
        self.task_file = handle.name
        self.task_payload = payload
        return handle.name

    def _run(self, command: Sequence[str]) -> str:
        proc = subprocess.run(self.argv(command), capture_output=True, text=True, timeout=self.timeout + 120)
        if proc.returncode == 2 and MARKER not in proc.stdout:
            raise SandboxError("sandbox setup failed: " + proc.stderr.strip()[:300])
        return proc.stdout

    def _command(self, job: str, which: str) -> List[str]:
        cmds = self.job_commands.get(job) or {}
        if which not in cmds:
            raise SandboxError("no {} command configured for job {!r}".format(which, job))
        return list(cmds[which])

    def reproduce(self, job: str) -> Dict[str, Any]:
        if self.task_payload is not None:
            self.write_task(self.task_payload)
        return parse_evidence(self._run(self._command(job, "reproduce")))

    def run_fix_mode(self, job: str, tool: Optional[str]) -> Optional[Patch]:
        if "fix_mode" not in (self.job_commands.get(job) or {}):
            return None
        out = self._run(self._command(job, "fix_mode"))
        data = parse_evidence(out)
        files = data.get("changed_files") or []
        return Patch(files, diff=data.get("diff", ""), source="tool-fix-mode") if files else None

    def verify(self, job: str, patch: Patch) -> Dict[str, Any]:
        # Fresh container: the patch travels in the task file, not a leftover workspace.
        payload = dict(self.task_payload or {})
        payload["diff"] = patch.diff
        payload["files"] = list(patch.files)
        self.write_task(payload)
        return parse_evidence(self._run(self._command(job, "verify")))
