#!/usr/bin/env python3
"""P3.6 work claims. See conflicts/CONTRACT.md for the shared interface.

  claim     record a claim from a plan file, after planning and before editing
  extend    add free paths to an existing claim
  attach    tie a claim to the PR it produced
  touch     record activity, so an active claim does not go idle
  release   clear a claim by hand
  sweep     clear claims whose PR merged or closed, or that sat idle for idle_days
  check     exit 0 if every path is claimed by that PR, 1 if not, 2 on error (read-only)
  status    machine-readable summary of active claims, for limits/ and dashboards
  size      soft PR size limit, generated files excluded
  churn     whitespace-only and import-only hunks, renames, files outside the claim
  blame-ignore   the format-once commit is listed in .git-blame-ignore-revs
  hotspots  files that changed often in recent history
  schedule  split planned tasks into non-overlapping waves

Every command prints one JSON document on stdout and a CLAIMS_DECISION line on stderr.
Exit codes: 0 pass, 1 refused or blocked, 2 could not decide (a tool error wins).
"""
import argparse
import datetime
import hashlib
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import churn as churn_mod  # noqa: E402
import schedule as sched  # noqa: E402
from claims_store import open_store  # noqa: E402
from common import (EXIT_BLOCK, EXIT_OK, EXIT_TOOL_ERROR, Git, ToolError, covered_by, iso,  # noqa: E402
                    is_agent_identity, load_config, normalize_path, now_utc, parse_time, paths_overlap)
from ghsource import make_source  # noqa: E402


class Refused(Exception):
    def __init__(self, reason, detail):
        Exception.__init__(self, reason)
        self.reason, self.detail = reason, detail


# Claim lifecycle ---------------------------------------------------------------

def _active(doc, repo):
    return [c for c in doc["claims"] if c["repo"].lower() == repo.lower() and c["status"] == "active"]


def _clear(claim, now, reason, next_action=None):
    claim["status"] = "cleared"
    claim["cleared_at"] = iso(now)
    claim["cleared_reason"] = reason
    claim["next_action"] = next_action
    claim["history"].append({"at": iso(now), "event": "cleared", "reason": reason})


def sweep(doc, repo, source, now, cfg, offline=False):
    """Clear merged, closed and idle claims. Returns the cleared claims."""
    idle = datetime.timedelta(days=cfg["claims"]["idle_days"])
    cleared = []
    for claim in _active(doc, repo):
        activity = parse_time(claim["last_activity"])
        if claim.get("pr") is not None and not offline:
            pr = source.pr(repo, claim["pr"])
            if pr["merged"]:
                _clear(claim, now, "pr-merged")
                cleared.append(claim)
                continue
            if pr["state"] != "open":
                _clear(claim, now, "pr-closed")
                cleared.append(claim)
                continue
            activity = max(activity, parse_time(pr["updated_at"]))
        if now - activity > idle:
            _clear(claim, now, "idle", "re-implement on latest main or close the PR")
            cleared.append(claim)
    return cleared


def _is_human_pr(cfg, pr):
    prefix = cfg["identities"]["agent_label_prefix"]
    return not (pr["author_is_bot"] or is_agent_identity(cfg, login=pr["author"])
                or any(l.startswith(prefix) for l in pr["labels"]))


def blockers(doc, repo, paths, source, cfg, git, now, own_issue=None, own_pr=None):
    """Everything that stops these paths being claimed now."""
    found = []
    active = _active(doc, repo)
    for claim in active:
        if claim["issue"] == own_issue:
            continue
        shared = sorted({p for p in paths for q in claim["paths"] if paths_overlap(p, q)})
        if shared:
            found.append({"kind": "held-by-agent", "issue": claim["issue"], "agent": claim["agent"],
                          "pr": claim.get("pr"), "paths": shared, "action": "wait for the claim to clear"})
    claimed_prs = {c.get("pr") for c in active}
    for pr in source.open_prs(repo):
        if pr["number"] == own_pr:
            continue
        if _claim_for_branch(active, _same_repo_branch(pr, repo)):
            claimed_prs.add(pr["number"])  # opened, not attached yet
        shared = sorted({p for p in paths for f in pr["files"] if paths_overlap(p, f)})
        if not shared:
            continue
        if _is_human_pr(cfg, pr):
            found.append({"kind": "open-human-pr", "pr": pr["number"], "author": pr["author"],
                          "paths": shared, "action": "wait, or ask @%s first" % pr["author"]})
        elif pr["number"] not in claimed_prs:
            found.append({"kind": "unclaimed-agent-pr", "pr": pr["number"], "author": pr["author"],
                          "paths": shared, "action": "wait for that PR to merge or close"})
    hot = sched.hotspots(git, cfg, rev=cfg.get("_hotspot_rev", "HEAD"), now=now)
    mine = sched.hotspot_groups(cfg, paths, hot)
    if mine:
        for claim in active:
            if claim["issue"] == own_issue:
                continue
            theirs = sched.hotspot_groups(cfg, claim["paths"], hot) & mine
            if theirs:
                found.append({"kind": "hotspot-busy", "issue": claim["issue"], "groups": sorted(theirs),
                              "action": "agents run one at a time on frequently changed files; wait"})
    return found


