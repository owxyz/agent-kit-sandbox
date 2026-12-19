#!/usr/bin/env python3
"""The agent runtime's side of P3.6-P3.8, as three steps the runtime calls in its sandbox.

  start    after planning, before editing: claim the plan's paths, cut the work branch from
           latest base, install the pre-push hook that blocks force-pushes over human commits
  attach   after opening the PR: tie the claim to it
  resolve  when the PR conflicts with base: route it through the policy; if every file is
           trivial or cleanly syntax-merged, apply the mechanical resolution, check it
           (resolved lines run and survive mutation, both sides' tests, survival), commit it,
           and record it in the audit log. Anything else is handed off, untouched.

Exit codes: 0 done, 1 refused or handed off (the runtime stops and flags a human), 2 error.
Every step prints one JSON object. Nothing here pushes; the runtime pushes after `resolve`,
through the pre-push hook. See conflicts/RUNTIME.md.
"""
import argparse
import json
import os
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from common import EXIT_BLOCK, EXIT_OK, EXIT_TOOL_ERROR, Git, ToolError  # noqa: E402

AGENT_ROUTES = ("clean", "trivial", "syntax-merged")


def _cli(script, args, cwd):
    done = subprocess.run([sys.executable, os.path.join(HERE, script)] + args, cwd=cwd,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        return done.returncode, json.loads(done.stdout)
    except ValueError:
        raise ToolError("%s %s printed no JSON: %s" % (script, args[:3], done.stderr[-400:]))


def _common(a):
    out = []
    if a.config:
        out += ["--config", a.config]
    return out


def install_hook(repo_dir, config=None, default_branch="origin/main"):
    hooks = Git(repo_dir).out("rev-parse", "--git-path", "hooks").strip()
    hooks = os.path.join(repo_dir, hooks) if not os.path.isabs(hooks) else hooks
    os.makedirs(hooks, exist_ok=True)
    path = os.path.join(hooks, "pre-push")
    cmd = [sys.executable, os.path.join(HERE, "conflicts.py")] + (["--config", config] if config else []) + \
        ["--repo-dir", ".", "pre-push", "--default-branch", default_branch]
    with open(path, "w") as handle:
        handle.write("#!/bin/sh\n# Installed by conflicts/scripts/agent_steps.py: refuse pushes that drop human commits.\n"
                     "exec %s \"$@\"\n" % " ".join(shlex.quote(c) for c in cmd))
    os.chmod(path, 0o755)
    return path


def cmd_start(a):
    store = ["--store", a.store] if a.store else []
    code, claim = _cli("claims.py", _common(a) + store + ["claim", "--repo", a.repo, "--issue", a.issue,
                                                          "--agent", a.agent, "--plan", a.plan, "--branch", a.branch,
                                                          "--repo-dir", a.repo_dir], a.repo_dir)
    if code != EXIT_OK:
        return code, {"step": "claim", "claim": claim,
                      "action": "wait for the paths to clear, or ask the named author; do not edit"}
    git = Git(a.repo_dir)
    git.run("checkout", "-q", "-B", a.branch, a.base)
    hook = install_hook(a.repo_dir, a.config, a.base)
    return EXIT_OK, {"step": "start", "claim": claim["claim"], "branch": a.branch, "pre_push_hook": hook}


def cmd_attach(a):
    store = ["--store", a.store] if a.store else []
    return _cli("claims.py", _common(a) + store + ["attach", "--repo", a.repo, "--issue", a.issue,
                                                   "--pr", str(a.pr)], a.repo_dir)


def _handoff(git, start, why, detail):
    git.run("merge", "--abort", ok=(0, 128))
    git.run("reset", "-q", "--hard", start)
    return EXIT_BLOCK, dict(detail, handed_off=True, why=why,
                            action="leave the PR as it was and flag a human with this report")


def cmd_resolve(a):
    git = Git(a.repo_dir)
    start = git.rev("HEAD")
    base = ["--config", a.config] if a.config else []
    code, plan = _cli("conflicts.py", base + ["--repo-dir", a.repo_dir, "classify", "--main", a.base,
                                              "--head", start, "--include-proposed"]
                      + (["--audit-log", a.audit_log, "--repo", a.repo, "--pr", str(a.pr)] if a.audit_log else []),
                      a.repo_dir)
    if code == EXIT_TOOL_ERROR:
        raise ToolError("classify: %s" % plan.get("error"))
    report = {"classify": {k: plan[k] for k in ("route", "conflicted")},
              "files": [{k: f.get(k) for k in ("path", "rule", "route", "why")} for f in plan["files"]]}
    if plan["route"] == "clean":
        return EXIT_OK, dict(report, resolved=False, why="no conflict with base")
    if plan["route"] not in AGENT_ROUTES or any(f["route"] not in AGENT_ROUTES for f in plan["files"]):
        return EXIT_BLOCK, dict(report, handed_off=True, why="route %s is not one an agent may take" % plan["route"],
                                action="flag a human with this report")
    who = ["-c", "user.name=%s" % a.agent_name, "-c", "user.email=%s" % a.agent_email]
    git.run(*who, "merge", "--no-ff", "--no-commit", a.base, ok=(0, 1))
    for item in plan["files"]:
        with open(os.path.join(a.repo_dir, item["path"]), "w", encoding="utf-8", errors="surrogateescape") as handle:
            text = item["proposed"]
            handle.write(text if text.endswith("\n") else text + "\n")
        git.run("add", "--", item["path"])
    if git.run("diff", "--name-only", "--diff-filter=U", ok=(0,)).stdout.strip():
        return _handoff(git, start, "files are still unmerged after applying the proposals", report)
    git.run(*who, "commit", "-q", "--no-verify", "-m", "Merge %s: agent-resolved conflict (%s)" % (
        a.base, ", ".join(sorted({f["route"] for f in plan["files"]}))))
    merge = git.rev("HEAD")
    checks = {}
    lines = ["%s:%s" % (f["path"], ",".join(str(n) for n in f["resolved_lines"]))
             for f in plan["files"] if f["route"] == "trivial" and f.get("resolved_lines")]
    if lines:
        code, checks["verify_lines"] = _cli("conflicts.py", base + ["verify-lines", "--tree", a.repo_dir,
                                                                    "--lines"] + lines, a.repo_dir)
        if code != EXIT_OK:
            return _handoff(git, start, "resolved lines aren't run, or a mutant survives", dict(report, checks=checks))
    code, checks["both_sides"] = _cli("conflicts.py", base + ["--repo-dir", a.repo_dir, "both-sides", "--result",
                                                              merge, "--main", a.base, "--pr-head", start], a.repo_dir)
    if code != EXIT_OK:
        return _handoff(git, start, "both sides' tests don't pass on the resolution", dict(report, checks=checks))
    code, checks["survival"] = _cli("conflicts.py", base + ["--repo-dir", a.repo_dir, "survival", "--merge", merge],
                                    a.repo_dir)
    if code != EXIT_OK:
        return _handoff(git, start, "a side's hunk was dropped, or a line is in neither parent",
                        dict(report, checks=checks))
    result = dict(report, resolved=True, merge=merge, checks={k: v.get("ok", v.get("exit") == 0)
                                                              for k, v in checks.items()})
    if a.audit_log:
        entry = os.path.join(os.path.dirname(os.path.abspath(a.audit_log)), ".audit-entry.json")
        kinds = sorted({k for f in plan["files"] for k in (f.get("region_kinds") or [f["rule"]])})
        with open(entry, "w") as handle:
            json.dump({"repo": a.repo, "pr": a.pr, "agent": a.agent_name,
                       "kind": "syntax-merge" if all(f["route"] == "syntax-merged" for f in plan["files"]) else "resolution",
                       "conflict_types": kinds, "files": [f["path"] for f in plan["files"]],
                       "checks": result["checks"], "accepted": True, "details": {"merge": merge}}, handle)
        code, rec = _cli("conflicts.py", base + ["audit", "record", "--log", a.audit_log, "--entry", entry], a.repo_dir)
        os.unlink(entry)
        if code != EXIT_OK:
            raise ToolError("audit record failed: %s" % rec.get("error"))
        result["audit_id"] = rec["id"]
    return EXIT_OK, result


def parser():
    top = argparse.ArgumentParser(prog="agent_steps", description=__doc__.split("\n")[0])
    top.add_argument("--config")
    top.add_argument("--repo-dir", default=".")
    top.add_argument("--store")
    sub = top.add_subparsers(dest="command", required=True)
    p = sub.add_parser("start")
    for flag in ("--repo", "--issue", "--agent", "--plan", "--branch"):
        p.add_argument(flag, required=True)
    p.add_argument("--base", default="origin/main")
    p = sub.add_parser("attach")
    p.add_argument("--repo", required=True)
    p.add_argument("--issue", required=True)
    p.add_argument("--pr", type=int, required=True)
    p = sub.add_parser("resolve")
    p.add_argument("--repo", required=True)
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--base", default="origin/main")
    p.add_argument("--audit-log")
    p.add_argument("--agent-name", required=True)
    p.add_argument("--agent-email", required=True)
    p = sub.add_parser("install-hook")
    p.add_argument("--base", default="origin/main")
    return top


def main(argv=None):
    a = parser().parse_args(argv)
    a.repo_dir = os.path.abspath(a.repo_dir)
    try:
        if a.command == "install-hook":
            code, out = EXIT_OK, {"pre_push_hook": install_hook(a.repo_dir, a.config, a.base)}
        else:
            code, out = {"start": cmd_start, "attach": cmd_attach, "resolve": cmd_resolve}[a.command](a)
    except ToolError as error:
        code, out = EXIT_TOOL_ERROR, {"error": str(error)}
    print(json.dumps(dict(out, command=a.command, exit=code), indent=2, sort_keys=True, default=str))
    return code


if __name__ == "__main__":
    sys.exit(main())
