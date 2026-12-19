#!/usr/bin/env python3
"""P3.7 conflict resolution policy and P3.8 conflict guardrails.

P3.8 guardrails
  survival      every hunk each side changed is in the result; lines in neither parent flagged
  scan          every merge in a range: conflicted? agent-authored? survived? -> labels to add
  show          markdown of a resolution against both sides, for the PR
  forcepush     block a push that drops commits a human added
  pre-push      the same, as a git pre-push hook (reads the hook's stdin)

P3.7 policy
  classify      route each conflicted file through the policy's rules, in order
  verify-lines  resolved lines must run under a test and survive no one-token mutant
  both-sides    main's new tests and the PR's new tests pass on the result
  redo-check    a redo is on latest main and passes both sides' tests
  range-diff    after approval, the reviewer gets old-vs-new only
  regenerate    take main's generated file and regenerate it (snapshots: rerun, hand off mismatch)
  audit         record | sample | judge | report

Exit codes: 0 pass, 1 block or goes to a human, 2 could not decide. JSON on stdout.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import audit  # noqa: E402
import checks  # noqa: E402
import guardrails  # noqa: E402
import linecheck  # noqa: E402
import policy  # noqa: E402
from common import EXIT_BLOCK, EXIT_OK, EXIT_TOOL_ERROR, Git, ToolError, load_config, now_utc  # noqa: E402


def _lines_spec(specs):
    """path:1-3,7 -> {path: [1, 2, 3, 7]}"""
    out = {}
    for spec in specs:
        if ":" not in spec:
            raise ToolError("line spec %r must be path:lines" % spec)
        path, ranges = spec.rsplit(":", 1)
        for part in ranges.split(","):
            lo, _, hi = part.partition("-")
            try:
                out.setdefault(path, []).extend(range(int(lo), int(hi or lo) + 1))
            except ValueError:
                raise ToolError("bad line range %r" % part)
    return out


def _load_json(path, default=None):
    if not path:
        return default
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as error:
        raise ToolError("cannot read %s: %s" % (path, error))


def _write(path, text):
    if path:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)


def cmd_survival(a, cfg, git, now):
    if a.merge:
        base, ours, theirs = guardrails.merge_parents(git, a.merge)
        result = git.rev(a.merge)
    else:
        if not (a.base and a.ours and a.theirs and a.result):
            raise ToolError("give --merge, or all of --base --ours --theirs --result")
        base, ours, theirs, result = (git.rev(r) for r in (a.base, a.ours, a.theirs, a.result))
    out = guardrails.survival(git, base, {"ours": ours, "theirs": theirs}, result,
                              _load_json(a.allow_drops, []))
    return (EXIT_OK if out["ok"] else EXIT_BLOCK), out


def cmd_scan(a, cfg, git, now):
    scans = guardrails.scan_merges(git, cfg, a.range)
    labels = guardrails.label_decision(cfg, scans, declared_by_agent=a.agent_resolved)
    report = []
    for s in scans:
        if s["conflicted_files"]:
            base, ours, theirs = guardrails.merge_parents(git, s["merge"])
            report.append(guardrails.both_sides_report(git, base, ours, theirs, s["merge"],
                                                       s["conflicted_files"], s.get("survival")))
    _write(a.report_out, "\n\n".join(report))
    bad = any(s.get("survival") and not s["survival"]["ok"] for s in scans)
    return (EXIT_BLOCK if bad else EXIT_OK), {"merges": scans, "labels_to_add": labels}


def cmd_show(a, cfg, git, now):
    base, ours, theirs = guardrails.merge_parents(git, a.merge)
    files = guardrails.conflicted_files(git, ours, theirs)
    surv = guardrails.survival(git, base, {"ours": ours, "theirs": theirs}, git.rev(a.merge))
    text = guardrails.both_sides_report(git, base, ours, theirs, git.rev(a.merge), files, surv)
    _write(a.out, text)
    return EXIT_OK, {"files": files, "markdown": None if a.out else text}


def cmd_forcepush(a, cfg, git, now):
    out = guardrails.forcepush_lost(git, cfg, a.before, a.after)
    return (EXIT_BLOCK if out["human_lost"] else EXIT_OK), out


def cmd_prepush(a, cfg, git, now):
    pushes, code = [], EXIT_OK
    for line in sys.stdin.read().splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        local_ref, local_sha, remote_ref, remote_sha = parts
        if set(local_sha) == {"0"}:
            item = {"remote_ref": remote_ref, "deleting": True}
            # Deleting a branch drops every commit on it.
            out = guardrails.forcepush_lost(git, cfg, remote_sha, git.rev(a.default_branch))
        else:
            out = guardrails.forcepush_lost(git, cfg, remote_sha, local_sha)
            item = {"remote_ref": remote_ref}
        item.update(out)
        if out["human_lost"]:
            code = EXIT_BLOCK
        pushes.append(item)
    if code:
        sys.stderr.write("push refused: it would drop commits a human added\n")
    return code, {"pushes": pushes}


def cmd_classify(a, cfg, git, now):
    redo = audit.redo_count(a.audit_log, a.repo, a.pr) if a.audit_log and a.repo and a.pr else a.redo_attempts
    out = policy.classify(git, cfg, a.main, a.head, now, redo_attempts=redo)
    if a.proposed_dir:
        for item in out["files"]:
            if item.get("proposed") is not None:
                target = os.path.join(a.proposed_dir, item["path"])
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "w", encoding="utf-8", errors="surrogateescape") as handle:
                    handle.write(item["proposed"])
    if not a.include_proposed:
        for item in out["files"]:
            item.pop("proposed", None)
    return (EXIT_BLOCK if out["route"] in ("human", "split-or-human") else EXIT_OK), out


def cmd_verify(a, cfg, git, now):
    out = linecheck.verify_lines(a.tree, cfg, _lines_spec(a.lines))
    return (EXIT_OK if out["ok"] else EXIT_BLOCK), out


def cmd_both(a, cfg, git, now):
    out = checks.both_sides(git, cfg, a.result, a.main, a.pr_head)
    return (EXIT_OK if out["ok"] else EXIT_BLOCK), out


def cmd_redo(a, cfg, git, now):
    out = checks.redo_check(git, cfg, a.redo, a.main, a.original)
    return (EXIT_OK if out["ok"] else EXIT_BLOCK), out


def cmd_range(a, cfg, git, now):
    approved = a.approved
    if approved is None:
        if not (a.repo and a.pr):
            raise ToolError("give --approved/--not-approved, or --repo and --pr to read it from GitHub")
        from ghsource import make_source
        approved = bool(make_source(a.github_fixture).pr(a.repo, a.pr)["approved"])
    out = checks.range_diff(git, a.old, a.new, a.main, approved)
    _write(a.out, out["comment"] or "")
    return EXIT_OK, out


def cmd_regen(a, cfg, git, now):
    out = checks.regenerate(git, cfg, a.checkout, a.main, a.paths)
    return (EXIT_BLOCK if out["handoff"] else EXIT_OK), out


def cmd_audit(a, cfg, git, now):
    if a.action == "record":
        data = _load_json(a.entry)
        out = audit.record(a.log, now, data.get("repo"), data.get("pr"), data.get("kind"),
                           data.get("conflict_types", []), data.get("files", []), data.get("checks", {}),
                           data.get("accepted", False), data.get("agent"), data.get("details"))
    elif a.action == "sample":
        out = audit.sample(a.log, a.month or now.strftime("%Y-%m"), a.size or cfg["policy"]["audit_sample_size"],
                           a.seed)
    elif a.action == "judge":
        if a.correct is None:
            raise ToolError("judge needs --correct yes or no")
        out = audit.judge(a.log, now, a.id, a.correct == "yes", a.by, a.judge, a.note)
    else:
        out = audit.report(a.log, a.month)
    return EXIT_OK, out


def parser():
    top = argparse.ArgumentParser(prog="conflicts", description=__doc__.split("\n")[0])
    top.add_argument("--config")
    top.add_argument("--repo-dir", default=".")
    top.add_argument("--now")
    sub = top.add_subparsers(dest="command", required=True)
    p = sub.add_parser("survival")
    for flag in ("--merge", "--base", "--ours", "--theirs", "--result", "--allow-drops"):
        p.add_argument(flag)
    p = sub.add_parser("scan")
    p.add_argument("--range", required=True)
    p.add_argument("--report-out")
    p.add_argument("--agent-resolved", action="store_true",
                   help="the agent says it resolved a conflict (e.g. while rebasing)")
    p = sub.add_parser("show")
    p.add_argument("--merge", required=True)
    p.add_argument("--out")
    p = sub.add_parser("forcepush")
    p.add_argument("--before", required=True)
    p.add_argument("--after", required=True)
    p = sub.add_parser("pre-push")
    p.add_argument("--default-branch", default="origin/main")
    p.add_argument("remote", nargs="*")
    p = sub.add_parser("classify")
    p.add_argument("--main", required=True)
    p.add_argument("--head", default="HEAD")
    p.add_argument("--repo")
    p.add_argument("--pr", type=int)
    p.add_argument("--audit-log")
    p.add_argument("--redo-attempts", type=int, default=0)
    p.add_argument("--proposed-dir", help="write mechanical resolutions here")
    p.add_argument("--include-proposed", action="store_true")
    p = sub.add_parser("verify-lines")
    p.add_argument("--tree", required=True)
    p.add_argument("--lines", nargs="+", required=True, help="path:1-3,7")
    p = sub.add_parser("both-sides")
    p.add_argument("--result", required=True)
    p.add_argument("--main", required=True)
    p.add_argument("--pr-head", required=True)
    p = sub.add_parser("redo-check")
    p.add_argument("--redo", required=True)
    p.add_argument("--main", required=True)
    p.add_argument("--original", required=True)
    p = sub.add_parser("range-diff")
    p.add_argument("--old", required=True)
    p.add_argument("--new", required=True)
    p.add_argument("--main", required=True)
    p.add_argument("--approved", dest="approved", action="store_true", default=None)
    p.add_argument("--not-approved", dest="approved", action="store_false")
    p.add_argument("--repo")
    p.add_argument("--pr", type=int)
    p.add_argument("--github-fixture")
    p.add_argument("--out")
    p = sub.add_parser("regenerate")
    p.add_argument("--checkout", required=True)
    p.add_argument("--main", required=True)
    p.add_argument("--paths", nargs="+", required=True)
    p = sub.add_parser("audit")
    p.add_argument("action", choices=["record", "sample", "judge", "report"])
    p.add_argument("--log", required=True)
    p.add_argument("--entry")
    p.add_argument("--month")
    p.add_argument("--size", type=int)
    p.add_argument("--seed")
    p.add_argument("--id")
    p.add_argument("--correct", choices=["yes", "no"])
    p.add_argument("--by", choices=list(audit.JUDGES), default="human")
    p.add_argument("--judge")
    p.add_argument("--note")
    return top


COMMANDS = {"survival": cmd_survival, "scan": cmd_scan, "show": cmd_show, "forcepush": cmd_forcepush,
            "pre-push": cmd_prepush, "classify": cmd_classify, "verify-lines": cmd_verify,
            "both-sides": cmd_both, "redo-check": cmd_redo, "range-diff": cmd_range,
            "regenerate": cmd_regen, "audit": cmd_audit}
NO_GIT = {"verify-lines", "audit"}


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        cfg = load_config(a.config)
        now = now_utc(a.now)
        git = None
        if a.command not in NO_GIT:
            git = Git(a.repo_dir)
            git.rev("HEAD")
        code, out = COMMANDS[a.command](a, cfg, git, now)
    except ToolError as error:
        code, out = EXIT_TOOL_ERROR, {"error": str(error)}
    out = dict(out, command=a.command, exit=code)
    print(json.dumps(out, indent=2, sort_keys=True, default=str))
    print("CONFLICTS_DECISION " + json.dumps({"command": a.command, "exit": code,
                                               "route": out.get("route"), "error": out.get("error")}),
          file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