def _same_repo_branch(pr, repo):
    """The PR's head branch, only when it lives in this repo (a fork can't use our branch names)."""
    if pr.get("head_repo") == repo and pr.get("head_ref"):
        return pr["head_ref"]
    return None


def _claim_for_branch(active, branch):
    """An active claim made for this branch and not yet attached to a PR."""
    if not branch:
        return []
    return [c for c in active if c.get("pr") is None and c.get("branch") == branch]


def _read_plan(path, issue):
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
        plan = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as error:
        raise ToolError("cannot read plan %s: %s" % (path, error))
    if not isinstance(plan, dict) or str(plan.get("issue")) != str(issue):
        raise ToolError("plan must be an object whose issue is %s" % issue)
    if not isinstance(plan.get("summary"), str) or not plan["summary"].strip():
        raise ToolError("plan needs a summary; claims are recorded after planning")
    if not isinstance(plan.get("paths"), list) or not plan["paths"]:
        raise ToolError("plan must list the paths it will touch")
    return [normalize_path(p) for p in plan["paths"]], hashlib.sha256(raw).hexdigest()


def cmd_claim(args, cfg, store, source, git, now):
    paths, plan_hash = _read_plan(args.plan, args.issue)

    def apply(doc):
        sweep(doc, args.repo, source, now, cfg)
        if any(c["issue"] == args.issue for c in _active(doc, args.repo)):
            raise ToolError("issue %s already has an active claim; use extend" % args.issue)
        if args.branch and any(c.get("branch") == args.branch for c in _active(doc, args.repo)):
            raise ToolError("branch %s already has an active claim" % args.branch)
        found = blockers(doc, args.repo, paths, source, cfg, git, now, own_pr=args.pr)
        if found:
            return {"claimed": False, "blockers": found}
        claim = {"id": uuid.uuid4().hex, "repo": args.repo, "issue": args.issue, "agent": args.agent,
                 "pr": args.pr, "branch": args.branch, "paths": sorted(set(paths)), "plan_sha256": plan_hash,
                 "status": "active",
                 "created_at": iso(now), "last_activity": iso(now),
                 "history": [{"at": iso(now), "event": "claimed", "paths": sorted(set(paths))}]}
        doc["claims"].append(claim)
        return {"claimed": True, "claim": claim}

    result = store.transact(apply)
    if not result["claimed"]:
        raise Refused("paths are not free", result)
    return result


def _find(doc, repo, issue):
    for claim in _active(doc, repo):
        if claim["issue"] == issue:
            return claim
    raise ToolError("no active claim for issue %s in %s" % (issue, repo))


def cmd_extend(args, cfg, store, source, git, now):
    paths = [normalize_path(p) for p in args.paths]

    def apply(doc):
        sweep(doc, args.repo, source, now, cfg)
        claim = _find(doc, args.repo, args.issue)
        new = [p for p in paths if not covered_by(p, claim["paths"])]
        found = blockers(doc, args.repo, new, source, cfg, git, now, own_issue=args.issue,
                         own_pr=claim.get("pr")) if new else []
        if found:
            return {"extended": False, "blockers": found,
                    "action": "flag a human: the work needs paths someone else holds"}
        claim["paths"] = sorted(set(claim["paths"]) | set(new))
        claim["last_activity"] = iso(now)
        claim["history"].append({"at": iso(now), "event": "extended", "paths": new})
        return {"extended": True, "claim": claim}

    result = store.transact(apply)
    if not result["extended"]:
        raise Refused("extension paths are not free", result)
    return result


