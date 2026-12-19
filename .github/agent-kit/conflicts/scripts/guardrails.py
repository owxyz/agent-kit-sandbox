"""P3.8 conflict guardrails. Mechanical, no model.

  conflicted_files   re-run a merge of a commit's parents to see which files conflicted
  survival           every hunk each side changed is in the result, unless declared dropped;
                     lines found in neither parent are flagged (an evil merge)
  both_sides_report  markdown showing the resolution against each side
  forcepush_lost     commits a push removes from a branch, and which of them a human added
"""
import re

from common import Git, ToolError, diff_hunks, is_agent_identity

MAX_REPORT_LINES = 400


def conflicted_files(git, ours, theirs):
    """Files a plain three-way merge of these commits leaves conflicted."""
    done = git.run("merge-tree", "--write-tree", "--name-only", "--no-messages", ours, theirs, ok=(0, 1))
    lines = [l for l in done.stdout.split("\n") if l.strip()]
    if done.returncode == 0:
        return []
    return sorted(set(lines[1:]))


def merge_parents(git, merge):
    parents = git.parents(merge)
    if len(parents) != 2:
        raise ToolError("%s is not a two-parent merge commit" % merge)
    bases = git.out("merge-base", "--all", parents[0], parents[1]).split()
    if len(bases) != 1:
        raise ToolError("%s has %d merge bases; the survival check needs exactly one" % (merge, len(bases)))
    return bases[0], parents[0], parents[1]


def _lines(text):
    if text is None:
        return None
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _count_block(haystack, block):
    if not block:
        return 0
    n, count = len(block), 0
    for i in range(len(haystack) - n + 1):
        if haystack[i:i + n] == block:
            count += 1
    return count


def hunk_key(side, path, hunk):
    return "%s:%s:@-%d,%d+%d,%d" % (side, path, hunk["old_start"], hunk["old_lines"],
                                    hunk["new_start"], hunk["new_lines"])


def survival(git, base, sides, result, allowed_drops=()):
    """sides: {"ours": rev, "theirs": rev}. Returns dict with dropped, declared_drops, evil, moved."""
    allowed = {d["key"]: d.get("reason", "") for d in allowed_drops}
    dropped, declared, checked = [], [], 0
    result_cache = {}

    def result_lines(path):
        if path not in result_cache:
            result_cache[path] = _lines(git.show_file(result, path))
        return result_cache[path]

    for side, rev in sides.items():
        for path, hunks in diff_hunks(git, base, rev).items():
            res = result_lines(path)
            base_lines = _lines(git.show_file(base, path)) or []
            side_has = git.show_file(rev, path) is not None
            if hunks is None:  # binary: the result must be byte-identical to this side or untouched
                if git.out("rev-parse", "%s:%s" % (rev, path)) != git.run(
                        "rev-parse", "%s:%s" % (result, path), ok=(0, 128)).stdout:
                    item = {"side": side, "path": path, "key": "%s:%s:binary" % (side, path),
                            "what": "binary change not in result"}
                    (declared if item["key"] in allowed else dropped).append(item)
                continue
            for hunk in hunks:
                checked += 1
                key = hunk_key(side, path, hunk)
                problem = None
                if not side_has:
                    if res is not None:
                        problem = "this side deleted the file; the result keeps it"
                elif res is None:
                    problem = "the result deletes a file this side changed"
                else:
                    added, removed = hunk["added"], hunk["removed"]
                    if added and _count_block(res, added) == 0:
                        missing = [l for l in added if l not in res]
                        problem = ("added lines missing: %r" % missing[:3]) if missing else \
                            "added lines are present but no longer together, in order"
                    elif removed and _count_block(res, removed) >= _count_block(base_lines, removed) \
                            and _count_block(base_lines, removed) > 0:
                        problem = "lines this side removed are back: %r" % removed[:3]
                if problem:
                    item = {"side": side, "path": path, "key": key, "what": problem,
                            "removed": hunk["removed"][:20], "added": hunk["added"][:20]}
                    if key in allowed:
                        item["reason"] = allowed[key]
                        declared.append(item)
                    else:
                        dropped.append(item)
    evil, moved = new_in_result(git, list(sides.values()), result)
    unknown = sorted(set(allowed) - {d["key"] for d in declared})
    return {"hunks_checked": checked, "dropped": dropped, "declared_drops": declared, "evil": evil,
            "moved": moved, "unused_drop_declarations": unknown,
            "ok": not dropped and not evil and not unknown}


def new_in_result(git, parents, result):
    """Lines of the result that neither parent has. `evil`: the text is in neither parent's
    version of the file. `moved`: the text exists in a parent but not at this place."""
    per_parent = []
    for parent in parents:
        per_parent.append(diff_hunks(git, parent, result))
    files = set()
    for hunks in per_parent:
        files.update(p for p, h in hunks.items() if h)
    evil, moved = [], []
    for path in sorted(files):
        new_sets = []
        for hunks in per_parent:
            numbers = set()
            for hunk in hunks.get(path) or []:
                numbers.update(range(hunk["new_start"], hunk["new_start"] + len(hunk["added"])))
            new_sets.append(numbers)
        if any(path not in hunks for hunks in per_parent):
            # Unchanged from some parent: every line exists there in place.
            continue
        both = set.intersection(*new_sets)
        if not both:
            continue
        res = _lines(git.show_file(result, path)) or []
        parent_text = set()
        for parent in parents:
            parent_text.update(l.strip() for l in (_lines(git.show_file(parent, path)) or []))
        for number in sorted(both):
            line = res[number - 1]
            if not line.strip():
                continue
            item = {"path": path, "line": number, "text": line}
            (moved if line.strip() in parent_text else evil).append(item)
    return evil, moved


