"""Claude Code as the fix-loop agent, run through RuntimeSandbox."""
from __future__ import annotations

import json
from typing import Any, Dict, List

from .fixloop import Agent
from .sandbox import Patch, RuntimeSandbox, SandboxError

PATCH_MARKER = "PATCH_JSON "


def parse_patch(output: str) -> Patch:
    found = None
    for line in output.splitlines():
        if line.startswith(PATCH_MARKER):
            found = line[len(PATCH_MARKER):]
    if found is None:
        raise SandboxError("no PATCH_JSON line in sandbox output")
    data = json.loads(found)
    files = data.get("files") or []
    if not files:
        raise SandboxError("the agent produced no file changes")
    return Patch(files, diff=data.get("diff") or "", cost_usd=float(data.get("cost_usd") or 0.0))


class ClaudeAgent(Agent):
    def __init__(self, sandbox: RuntimeSandbox, prompt_for):
        self.sandbox = sandbox
        self.prompt_for = prompt_for

    def propose_fix(self, record: Dict[str, Any], evidence: Dict[str, Any], history: List[Dict[str, Any]]) -> Patch:
        payload = dict(self.sandbox.task_payload or {})
        payload["prompt"] = self.prompt_for(record, evidence, history)
        payload["job"] = evidence
        self.sandbox.write_task(payload)
        command = self.sandbox._command(record["job"], "propose")
        return parse_patch(self.sandbox._run(command))
