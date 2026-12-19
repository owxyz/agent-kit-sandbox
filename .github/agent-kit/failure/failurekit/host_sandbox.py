"""Reproduce and verify test-quality on the runner's Docker, outside runner.py.

Pilot gates start a nested test container, which runner.py's sandbox cannot do.
This adapter still keeps PR code off the host: each call is a fresh container
built from main's harness, with no model key and no App private key.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Sequence

from .sandbox import MARKER, Patch, Sandbox, SandboxError, parse_evidence


class HostDockerSandbox(Sandbox):
    def __init__(self, image: str, job_commands: Dict[str, Dict[str, List[str]]],
                 github_token: Optional[str] = None, timeout: int = 1800):
        self.image = image
        self.job_commands = job_commands
        self.github_token = github_token
        self.timeout = timeout
        self.task_payload: Dict[str, Any] = {}

    def _command(self, job: str, which: str) -> List[str]:
        cmds = self.job_commands.get(job) or {}
        if which not in cmds:
            raise SandboxError("no {} command configured for job {!r}".format(which, job))
        return list(cmds[which])

    def _run(self, command: Sequence[str], payload: Dict[str, Any]) -> str:
        task_dir = tempfile.mkdtemp(prefix="fixloop-host-")
        task_file = os.path.join(task_dir, "task.md")
        with open(task_file, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.chmod(task_dir, 0o755)
        os.chmod(task_file, 0o644)
        env_args: List[str] = []
        if self.github_token:
            env_args += ["-e", "GITHUB_TOKEN=" + self.github_token]
        argv = ["docker", "run", "--rm", "--network", "bridge",
                "--mount", "type=bind,src={},dst=/task,readonly".format(task_dir),
                "-e", "HOME=/tmp", *env_args, self.image, *command]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=self.timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SandboxError("host docker sandbox failed: {}".format(exc))
        if MARKER not in proc.stdout:
            raise SandboxError("no FAILURE_EVIDENCE from harness: " + (proc.stderr or proc.stdout)[-300:])
        return proc.stdout

    def reproduce(self, job: str) -> Dict[str, Any]:
        return parse_evidence(self._run(self._command(job, "reproduce"), self.task_payload))

    def run_fix_mode(self, job: str, tool: Optional[str]) -> Optional[Patch]:
        return None

    def verify(self, job: str, patch: Patch) -> Dict[str, Any]:
        payload = dict(self.task_payload)
        payload["diff"] = patch.diff
        payload["files"] = list(patch.files)
        return parse_evidence(self._run(self._command(job, "verify"), payload))
