"""P3.6 PR-shape checks: the soft size limit, the churn diff check, and the
format-once record in .git-blame-ignore-revs.

All three compare base...head (the PR's own changes since the merge base).
"""
import re

import imports
from common import Git, ToolError, covered_by, diff_hunks, matches_any

# Flags the churn check blocks on by default. An import-only hunk that adds a new
# import is usually needed by the change, so it is shown to the reviewer, not blocked.
DEFAULT_BLOCKING = ("unclaimed-file", "whitespace-only", "import-reorder", "rename")


def is_generated(git, cfg, path, rev):
    if matches_any(path, cfg["paths"]["generated"]) or matches_any(path, cfg["paths"]["lockfiles"]):
        return True
    value = git.attr("linguist-generated", path, rev=rev)
    return value in ("set", "true")


# Size -----------------------------------------------------------------------

def pr_size(git, cfg, base, head):
    merge_base = git.merge_base(base, head)
    raw = git.out("diff", "--numstat", "-z", "--no-renames", merge_base, head)
    counted, excluded, binary, total = [], [], [], 0
    for entry in raw.split("\0"):
        if not entry:
            continue
        added, removed, path = entry.split("\t", 2)
        if added == "-":
            binary.append(path)
            continue
        lines = int(added) + int(removed)
        if is_generated(git, cfg, path, head):
            excluded.append({"path": path, "lines": lines})
        else:
            counted.append({"path": path, "lines": lines})
            total += lines
    limit = cfg["size"]["soft_limit_lines"]
    return {"changed_lines": total, "soft_limit": limit, "over": total > limit,
            "counted": counted, "excluded_generated": excluded, "binary": binary,
            "advice": "split into smaller PRs before review" if total > limit else None}


# Churn ----------------------------------------------------------------------

def _squash(lines):
    return re.sub(r"\s+", "", "\n".join(lines))


def churn(git, cfg, base, head, claimed, refactor_only=False):
    merge_base = git.merge_base(base, head)
    flags = []
    for status, path, old in git.changed_files(merge_base, head):
        if status == "R" and not refactor_only:
            flags.append({"kind": "rename", "path": path, "from": old,
                          "why": "renames go in their own refactor-only PR, merged first"})
        for checked in ([path, old] if old else [path]):
            if claimed is not None and not covered_by(checked, claimed):
                flags.append({"kind": "unclaimed-file", "path": checked,
                              "why": "file is outside the claim; extend the claim or drop the change"})
    hunks_by_file = diff_hunks(git, merge_base, head)
    for path, hunks in sorted(hunks_by_file.items()):
        if not hunks:
            continue
        old_imports = imports.import_lines(path, git.show_file(merge_base, path))
        new_imports = imports.import_lines(path, git.show_file(head, path))
        import_only = []
        for hunk in hunks:
            where = {"path": path, "old_start": hunk["old_start"], "new_start": hunk["new_start"]}
            removed, added = hunk["removed"], hunk["added"]
            if _squash(removed) == _squash(added):
                flags.append(dict(where, kind="whitespace-only",
                                  why="formatting outside the task; formatters run only on changed lines"))
                continue
            old_range = range(hunk["old_start"], hunk["old_start"] + hunk["old_lines"])
            new_range = range(hunk["new_start"], hunk["new_start"] + hunk["new_lines"])
            old_ok = all(n in old_imports or not removed[i].strip() for i, n in enumerate(old_range))
            new_ok = all(n in new_imports or not added[i].strip() for i, n in enumerate(new_range))
            if old_ok and new_ok and (removed or added):
                import_only.append((hunk, where))
        if import_only:
            gone = sorted(l.strip() for h, _ in import_only for l in h["removed"] if l.strip())
            came = sorted(l.strip() for h, _ in import_only for l in h["added"] if l.strip())
            kind = "import-reorder" if gone == came else "import-only"
            for hunk, where in import_only:
                flags.append(dict(where, kind=kind, why=(
                    "import reordering outside the task" if kind == "import-reorder"
                    else "hunk changes only imports; check the change needs it")))
    blocking = set(cfg.get("churn", {}).get("blocking", DEFAULT_BLOCKING))
    for flag in flags:
        flag["blocks"] = flag["kind"] in blocking
    return flags


# Format once ------------------------------------------------------------------

def check_blame_ignore(git, cfg, rev="HEAD"):
    """The repo was formatted once, in commits listed in .git-blame-ignore-revs that
    change formatting only. Returns problems; an empty list passes."""
    text = git.show_file(rev, ".git-blame-ignore-revs")
    if text is None:
        return ["no .git-blame-ignore-revs at %s: format the repo once and list that commit" % rev]
    shas = [l.split("#", 1)[0].strip() for l in text.splitlines()]
    shas = [s for s in shas if s]
    if not shas:
        return [".git-blame-ignore-revs lists no commits"]
    problems = []
    for sha in shas:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            problems.append("%s is not a full commit SHA" % sha)
            continue
        if git.run("cat-file", "-e", sha + "^{commit}", ok=(0, 1, 128)).returncode != 0:
            problems.append("%s is not in this repo" % sha)
            continue
        parents = git.parents(sha)
        if len(parents) != 1:
            problems.append("%s is not a single-parent commit" % sha)
            continue
        for path, hunks in diff_hunks(git, parents[0], sha).items():
            if hunks is None:
                problems.append("%s changes binary file %s" % (sha, path))
                continue
            for hunk in hunks:
                if _squash(hunk["removed"]) != _squash(hunk["added"]):
                    gone = sorted(l.strip() for l in hunk["removed"] if l.strip())
                    came = sorted(l.strip() for l in hunk["added"] if l.strip())
                    if gone != came:
                        problems.append("%s changes more than formatting in %s" % (sha, path))
                        break
    return problems


