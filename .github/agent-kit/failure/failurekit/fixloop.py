"""P3.2 bounded fix loop.

Acts only on records the classifier routed to `fix-loop` whose type is on the
configured allowlist. Caps (attempt policy): 3 counted attempts per PR and 2
per failure, or fewer where the row sets fewer. Fix attempts and pushes that fix
AI review findings (P4.2) count; reruns, rebases, infrastructure retries and a
tool's own fix mode do not.

Stop rules, checked before and after every attempt:
  gate-violation, budget-exhausted, same-error-twice, moved-to-unrelated-code,
  protected-path, unclaimed-files, claims-error, not-reproduced.
Any stop ends fixing on the PR and hands it to a person.
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import classifier, paths
from . import config as config_mod
from .claims import CLAIMED, UNCLAIMED, ClaimsChecker
from .sandbox import Patch, Sandbox, SandboxError

STOP_REASONS = (
    "gate-violation", "workflow-changed-by-pr", "not-allowlisted", "budget-exhausted", "same-error-twice",
    "moved-to-unrelated-code", "protected-path", "unclaimed-files", "claims-error", "not-reproduced",
    "sandbox-error", "evidence-error", "changed-files-incomplete",
)
FIX_MODE_TYPES = frozenset({"lint-format", "static-analysis"})
TEST_DIRS = ("tests/", "test/", "**/tests/", "**/__tests__/")


class State:
    """Per-PR attempt history. Stored outside the sandbox, by the trusted caller."""

    def __init__(self, repo: str, pr: int, data: Optional[Dict[str, Any]] = None):
        data = data or {}
        self.repo = repo
        self.pr = int(pr)
        self.attempts: List[Dict[str, Any]] = list(data.get("attempts", []))
        self.uncounted: List[Dict[str, Any]] = list(data.get("uncounted", []))
        self.cost_usd = float(data.get("cost_usd", 0.0))
        self.stopped: Optional[Dict[str, Any]] = data.get("stopped")
        self.seen: Dict[str, List[str]] = dict(data.get("seen", {}))

    def to_json(self) -> Dict[str, Any]:
        return {"repo": self.repo, "pr": self.pr, "attempts": self.attempts, "uncounted": self.uncounted,
                "cost_usd": self.cost_usd, "stopped": self.stopped, "seen": self.seen}

    @classmethod
    def load(cls, path: str, repo: str, pr: int) -> "State":
        if not os.path.exists(path):
            return cls(repo, pr)
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("repo") != repo or int(data.get("pr", -1)) != int(pr):
            raise ValueError("state file belongs to another PR")
        return cls(repo, pr, data)

    def save(self, path: str) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.to_json(), fh, indent=2, sort_keys=True)
        os.replace(tmp, path)

    # Counted --------------------------------------------------------------
    def pr_attempts(self) -> int:
        return len(self.attempts)

    def failure_attempts(self, key: str) -> int:
        return sum(1 for a in self.attempts if a.get("failure_key") == key)

    # Not counted ----------------------------------------------------------
    def record_uncounted(self, kind: str, **detail: Any) -> None:
        if kind not in ("rerun", "rebase", "infra-retry", "tool-fix-mode"):
            raise ValueError("unknown uncounted event: " + kind)
        self.uncounted.append(dict(kind=kind, **detail))


class Agent:
    """Interface for the coding agent, which runs inside the sandbox."""

    def propose_fix(self, record: Dict[str, Any], evidence: Dict[str, Any], history: List[Dict[str, Any]]) -> Patch:
        raise NotImplementedError


class FixLoop:
    def __init__(self, cfg: Dict[str, Any], sandbox: Sandbox, agent: Agent, claims: ClaimsChecker,
                 push: Callable[[Patch, str], Any], rules_yml_text: Optional[str] = None):
        self.cfg = cfg
        self.fl = cfg["fix_loop"]
        self.sandbox = sandbox
        self.agent = agent
        self.claims = claims
        self.push = push
        self.unit_tests_fixable = config_mod.unit_tests_fixable(cfg, rules_yml_text)

    # ------------------------------------------------------------------
    def _stop(self, state: State, reason: str, record: Optional[Dict[str, Any]], **detail: Any) -> Dict[str, Any]:
        assert reason in STOP_REASONS, reason
        stop = {"reason": reason, "job": record.get("job") if record else None,
                "failure_type": record.get("failure_type") if record else None}
        stop.update(detail)
        if state.stopped is None:
            state.stopped = stop
        return {"job": stop["job"], "outcome": "stopped", "reason": reason, "detail": detail}

    def allowlisted(self, failure_type: str) -> bool:
        if failure_type not in classifier.FIX_LOOP_TYPES or failure_type not in self.fl.get("allowlist", []):
            return False
        if failure_type == "unit-test-changed-code" and not self.unit_tests_fixable:
            return False
        return True

    def _cap_for(self, record: Dict[str, Any]) -> int:
        cap = self.fl["per_failure_attempt_cap"]
        row_max = (record.get("retry_budget") or {}).get("max")
        return min(cap, row_max) if isinstance(row_max, int) else cap

    def _budget_left(self, state: State, record: Dict[str, Any], key: str) -> Optional[str]:
        if state.pr_attempts() >= self.fl["pr_attempt_cap"]:
            return "pr-cap"
        if state.failure_attempts(key) >= self._cap_for(record):
            return "failure-cap"
        if state.cost_usd >= float(self.fl.get("cost_budget_usd", 0)):
            return "cost"
        return None

    def _related(self, state: State, run: Dict[str, Any]) -> set:
        related = {paths.normalize(p) for p in run.get("changed_files") or []}
        for a in state.attempts:
            related.update(a.get("locations") or [])
            related.update(a.get("files") or [])
        return related

    def check_paths(self, state: State, files: Sequence[str], failure_type: Optional[str],
                    run: Dict[str, Any], record: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Protected-path and claims checks for any push the agent makes."""
        try:
            files = [paths.normalize(f) for f in files]
        except paths.PathError as exc:
            return self._stop(state, "protected-path", record, error=str(exc))
        own_new_tests = set()
        if failure_type == "test-quality-gate":
            # The PR's own new test files may be fixed for a test-quality failure;
            # existing tests, harness and config never.
            added = {paths.normalize(p) for p in run.get("added_files") or []}
            tests = list(self.cfg.get("test_file_patterns", [])) + list(TEST_DIRS)
            harness = [p for p in self.cfg["protected_paths"] if p not in tests]
            own_new_tests = {f for f in files if f in added and paths.first_match(f, tests)
                             and not paths.first_match(f, harness)}
        protected = [f for f in paths.matching(files, self.cfg["protected_paths"]) if f not in own_new_tests]
        if protected:
            return self._stop(state, "protected-path", record, files=protected)
        status, detail = self.claims.check(files)
        if status == UNCLAIMED:
            return self._stop(state, "unclaimed-files", record, files=files, claims=detail)
        if status != CLAIMED:
            return self._stop(state, "claims-error", record, claims=detail)
        return None

    # ------------------------------------------------------------------
    def run(self, result: Dict[str, Any], run: Dict[str, Any], state: State) -> Dict[str, Any]:
        actions: List[Dict[str, Any]] = []
        if state.stopped:
            return {"stopped": state.stopped, "actions": [{"outcome": "stopped", "reason": state.stopped["reason"], "detail": "earlier stop"}]}
        if result.get("stop_reason"):
            actions.append(self._stop(state, result["stop_reason"], None))
            return {"stopped": state.stopped, "actions": actions}
        if any(r["failure_type"] == "gate-violation" for r in result["jobs"]):
            actions.append(self._stop(state, "gate-violation", None))
            return {"stopped": state.stopped, "actions": actions}

        jobs = {j.get("job"): j for j in run.get("failed_jobs") or []}
        for record in result["jobs"]:
            if record["route"] != "fix-loop":
                actions.append({"job": record["job"], "outcome": "not-acted", "reason": "route " + record["route"]})
                continue
            if not self.allowlisted(record["failure_type"]):
                actions.append({"job": record["job"], "outcome": "not-acted", "reason": "not-allowlisted"})
                continue
            actions.append(self._fix_one(record, jobs.get(record["job"]) or {}, run, state))
            if state.stopped:
                break
        return {"stopped": state.stopped, "actions": actions}

    def _fix_one(self, record: Dict[str, Any], job: Dict[str, Any], run: Dict[str, Any], state: State) -> Dict[str, Any]:
        key = "{}:{}".format(record["job"], record["failure_type"])
        current = dict(job, job=record["job"])
        sig = classifier.signature(current)

        # Reproduce first: an attempt is made only on a failure seen in the sandbox.
        try:
            repro = self.sandbox.reproduce(record["job"])
        except SandboxError as exc:
            return self._stop(state, "sandbox-error", record, error=str(exc)[:300])
        if repro.get("conclusion") not in classifier.FAILED or classifier.signature(dict(repro, job=record["job"])) != sig:
            return self._stop(state, "not-reproduced", record)

        if record["failure_type"] in FIX_MODE_TYPES:
            outcome = self._tool_fix_mode(record, current, run, state)
            if outcome is not None:
                return outcome

        while True:
            stop = self._pre_attempt(record, current, key, run, state)
            if stop:
                return stop
            sig = classifier.signature(current)
            state.seen.setdefault(key, []).append(sig)
            patch = self.agent.propose_fix(record, current, list(state.attempts))
            state.cost_usd += patch.cost_usd
            attempt = {"n": state.pr_attempts() + 1, "kind": "fix", "failure_key": key, "job": record["job"],
                       "failure_type": record["failure_type"], "signature_before": sig,
                       "locations": classifier.locations(current), "files": patch.files, "cost_usd": patch.cost_usd}
            path_stop = self.check_paths(state, patch.files, record["failure_type"], run, record)
            if path_stop:
                attempt["outcome"] = "rejected-" + path_stop["reason"]
                state.attempts.append(attempt)
                return path_stop
            try:
                after = self.sandbox.verify(record["job"], patch)
            except SandboxError as exc:
                attempt["outcome"] = "sandbox-error"
                state.attempts.append(attempt)
                return self._stop(state, "sandbox-error", record, error=str(exc)[:300])
            after = dict(after, job=record["job"])
            attempt["signature_after"] = classifier.signature(after) if after.get("conclusion") in classifier.FAILED else None
            if after.get("conclusion") not in classifier.FAILED:
                attempt["outcome"] = "pushed"
                state.attempts.append(attempt)
                self.push(patch, "fix({}): {} attempt {}".format(record["job"], record["failure_type"], attempt["n"]))
                return {"job": record["job"], "outcome": "pushed", "attempt": attempt["n"]}
            attempt["outcome"] = "still-failing"
            state.attempts.append(attempt)
            current = after

    def _pre_attempt(self, record, current, key, run, state) -> Optional[Dict[str, Any]]:
        sig = classifier.signature(current)
        if sig in state.seen.get(key, []):
            return self._stop(state, "same-error-twice", record, signature=sig)
        if state.attempts:
            try:
                where = set(classifier.locations(current))
            except paths.PathError:
                where = {"<bad path>"}
            unrelated = sorted(where - self._related(state, run))
            if unrelated:
                return self._stop(state, "moved-to-unrelated-code", record, files=unrelated)
        exhausted = self._budget_left(state, record, key)
        if exhausted:
            return self._stop(state, "budget-exhausted", record, which=exhausted)
        return None

    def _tool_fix_mode(self, record, current, run, state) -> Optional[Dict[str, Any]]:
        """The tool's own fix mode, not counted as an attempt. Still path-checked."""
        try:
            patch = self.sandbox.run_fix_mode(record["job"], current.get("tool"))
        except SandboxError:
            return None
        if patch is None or not patch.files:
            return None
        stop = self.check_paths(state, patch.files, record["failure_type"], run, record)
        if stop:
            return stop
        try:
            after = self.sandbox.verify(record["job"], patch)
        except SandboxError:
            return None
        state.record_uncounted("tool-fix-mode", job=record["job"], files=patch.files,
                               passed=after.get("conclusion") not in classifier.FAILED)
        if after.get("conclusion") not in classifier.FAILED:
            self.push(patch, "fix({}): {} via tool fix mode".format(record["job"], record["failure_type"]))
            return {"job": record["job"], "outcome": "pushed", "attempt": None, "via": "tool-fix-mode"}
        return None

    # ------------------------------------------------------------------
    # AI review pushes (P4.2) count toward the PR cap.

    def review_fix(self, state: State, run: Dict[str, Any], finding_ids: Sequence[str], patch: Patch) -> Dict[str, Any]:
        if state.stopped:
            return {"outcome": "stopped", "reason": state.stopped["reason"]}
        if state.pr_attempts() >= self.fl["pr_attempt_cap"]:
            return {"outcome": "cap-reached", "record_reasons_for": list(finding_ids),
                    "note": "PR attempt cap reached: record a reason against each remaining finding; the human reviewer decides."}
        stop = self.check_paths(state, patch.files, None, run, None)
        if stop:
            return stop
        state.cost_usd += patch.cost_usd
        state.attempts.append({"n": state.pr_attempts() + 1, "kind": "review-fix", "failure_key": "review",
                               "finding_ids": list(finding_ids), "files": patch.files, "cost_usd": patch.cost_usd,
                               "outcome": "pushed"})
        self.push(patch, "fix(review): " + ", ".join(finding_ids))
        return {"outcome": "pushed", "attempt": state.pr_attempts()}