def merge_commits(git, rev_range):
    raw = git.out("rev-list", "--merges", "--reverse", rev_range)
    return [l for l in raw.split() if l]


def scan_merges(git, cfg, rev_range):
    """Every merge in the range: was it a conflict resolution, by an agent, and did both sides survive."""
    out = []
    for merge in merge_commits(git, rev_range):
        base, ours, theirs = merge_parents(git, merge)
        files = conflicted_files(git, ours, theirs)
        author = git.out("log", "-1", "--format=%an%x1f%ae", merge).strip().split("\x1f")
        agent = is_agent_identity(cfg, email=author[1], name=author[0])
        item = {"merge": merge, "conflicted_files": files, "agent_authored": agent,
                "author_email": author[1]}
        if files:
            item["survival"] = survival(git, base, {"ours": ours, "theirs": theirs}, merge)
        out.append(item)
    return out


def label_decision(cfg, scans, declared_by_agent=False):
    labels = cfg.get("labels", {})
    resolved = any(s["conflicted_files"] and s["agent_authored"] for s in scans) or declared_by_agent
    bad = any(s.get("survival") and not s["survival"]["ok"] for s in scans)
    add = []
    if resolved:
        add.append(labels.get("agent_resolved", "agent-resolved-conflict"))
    if resolved and bad:
        add.append(labels.get("needs_human", "conflict:needs-human"))
    return add


def _diff(git, a, b, path):
    text = git.out("diff", "--no-color", "-U3", a, b, "--", path)
    lines = text.split("\n")
    if len(lines) > MAX_REPORT_LINES:
        lines = lines[:MAX_REPORT_LINES] + ["... (%d more lines)" % (len(lines) - MAX_REPORT_LINES)]
    return "\n".join(lines).strip() or "(identical)"


def both_sides_report(git, base, ours, theirs, result, files, survival_result=None,
                      ours_name="PR branch", theirs_name="main"):
    out = ["## Agent-resolved conflict", "",
           "Resolution `%s`, merging %s `%s` and %s `%s` (base `%s`)." % (
               result[:12], ours_name, ours[:12], theirs_name, theirs[:12], base[:12]), ""]
    if survival_result is not None:
        s = survival_result
        out += ["**Survival check:** %d hunks checked, %d dropped, %d declared drops, %d lines in neither "
                "parent, %d moved lines." % (s["hunks_checked"], len(s["dropped"]), len(s["declared_drops"]),
                                             len(s["evil"]), len(s["moved"])), ""]
        for item in s["dropped"]:
            out.append("- Dropped from %s in `%s`: %s" % (item["side"], item["path"], item["what"]))
        for item in s["declared_drops"]:
            out.append("- Declared drop from %s in `%s`: %s" % (item["side"], item["path"], item.get("reason")))
        for item in s["evil"]:
            out.append("- In neither parent: `%s:%d` `%s`" % (item["path"], item["line"], item["text"].strip()))
        out.append("")
    for path in files:
        out += ["### `%s`" % path, "",
                "<details><summary>Resolution against %s</summary>" % ours_name, "", "```diff",
                _diff(git, ours, result, path), "```", "</details>", "",
                "<details><summary>Resolution against %s</summary>" % theirs_name, "", "```diff",
                _diff(git, theirs, result, path), "```", "</details>", ""]
    return "\n".join(out)


# Force pushes -------------------------------------------------------------------

def forcepush_lost(git, cfg, before, after):
    """Commits reachable from `before` but not `after`. A human-added one blocks the push."""
    if re.fullmatch(r"0{40}", before or ""):
        return {"forced": False, "lost": [], "human_lost": []}
    if git.run("cat-file", "-e", before + "^{commit}", ok=(0, 1, 128)).returncode != 0:
        raise ToolError("old tip %s is not available; fetch it before judging the push" % before)
    is_ancestor = git.run("merge-base", "--is-ancestor", before, after, ok=(0, 1)).returncode == 0
    if is_ancestor:
        return {"forced": False, "lost": [], "human_lost": []}
    lost, human = [], []
    kept_patches = _patch_ids(git, "%s..%s" % (git.merge_base(before, after), after))
    for sha, name, email, committer, when, subject in git.commits("%s..%s" % (after, before)):
        item = {"sha": sha, "author": name, "email": email, "subject": subject}
        patch = _patch_ids(git, "%s^!" % sha) if len(git.parents(sha)) == 1 else set()
        item["content_still_present"] = bool(patch) and patch <= kept_patches
        lost.append(item)
        if not is_agent_identity(cfg, email=email, name=name):
            human.append(item)
    return {"forced": True, "lost": lost, "human_lost": human}


def _patch_ids(git, rev_range):
    log = git.out("log", "-p", "--no-merges", rev_range)
    if not log.strip():
        return set()
    done = git.run("patch-id", "--stable", input_text=log)
    return {line.split()[0] for line in done.stdout.splitlines() if line.strip()}
