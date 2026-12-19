"""G3.2: run the bounded fix loop with durable state, claims and the sandbox.

  python -m failurekit.loop_run --config C --evidence E --classification R --state S ...
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List

from . import config as config_mod, handoff
from .agent import ClaudeAgent
from .claims import ClaimsChecker
from .dispatch import allowlisted_fix_jobs, should_dispatch
from .fixloop import FixLoop, State
from .host_sandbox import HostDockerSandbox
from .sandbox import Patch, RuntimeSandbox, SandboxError


HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
JOB_SCRIPT = os.path.join(ROOT, "scripts", "sandbox_job.py")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _load_json(path: str) -> Any:
    return json.loads(_read(path))


def job_commands(job: str, args) -> Dict[str, List[str]]:
    script = args.job_script or JOB_SCRIPT
    common = ["--repo", args.repo, "--branch", args.branch, "--job", job,
              "--base-sha", args.base_sha, "--head-sha", args.head_sha,
              "--agent-pr", "true", "--owner-approved", "false", "--bug-fix", args.bug_fix]
    return {
        "reproduce": ["python3", script, "reproduce"] + common,
        "verify": ["python3", script, "verify"] + common,
        "propose": ["python3", script, "propose"] + common + ["--model", args.model],
        "push": ["python3", script, "push"] + common + ["--bot-name", args.bot_name, "--bot-email", args.bot_email],
    }


def prompt_for(record, evidence, history):
    return (
        "CI failed on this pull request. Fix only the classified failure. "
        "Do not edit workflows, secrets, harness files or existing tests unless the failure is "
        "test-quality-gate and the file is a test this PR added. "
        "Failure type: {failure_type}. Job: {job}. "
        "Locations: {locations}. Previous attempts: {n}."
    ).format(failure_type=record.get("failure_type"), job=record.get("job"),
             locations=", ".join((record.get("signals") or {}).get("locations") or []) or "(none)",
             n=len(history))


def push_patch(sandbox: RuntimeSandbox, patch: Patch, message: str) -> None:
    payload = dict(sandbox.task_payload or {})
    payload["diff"] = patch.diff
    payload["files"] = list(patch.files)
    payload["message"] = message
    sandbox.write_task(payload)
    # Any configured job has the same push command shape; use the first.
    job = next(iter(sandbox.job_commands))
    out = sandbox._run(sandbox._command(job, "push"))
    if "PATCH_JSON" not in out and "pushed" not in out:
        raise SandboxError("push did not confirm: " + out[-300:])


def run(args) -> int:
    cfg = config_mod.load(args.config)
    evidence = _load_json(args.evidence)
    classification = _load_json(args.classification)
    allowlist = cfg.get("fix_loop", {}).get("allowlist") or []
    if not should_dispatch(classification, allowlist):
        print(json.dumps({"outcome": "not-acted", "reason": "no allowlisted fix-loop records"}))
        return 0

    state = State.load(args.state, args.repo, args.pr)
    jobs = allowlisted_fix_jobs(classification, allowlist)
    commands = {}
    originals = {j.get("job"): j for j in evidence.get("failed_jobs") or []}
    for record in jobs:
        commands[record["job"]] = job_commands(record["job"], args)

    extra = []
    if args.pr:
        extra += ["--pr", str(args.pr)]
    if args.branch:
        extra += ["--branch", args.branch]
    if args.model_key_file:
        extra += ["--model-key-file", args.model_key_file]
    if args.github_token_file:
        extra += ["--github-token-file", args.github_token_file]

    token = None
    if args.github_token_file and os.path.exists(args.github_token_file):
        token = _read(args.github_token_file).strip()
    if args.harness_image:
        harness = HostDockerSandbox(args.harness_image, commands, github_token=token, timeout=args.timeout)
    else:
        harness = RuntimeSandbox(
            "fix-{}".format(args.pr), args.agent_name, args.image, args.allowlist,
            commands, runner=args.runner, repo=args.repo, timeout=args.timeout,
            extra_args=extra, allow_unpinned=False,
        )
    agent_box = RuntimeSandbox(
        "fix-agent-{}".format(args.pr), args.agent_name, args.image, args.allowlist,
        commands, runner=args.runner, repo=args.repo, timeout=args.timeout,
        extra_args=extra, allow_unpinned=False,
    )
    first_job = jobs[0]["job"]
    harness.task_payload = {"job": originals.get(first_job) or {}, "repo": args.repo, "pr": args.pr}
    agent_box.task_payload = dict(harness.task_payload)

    claims_cmd = list(cfg["fix_loop"]["claims_command"])
    if args.claims_store:
        claims_cmd += ["--store", args.claims_store]
    claims = ClaimsChecker(claims_cmd, args.repo, args.pr)

    def push(patch, message):
        push_patch(agent_box, patch, message)

    rules = _read(args.rules_yml) if args.rules_yml else None
    loop = FixLoop(cfg, harness, ClaudeAgent(agent_box, prompt_for), claims, push, rules)
    result = loop.run(classification, evidence, state)
    state.save(args.state)

    handoff_path = args.handoff_out
    if result.get("stopped") and handoff_path:
        record = next((r for r in classification["jobs"] if r.get("job") == result["stopped"].get("job")),
                      classification["jobs"][0])
        job = originals.get(record.get("job")) or {}
        body = handoff.render(record, job, state.attempts, cfg, stopped=state.stopped, rules_yml_text=rules)
        with open(handoff_path, "w", encoding="utf-8") as fh:
            fh.write(body)

    print(json.dumps({"outcome": result, "state": state.to_json()}, indent=2, sort_keys=True))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="G3.2 CI fix loop")
    p.add_argument("--config", required=True)
    p.add_argument("--evidence", required=True)
    p.add_argument("--classification", required=True)
    p.add_argument("--state", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--branch", required=True)
    p.add_argument("--base-sha", required=True)
    p.add_argument("--head-sha", required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--harness-image")
    p.add_argument("--allowlist", required=True)
    p.add_argument("--runner", required=True)
    p.add_argument("--claims-store")
    p.add_argument("--rules-yml")
    p.add_argument("--model", default="")
    p.add_argument("--model-key-file")
    p.add_argument("--github-token-file")
    p.add_argument("--agent-name", default="claude-code")
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--bug-fix", default="false")
    p.add_argument("--bot-name", default="owxyz-coding-agent[bot]")
    p.add_argument("--bot-email", default="355238002+owxyz-coding-agent[bot]@users.noreply.github.com")
    p.add_argument("--job-script")
    p.add_argument("--handoff-out")
    p.add_argument("--fixture-sandbox", help="JSON file driving a fake sandbox for tests")
    args = p.parse_args(argv)
    try:
        if args.fixture_sandbox:
            return run_fixture(args)
        return run(args)
    except (OSError, ValueError, KeyError, SandboxError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2


def run_fixture(args) -> int:
    """Test double: no Docker. Fixture JSON names repro/verify results and patches."""
    from .sandbox import Sandbox

    cfg = config_mod.load(args.config)
    evidence = _load_json(args.evidence)
    classification = _load_json(args.classification)
    fixture = _load_json(args.fixture_sandbox)
    state = State.load(args.state, args.repo, args.pr)

    class FixtureSandbox(Sandbox):
        def __init__(self):
            self.verify_results = list(fixture.get("verify") or [])

        def reproduce(self, job):
            return fixture["reproduce"]

        def run_fix_mode(self, job, tool):
            return None

        def verify(self, job, patch):
            return self.verify_results.pop(0)

    class FixtureAgent(ClaudeAgent):
        def __init__(self):
            self.patches = [Patch(p["files"], diff=p.get("diff", ""), cost_usd=p.get("cost_usd", 0))
                            for p in fixture.get("patches") or []]

        def propose_fix(self, record, evidence, history):
            return self.patches.pop(0)

    pushes = []
    claims_cmd = fixture.get("claims_command") or list(cfg["fix_loop"]["claims_command"])
    if args.claims_store:
        claims_cmd = list(claims_cmd) + ["--store", args.claims_store]
    claims = ClaimsChecker(claims_cmd, args.repo, args.pr)
    loop = FixLoop(cfg, FixtureSandbox(), FixtureAgent(), claims, lambda p, m: pushes.append(m),
                   _read(args.rules_yml) if args.rules_yml else None)
    result = loop.run(classification, evidence, state)
    state.save(args.state)
    print(json.dumps({"outcome": result, "pushes": pushes, "state": state.to_json()}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