def _simple(event):
    def command(args, cfg, store, source, git, now):
        def apply(doc):
            claim = _find(doc, args.repo, args.issue)
            if event == "attached":
                claim["pr"] = args.pr
            if event == "released":
                _clear(claim, now, "released: " + (args.reason or "by hand"))
            else:
                claim["last_activity"] = iso(now)
                claim["history"].append({"at": iso(now), "event": event})
            return {"claim": claim}
        return store.transact(apply)
    return command


def cmd_sweep(args, cfg, store, source, git, now):
    return {"cleared": store.transact(lambda doc: sweep(doc, args.repo, source, now, cfg))}


def check(doc, repo, pr, paths, source, cfg, now, offline=False, branch=None):
    """The contract check. Works on a copy; never writes.

    `branch` is the PR's head branch, passed only for a PR from this repo. It lets the check
    run the moment the PR opens: a claim made for that branch and not yet attached counts.
    """
    doc = json.loads(json.dumps(doc))
    sweep(doc, repo, source, now, cfg, offline=offline)
    active = _active(doc, repo)
    mine = [c for c in active if c.get("pr") == pr]
    by_branch = [c for c in _claim_for_branch(active, branch) if c not in mine]
    mine += by_branch
    held = sorted({p for c in mine for p in c["paths"]})
    unclaimed = [p for p in paths if not covered_by(p, held)]
    return {"repo": repo, "pr": pr, "claimed": not unclaimed, "unclaimed": unclaimed,
            "claims": [c["id"] for c in mine], "claimed_paths": held,
            "matched_by_branch": [c["id"] for c in by_branch]}


def cmd_check(args, cfg, store, source, git, now):
    paths = [normalize_path(p) for p in args.paths]
    if not paths:
        raise ToolError("check needs at least one path")
    result = check(store.read(), args.repo, args.pr, paths, source, cfg, now, offline=args.offline,
                   branch=args.branch)
    if not result["claimed"]:
        raise Refused("paths not claimed by this PR", result)
    return result


def cmd_status(args, cfg, store, source, git, now):
    doc = json.loads(json.dumps(store.read()))
    sweep(doc, args.repo, source, now, cfg, offline=args.offline)
    active = _active(doc, args.repo)
    return {"repo": args.repo, "work_claims_live": True, "active_claims": len(active),
            "agents": sorted({c["agent"] for c in active}),
            "claims": [{k: c[k] for k in ("issue", "agent", "pr", "paths", "last_activity")} for c in active]}


def cmd_size(args, cfg, store, source, git, now):
    result = churn_mod.pr_size(git, cfg, args.base, args.head)
    if result["over"]:
        raise Refused("over the soft size limit", result)
    return result


def cmd_churn(args, cfg, store, source, git, now):
    claimed = None
    if args.claimed is not None:
        claimed = [normalize_path(p) for p in args.claimed]
    elif args.repo and args.pr is not None:
        claimed = check(store.read(), args.repo, args.pr, ["."], source, cfg, now,
                        offline=args.offline, branch=args.branch)["claimed_paths"]
    else:
        raise ToolError("churn needs --claimed, or --repo and --pr with a store")
    flags = churn_mod.churn(git, cfg, args.base, args.head, claimed, refactor_only=args.refactor_only)
    result = {"flags": flags, "blocking": [f for f in flags if f["blocks"]]}
    if result["blocking"]:
        raise Refused("incidental churn", result)
    return result


def cmd_blame_ignore(args, cfg, store, source, git, now):
    problems = churn_mod.check_blame_ignore(git, cfg, args.rev)
    if problems:
        raise Refused("format-once record missing or wrong", {"problems": problems})
    return {"problems": []}


def cmd_hotspots(args, cfg, store, source, git, now):
    hot = sched.hotspots(git, cfg, rev=args.rev, now=now)
    return {"hotspots": hot, "groups": sorted({sched.group_of(cfg, p) for p in hot})}


def cmd_schedule(args, cfg, store, source, git, now):
    try:
        with open(args.tasks, encoding="utf-8") as handle:
            tasks = json.load(handle)
        tasks = [{"id": t["id"], "paths": [normalize_path(p) for p in t["paths"]]} for t in tasks]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ToolError("cannot read tasks %s: %s" % (args.tasks, error))
    hot = sched.hotspots(git, cfg, rev=args.rev, now=now) if git else {}
    return sched.plan_waves(cfg, tasks, hot, split=args.split)


