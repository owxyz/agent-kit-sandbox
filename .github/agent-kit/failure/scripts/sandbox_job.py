#!/usr/bin/env python3
"""Commands the fix loop runs inside the sandbox.

reproduce / verify print one FAILURE_EVIDENCE line. propose prints PATCH_JSON.
The original job's signature fields are copied when the gate still fails, so
the loop can tell "same error" from "a different error".
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

MARKER = "FAILURE_EVIDENCE "
PATCH_MARKER = "PATCH_JSON "
GATES = {
    "coverage": "coverage_gate.py",
    "repeat-runs": "repeat_runs_gate.py",
    "fail-before-pass-after": "fail_before_pass_after.py",
    "blocking-suite": "suite_gate.py",
    "quarantine-suite": "suite_gate.py",
    "test-quality": None,
}


def run(cmd, cwd=None, env=None):
    return subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def git(args, cwd):
    proc = run(["git"] + args, cwd=cwd)
    if proc.returncode:
        raise SystemExit("git {} failed: {}".format(" ".join(args), proc.stderr.strip()[:300]))
    return proc.stdout


def clone_pr(repo, branch, dest):
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    if Path(dest).exists():
        run(["rm", "-rf", dest])
    token = os.environ.pop("GITHUB_TOKEN", "") or os.environ.pop("GH_TOKEN", "")
    url = "https://github.com/{}.git".format(repo)
    if token:
        url = "https://x-access-token:{}@github.com/{}.git".format(token, repo)
    proc = run(["git", "clone", "-q", url, dest])
    if proc.returncode:
        raise SystemExit("clone failed: " + proc.stderr.strip()[:300])
    git(["remote", "set-url", "origin", "https://github.com/{}.git".format(repo)], dest)
    git(["checkout", "-q", branch], dest)
    git(["fetch", "-q", "origin", "main"], dest)


def apply_patch(repo_dir, patch_text):
    if not patch_text.strip():
        return
    proc = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=repo_dir,
                          input=patch_text, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode:
        raise SystemExit("git apply failed: " + proc.stderr.strip()[:300])


def harness_root(repo_dir):
    for candidate in (
        Path(repo_dir) / ".github" / "agent-kit" / "test-quality",
        Path("/opt/tq"),
    ):
        if (candidate / "scripts").is_dir():
            return candidate
    raise SystemExit("test-quality harness is missing")


def python_bin():
    for candidate in ("/opt/tq/venv/bin/python", sys.executable):
        if Path(candidate).exists():
            return candidate
    return sys.executable


def gate_script(harness, job):
    name = GATES.get(job)
    if job == "test-quality":
        return None
    if not name:
        # Matrix jobs are the real gates; unknown names still try coverage.
        name = GATES.get("coverage")
    return harness / "scripts" / name


def run_one_gate(repo_dir, job, base_sha, head_sha, agent_pr, owner_approved, bug_fix):
    harness = harness_root(repo_dir)
    script = gate_script(harness, job)
    if script is None:
        codes = []
        for name in ("coverage", "repeat-runs", "fail-before-pass-after", "blocking-suite", "quarantine-suite"):
            codes.append(run_one_gate(repo_dir, name, base_sha, head_sha, agent_pr, owner_approved, bug_fix))
        return 1 if any(c != 0 for c in codes) else 0
    out = "/tmp/tq-findings.json"
    cmd = [python_bin(), str(script), "--repo", repo_dir, "--base-sha", base_sha, "--head-sha", head_sha,
           "--agent-pr", agent_pr, "--owner-approved", owner_approved, "--out", out]
    help_text = run([python_bin(), str(script), "--help"]).stdout
    if "--python" in help_text:
        cmd += ["--python", python_bin()]
        jest = Path("/opt/tq/jest/node_modules/jest/bin/jest.js")
        if jest.exists():
            cmd += ["--jest-bin", str(jest)]
    if "--image" in help_text:
        cmd += ["--image", os.environ.get("TQ_IMAGE", "tq-runner:fixloop")]
    if job == "fail-before-pass-after":
        cmd += ["--bug-fix", bug_fix]
    if job in ("blocking-suite", "quarantine-suite"):
        cmd += ["--suite", "blocking" if job == "blocking-suite" else "quarantine",
                "--quarantine", str(harness / "config" / "quarantine.json")]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(harness / "scripts") + os.pathsep + env.get("PYTHONPATH", "")
    proc = run(cmd, cwd=str(harness / "scripts"), env=env)
    sys.stderr.write(proc.stdout[-2000:] + proc.stderr[-2000:])
    return proc.returncode


def evidence(job, conclusion, original):
    data = {
        "job": job,
        "conclusion": conclusion,
        "tool": (original or {}).get("tool"),
        "exit_code": (original or {}).get("exit_code") if conclusion != "success" else 0,
        "report": (original or {}).get("report") or {},
        "infra": (original or {}).get("infra") or [],
        "env": (original or {}).get("env") or [],
        "error_codes": (original or {}).get("error_codes") or [],
    }
    print(MARKER + json.dumps(data, sort_keys=True))


def load_original():
    path = Path("/task/task.md")
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def cmd_reproduce(args):
    original = load_original()
    dest = "/workspace/repo"
    clone_pr(args.repo, args.branch, dest)
    if args.patch_file:
        apply_patch(dest, Path(args.patch_file).read_text(encoding="utf-8"))
    elif original.get("diff"):
        apply_patch(dest, original["diff"])
    code = run_one_gate(dest, args.job, args.base_sha, args.head_sha, args.agent_pr,
                        args.owner_approved, args.bug_fix)
    evidence(args.job, "success" if code == 0 else "failure", original.get("job") or original)
    return 0


def cmd_propose(args):
    original = load_original()
    dest = "/workspace/repo"
    clone_pr(args.repo, args.branch, dest)
    prompt = original.get("prompt") or Path("/task/task.md").read_text(encoding="utf-8")
    model = args.model or os.environ.get("AGENT_MODEL", "")
    cmd = ["claude", "-p", prompt, "--dangerously-skip-permissions", "--output-format", "text"]
    if model:
        cmd += ["--model", model]
    proc = run(cmd, cwd=dest)
    sys.stderr.write(proc.stderr[-1000:])
    diff = git(["diff"], dest)
    files = [line for line in git(["diff", "--name-only"], dest).splitlines() if line]
    print(PATCH_MARKER + json.dumps({"files": files, "diff": diff, "cost_usd": 0.0}, sort_keys=True))
    return 0


def cmd_push(args):
    original = load_original()
    dest = "/workspace/repo"
    clone_pr(args.repo, args.branch, dest)
    apply_patch(dest, original.get("diff") or "")
    git(["config", "user.name", args.bot_name], dest)
    git(["config", "user.email", args.bot_email], dest)
    git(["add", "-A"], dest)
    git(["commit", "-q", "-m", original.get("message") or "fix: test-quality"], dest)
    proc = run(["git", "push", "origin", "HEAD:{}".format(args.branch)], cwd=dest)
    if proc.returncode:
        raise SystemExit("push failed: " + proc.stderr.strip()[:300])
    print(PATCH_MARKER + json.dumps({"pushed": True}))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("reproduce", "verify", "propose", "push"):
        p = sub.add_parser(name)
        p.add_argument("--repo", required=True)
        p.add_argument("--branch", required=True)
        p.add_argument("--job", default="test-quality")
        p.add_argument("--base-sha", default="")
        p.add_argument("--head-sha", default="")
        p.add_argument("--agent-pr", default="true")
        p.add_argument("--owner-approved", default="false")
        p.add_argument("--bug-fix", default="false")
        p.add_argument("--patch-file")
        p.add_argument("--model", default="")
        p.add_argument("--bot-name", default="owxyz-coding-agent[bot]")
        p.add_argument("--bot-email", default="355238002+owxyz-coding-agent[bot]@users.noreply.github.com")
    args = parser.parse_args(argv)
    if args.cmd in ("reproduce", "verify"):
        return cmd_reproduce(args)
    if args.cmd == "propose":
        return cmd_propose(args)
    return cmd_push(args)


if __name__ == "__main__":
    sys.exit(main())
