"""P3.7 checks that run after an agent resolution or redo:

  both_sides      the tests main added since the branch point and the PR's own new tests pass
                  on the result, each taken from its own side so the resolution can't weaken them
  redo_check      a redo sits on latest main, doesn't conflict, and passes both sides' tests
                  (the PR's from its original head)
  range_diff      for an approved PR, the reviewer sees only what changed between versions
  regenerate      the generated-file rule: take main's version, regenerate, or for snapshots
                  rerun and hand off any mismatch
"""
import io
import os
import shutil
import subprocess
import tarfile
import tempfile

import guardrails
import linecheck
from common import ToolError, matches_any


def test_files(git, cfg, a, b):
    patterns = cfg["policy"]["test_file_patterns"]
    return sorted(p for status, p, _old in git.changed_files(a, b)
                  if status in "AMR" and matches_any(p, patterns))


def materialize(git, rev, target):
    data = subprocess.run(["git", "archive", "--format=tar", rev], cwd=git.dir, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE)
    if data.returncode != 0:
        raise ToolError("git archive %s failed: %s" % (rev, data.stderr.decode(errors="replace")[-300:]))
    with tarfile.open(fileobj=io.BytesIO(data.stdout)) as archive:
        for member in archive.getmembers():
            if member.name.startswith("/") or ".." in member.name.split("/"):
                raise ToolError("unsafe path in archive: %s" % member.name)
        archive.extractall(target)


def _modules(files):
    return " ".join(f[:-3].replace("/", ".") for f in files if f.endswith(".py"))


def _run_files(cfg, root, files):
    template = cfg["policy"].get("test_files_command", "python3 -m unittest {modules}")
    command = template.replace("{files}", " ".join(files)).replace("{modules}", _modules(files))
    code, tail = linecheck.run_tests(command, root)
    return {"command": command, "passed": code == 0, "exit": code, "output_tail": tail[-1500:]}


def both_sides(git, cfg, result, main, pr_head, base=None):
    base = base or git.merge_base(main, pr_head)
    main_tests = test_files(git, cfg, base, main)
    pr_tests = test_files(git, cfg, base, pr_head)
    shared = sorted(set(main_tests) & set(pr_tests))
    differing = [p for p in shared if git.show_file(main, p) != git.show_file(pr_head, p)]
    out = {"main_tests": main_tests, "pr_tests": pr_tests, "runs": {}}
    if differing:
        out.update(ok=False, problem="both sides changed the same test files: %s" % ", ".join(differing))
        return out
    work = tempfile.mkdtemp(prefix="conflicts-bothsides-")
    try:
        materialize(git, result, work)
        replaced = []
        for rev, files in ((main, main_tests), (pr_head, pr_tests)):
            for path in files:
                text = git.show_file(rev, path)
                target = os.path.join(work, path)
                current = None
                if os.path.exists(target):
                    with open(target, encoding="utf-8", errors="surrogateescape") as handle:
                        current = handle.read()
                if current != text:
                    replaced.append(path)
                os.makedirs(os.path.dirname(target) or work, exist_ok=True)
                with open(target, "w", encoding="utf-8", errors="surrogateescape") as handle:
                    handle.write(text)
        out["tests_restored_from_their_side"] = replaced
        for side, files in (("main", main_tests), ("pr", pr_tests)):
            out["runs"][side] = _run_files(cfg, work, files) if files else {"passed": True, "note": "no new tests"}
    finally:
        shutil.rmtree(work, ignore_errors=True)
    out["ok"] = all(r["passed"] for r in out["runs"].values())
    return out


def redo_check(git, cfg, redo_head, main, original_head):
    problems = []
    main_sha = git.rev(main)
    if git.merge_base(redo_head, main) != main_sha:
        problems.append("the redo is not on latest main")
        if guardrails.conflicted_files(git, redo_head, main):
            problems.append("the redo conflicts with main again: hand off, don't redo again")
    original_base = git.merge_base(main, original_head)
    tests = both_sides(git, cfg, redo_head, main, original_head, base=original_base)
    if not tests["ok"]:
        problems.append(tests.get("problem") or "both sides' tests fail on the redo")
    return {"ok": not problems, "problems": problems, "tests": tests,
            "route": "accept" if not problems else "human"}


def range_diff(git, old_head, new_head, main, approved):
    old_base = git.merge_base(main, old_head)
    new_base = git.merge_base(main, new_head)
    text = git.out("range-diff", "--no-color", "%s..%s" % (old_base, old_head),
                   "%s..%s" % (new_base, new_head))
    body = None
    if approved:
        body = "\n".join([
            "## This PR was redone after approval",
            "", "The approval is void. Check only what changed between the approved version and this one:",
            "", "```", text.rstrip(), "```", "",
            "`git range-diff %s..%s %s..%s`" % (old_base[:12], old_head[:12], new_base[:12], new_head[:12])])
    return {"approved": approved, "review_voided": bool(approved), "range_diff": text, "comment": body}


def regenerate(git, cfg, checkout, main, paths):
    """In a checkout mid-merge: take main's version of each path, then regenerate or rerun."""
    results, handoff = [], False
    for path in paths:
        text = git.show_file(main, path)
        target = os.path.join(checkout, path)
        if text is None:
            results.append({"path": path, "action": "main has no such file", "ok": False})
            handoff = True
            continue
        with open(target, "w", encoding="utf-8", errors="surrogateescape") as handle:
            handle.write(text)
        if matches_any(path, cfg["paths"]["snapshots"]):
            code, tail = linecheck.run_tests(cfg["policy"]["test_command"], checkout)
            ok = code == 0
            results.append({"path": path, "action": "took main's snapshot and reran the tests", "ok": ok,
                            "note": None if ok else "snapshot mismatch: hand off; snapshots are never "
                                                    "updated automatically", "output_tail": tail[-800:]})
            handoff = handoff or not ok
            continue
        command = cfg["policy"]["regenerate"].get(path.rsplit("/", 1)[-1]) or \
            cfg["policy"]["regenerate"].get(path)
        if not command:
            results.append({"path": path, "action": "took main's version; no regenerate command is configured",
                            "ok": False})
            handoff = True
            continue
        code, tail = linecheck.run_tests(command, checkout)
        item = {"path": path, "action": "took main's version and ran %r" % command, "ok": code == 0,
                "output_tail": tail[-800:]}
        if code == 0 and matches_any(path, cfg["paths"]["lockfiles"]):
            vuln = cfg["policy"].get("vulnerability_check") or ""
            if not vuln or vuln.startswith("REPLACE"):
                item.update(ok=False, note="vulnerability check (P3.5) is not configured; hand off")
            else:
                vcode, vtail = linecheck.run_tests(vuln, checkout, env={"CONFLICTS_MAIN": main})
                item.update(ok=vcode == 0, vulnerability_check=vuln, vulnerability_tail=vtail[-800:])
        results.append(item)
        handoff = handoff or not item["ok"]
    return {"results": results, "handoff": handoff}