COMMANDS = {
    "claim": (cmd_claim, ("store", "source", "git")),
    "extend": (cmd_extend, ("store", "source", "git")),
    "attach": (_simple("attached"), ("store",)),
    "touch": (_simple("touched"), ("store",)),
    "release": (_simple("released"), ("store",)),
    "sweep": (cmd_sweep, ("store", "source")),
    "check": (cmd_check, ("store", "source?")),
    "status": (cmd_status, ("store", "source?")),
    "size": (cmd_size, ("git",)),
    "churn": (cmd_churn, ("git", "store?", "source?")),
    "blame-ignore": (cmd_blame_ignore, ("git",)),
    "hotspots": (cmd_hotspots, ("git",)),
    "schedule": (cmd_schedule, ("git?",)),
}


def parser():
    top = argparse.ArgumentParser(prog="claims", description=__doc__.split("\n")[0])
    top.add_argument("--config")
    top.add_argument("--store", help="JSON file path, or git:<remote>#<ref>; default $CLAIMS_STORE")
    top.add_argument("--github-fixture", help="read PRs from a JSON file instead of the API")
    top.add_argument("--now", help="ISO time with zone, for tests")
    sub = top.add_subparsers(dest="command", required=True)

    def add(name, *specs):
        p = sub.add_parser(name)
        for spec in specs:
            flags, kw = spec
            p.add_argument(*flags, **kw)
        return p

    repo = (["--repo"], dict(required=True))
    issue = (["--issue"], dict(required=True))
    pr = (["--pr"], dict(type=int))
    pr_req = (["--pr"], dict(type=int, required=True))
    repo_dir = (["--repo-dir"], dict(default="."))
    offline = (["--offline"], dict(action="store_true",
                                   help="judge idleness from the store alone; no GitHub calls"))
    base = (["--base"], dict(required=True))
    branch = (["--branch"], dict(help="the work branch (claim), or the PR's head branch when the PR is "
                                      "from this repo (check, churn): matches a claim not attached yet"))
    head = (["--head"], dict(default="HEAD"))
    add("claim", repo, issue, (["--agent"], dict(required=True)), (["--plan"], dict(required=True)), pr,
        branch, repo_dir, (["--hotspot-rev"], dict(default="HEAD")))
    add("extend", repo, issue, (["--paths"], dict(nargs="+", required=True)), repo_dir,
        (["--hotspot-rev"], dict(default="HEAD")))
    add("attach", repo, issue, pr_req)
    add("touch", repo, issue)
    add("release", repo, issue, (["--reason"], {}))
    add("sweep", repo)
    add("check", repo, pr_req, (["--paths"], dict(nargs="+", required=True)), offline, branch)
    add("status", repo, offline)
    add("size", repo_dir, base, head)
    add("churn", repo_dir, base, head, (["--repo"], {}), pr, offline, branch,
        (["--claimed"], dict(nargs="*")), (["--refactor-only"], dict(action="store_true")))
    add("blame-ignore", repo_dir, (["--rev"], dict(default="HEAD")))
    add("hotspots", repo_dir, (["--rev"], dict(default="HEAD")))
    add("schedule", (["--tasks"], dict(required=True)), (["--repo-dir"], {}), (["--rev"], dict(default="HEAD")),
        (["--split"], dict(action="store_true")))
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    code, result = EXIT_OK, {}
    try:
        cfg = load_config(args.config)
        cfg["_hotspot_rev"] = getattr(args, "hotspot_rev", "HEAD")
        now = now_utc(args.now)
        func, needs = COMMANDS[args.command]
        store = source = git = None
        if "store" in needs or ("store?" in needs and (args.store or os.environ.get("CLAIMS_STORE"))):
            store = open_store(args.store)
        offline = getattr(args, "offline", False)
        if "source" in needs or ("source?" in needs and not offline and store is not None):
            source = make_source(args.github_fixture)
        if "git" in needs or ("git?" in needs and getattr(args, "repo_dir", None)):
            git = Git(args.repo_dir)
            git.rev("HEAD")
        result = func(args, cfg, store, source, git, now)
    except Refused as refused:
        code, result = EXIT_BLOCK, dict(refused.detail, refused=refused.reason)
    except ToolError as error:
        code, result = EXIT_TOOL_ERROR, {"error": str(error)}
    result = dict(result, command=args.command, exit=code)
    print(json.dumps(result, indent=2, sort_keys=True))
    print("CLAIMS_DECISION " + json.dumps({"command": args.command, "exit": code,
                                            "why": result.get("refused") or result.get("error")}),
          file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
