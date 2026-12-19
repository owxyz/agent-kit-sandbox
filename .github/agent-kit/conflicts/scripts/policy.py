"""P3.7 conflict resolution policy: decide, per conflicted file and in the policy's
order, what happens to a conflict between a PR branch and latest main.

Rules, first match wins (each file's trace lists every rule it was checked against):

  1 generated       lockfiles and generated code: take main's, regenerate. Snapshots: take main's,
                    rerun, hand off any mismatch
  2 human-only      recent human work on main, any human commit on the PR branch, high-risk,
                    code-owned or protected paths
  3 manifest        both sides add different packages: trivial. Same package changed on both: human
  4 binary          human. JSON and YAML fall through to the syntax-aware merge
  5 syntax-merge    mergiraf, when installed. Clean: take it, run full CI
  6 trivial         import-only or both-sides-add regions, unless order matters there
  7 structural      redo on latest main; human if main deleted or moved the code, the PR is too
                    big, or a redo already happened

Routes, from least to most human: regenerate, syntax-merged, trivial, redo, split-or-human, human.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile

import churn as churn_mod
import guardrails
import imports
from common import ToolError, diff_hunks, high_risk_match, is_agent_identity, matches_any, path_matches

ROUTE_ORDER = ["clean", "regenerate", "take-main-rerun", "syntax-merged", "trivial", "redo",
               "split-or-human", "human"]
RULES = ["generated", "human-only", "manifest", "binary", "syntax-merge", "trivial", "structural"]
CODEOWNERS_FILES = [".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"]


def _worst(routes):
    return max(routes, key=ROUTE_ORDER.index) if routes else "clean"


# Conflict regions -----------------------------------------------------------------

def _lines(text):
    if text is None:
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def conflict_regions(ours_text, base_text, theirs_text):
    """Run `git merge-file --diff3` on the three texts. Returns (merged_text, regions);
    each region has ours, base, theirs line lists and its 1-based line in the merged output."""
    work = tempfile.mkdtemp(prefix="conflict-regions-")
    try:
        names = []
        for name, text in (("ours", ours_text), ("base", base_text), ("theirs", theirs_text)):
            path = os.path.join(work, name)
            with open(path, "w", encoding="utf-8", errors="surrogateescape") as handle:
                handle.write(text or "")
            names.append(path)
        done = subprocess.run(["git", "merge-file", "-p", "--diff3", "-L", "ours", "-L", "base",
                               "-L", "theirs"] + names, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              errors="surrogateescape")
        if done.returncode < 0 or done.returncode > 127:
            raise ToolError("git merge-file failed: %s" % done.stderr.strip())
        merged = done.stdout
    finally:
        shutil.rmtree(work, ignore_errors=True)
    regions, state, current = [], None, None
    for number, line in enumerate(merged.split("\n"), 1):
        if line.startswith("<<<<<<< ours"):
            state, current = "ours", {"ours": [], "base": [], "theirs": [], "line": number}
        elif line.startswith("||||||| base") and state == "ours":
            state = "base"
        elif line.startswith("=======") and state in ("ours", "base"):
            state = "theirs"
        elif line.startswith(">>>>>>> theirs") and state == "theirs":
            regions.append(current)
            state, current = None, None
        elif state:
            current[state].append(line)
    return merged, regions


def _is_subsequence(small, big):
    it = iter(big)
    return all(any(x == y for y in it) for x in small)


def region_kind(path, region):
    lang = imports.language(path)
    body = [l for l in region["ours"] + region["base"] + region["theirs"] if l.strip()]
    if lang and body and all(imports.number_free_match(lang, l) for l in body):
        return "imports"
    if _is_subsequence(region["base"], region["ours"]) and _is_subsequence(region["base"], region["theirs"]):
        if len(region["ours"]) > len(region["base"]) and len(region["theirs"]) > len(region["base"]):
            return "both-add"
    return "other"


def resolve_trivial(region, kind):
    """The mechanical resolution of a trivial region: ours, then what theirs adds."""
    if kind == "imports":
        out = list(region["ours"])
        for line in region["theirs"]:
            if line not in out:
                out.append(line)
        return out
    out = list(region["ours"])
    for line in region["theirs"]:
        if line not in region["base"]:
            out.append(line)
    return out


def order_sensitive(cfg, path, region, context):
    if matches_any(path, cfg["paths"]["order_sensitive"]):
        return "path matches an order-sensitive pattern"
    text = region["ours"] + region["base"] + region["theirs"] + context
    for pattern in cfg["policy"]["order_sensitive_content"]:
        regex = re.compile(pattern)
        for line in text:
            if regex.search(line):
                return "order may matter here (%r matches %r)" % (pattern, line.strip()[:60])
    return None


# Manifests -------------------------------------------------------------------------

_REQ = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*(.*?)\s*(#.*)?$")


def _canon(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_manifest(path, text):
    """{package: spec} or None when the file cannot be read as a manifest."""
    if text is None:
        return {}
    base = path.rsplit("/", 1)[-1]
    if base == "package.json":
        try:
            data = json.loads(text)
        except ValueError:
            return None
        deps = {}
        for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            for name, spec in (data.get(section) or {}).items():
                deps["%s:%s" % (section, name)] = spec
        return deps
    if base.startswith("requirements") and base.endswith(".txt"):
        deps = {}
        for line in text.splitlines():
            if not line.strip() or line.strip().startswith(("#", "-")):
                continue
            match = _REQ.match(line)
            if not match:
                return None
            deps[_canon(match.group(1))] = (match.group(2) or "") + match.group(3)
        return deps
    if base == "pyproject.toml":
        deps = {}
        block = re.search(r"(?ms)^\s*dependencies\s*=\s*\[(.*?)\]", text)
        if block:
            for item in re.findall(r"""["']([^"']+)["']""", block.group(1)):
                match = _REQ.match(item)
                if match:
                    deps[_canon(match.group(1))] = (match.group(2) or "") + match.group(3)
        poetry = re.search(r"(?ms)^\[tool\.poetry\.dependencies\]\s*$(.*?)(^\[|\Z)", text)
        if poetry:
            for name, spec in re.findall(r"(?m)^\s*([A-Za-z0-9._-]+)\s*=\s*(.+?)\s*$", poetry.group(1)):
                deps["poetry:" + _canon(name)] = spec
        return deps
    return None


def _changes(base, side):
    out = {}
    for name in set(base) | set(side):
        if base.get(name) != side.get(name):
            out[name] = side.get(name)
    return out


def manifest_decision(path, base_text, ours_text, theirs_text):
    base, ours, theirs = (parse_manifest(path, t) for t in (base_text, ours_text, theirs_text))
    if base is None or ours is None or theirs is None:
        return {"route": None, "why": "could not parse as a manifest; falls through"}
    mine, other = _changes(base, ours), _changes(base, theirs)
    both = sorted(n for n in set(mine) & set(other) if mine[n] != other[n])
    if both:
        return {"route": "human", "why": "both sides changed the same package: %s" % ", ".join(both)}
    adds_only = all(n not in base for n in list(mine) + list(other))
    if not adds_only:
        return {"route": None, "why": "changes beyond adding packages; falls through"}
    if path.endswith("package.json"):
        rest = [json.loads(t or "{}") for t in (base_text, ours_text, theirs_text)]
        for doc in rest:
            for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                doc.pop(section, None)
        if rest[1] != rest[0] and rest[2] != rest[0] and rest[1] != rest[2]:
            return {"route": None, "why": "non-dependency fields changed on both sides; falls through"}
    return {"route": "trivial", "why": "both sides add different packages",
            "after": "regenerate the lockfile from the merged manifest, then run the vulnerability check (P3.5)",
            "added": {"ours": sorted(mine), "theirs": sorted(other)}}


def merge_manifest(path, base_text, ours_text, theirs_text):
    """Mechanical union for requirements*.txt and package.json; None for other manifests."""
    name = path.rsplit("/", 1)[-1]
    if name.startswith("requirements") and name.endswith(".txt"):
        out = _lines(ours_text)
        have = set(parse_manifest(path, ours_text))
        for line in _lines(theirs_text):
            match = _REQ.match(line) if line.strip() and not line.strip().startswith(("#", "-")) else None
            if match and _canon(match.group(1)) not in have:
                out.append(line)
        return "\n".join(out) + "\n"
    if name == "package.json":
        ours, theirs, base = (json.loads(t or "{}") for t in (ours_text, theirs_text, base_text))
        for key, value in theirs.items():
            if key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                section = ours.setdefault(key, {})
                for pkg, spec in value.items():
                    section.setdefault(pkg, spec)
            elif key not in ours or (ours.get(key) == base.get(key)):
                ours[key] = value
        return json.dumps(ours, indent=2) + "\n"
    return None


# Human-only --------------------------------------------------------------------------

def codeowned(git, rev, path):
    for name in CODEOWNERS_FILES:
        text = git.show_file(rev, name)
        if text is None:
            continue
        owned = False
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split()
            if path_matches(path, parts[0]):
                owned = len(parts) > 1  # last match wins; a pattern with no owners clears it
        return owned
    return False


def recent_human_lines(git, cfg, base, main, path, pr_hunks, now):
    """Main-side hunks near the PR's hunks, blamed to a human commit inside the window."""
    window = cfg["policy"]["recent_human_days"] * 86400
    found = []
    main_hunks = diff_hunks(git, base, main, [path]).get(path) or []
    for mh in main_hunks:
        m_lo, m_hi = mh["old_start"], mh["old_start"] + max(mh["old_lines"], 1)
        near = any(ph["old_start"] <= m_hi and m_lo <= ph["old_start"] + max(ph["old_lines"], 1)
                   for ph in pr_hunks)
        if not near:
            continue
        if mh["new_lines"] == 0:
            # Deleted lines can't be blamed in main; any human commit to the file in the window counts.
            rows = git.out("log", "--format=%H%x1f%an%x1f%ae%x1f%at", "%s..%s" % (base, main), "--", path)
            for row in rows.splitlines():
                sha, name, email, at = row.split("\x1f")
                if not is_agent_identity(cfg, email=email, name=name) and now.timestamp() - int(at) <= window:
                    found.append({"commit": sha, "author": email, "lines": "deleted near %d" % mh["old_start"]})
            continue
        porcelain = git.out("blame", "--porcelain", "-L", "%d,+%d" % (mh["new_start"], mh["new_lines"]),
                            main, "--", path)
        meta, current = {}, None
        for line in porcelain.splitlines():
            head = re.match(r"^([0-9a-f]{40}) \d+ (\d+)", line)
            if head:
                current = head.group(1)
                meta.setdefault(current, {"lines": []})["lines"].append(int(head.group(2)))
            elif current and line.startswith("author-mail "):
                meta[current]["email"] = line[len("author-mail "):].strip("<>")
            elif current and line.startswith("author-time "):
                meta[current]["time"] = int(line.split()[1])
            elif current and line.startswith("author "):
                meta[current]["name"] = line[len("author "):]
        for sha, info in meta.items():
            if "email" not in info:
                continue  # repeated commit: details came on its first line
            if is_agent_identity(cfg, email=info["email"], name=info.get("name")):
                continue
            if now.timestamp() - info["time"] <= window:
                found.append({"commit": sha, "author": info["email"], "lines": sorted(info["lines"])})
    return found


def human_commits_on_branch(git, cfg, base, head):
    return [{"commit": sha, "author": email, "subject": subject}
            for sha, name, email, _c, _t, subject in git.commits("%s..%s" % (base, head))
            if not is_agent_identity(cfg, email=email, name=name)]


# Syntax-aware merge -------------------------------------------------------------------

def mergiraf_available(cfg):
    return shutil.which(cfg["policy"].get("mergiraf") or "mergiraf")


def syntax_merge(cfg, path, base_text, ours_text, theirs_text):
    """Returns (status, merged_text). status: clean, conflicts, unavailable, unsupported, error."""
    binary = mergiraf_available(cfg)
    if not binary:
        return "unavailable", None
    work = tempfile.mkdtemp(prefix="mergiraf-")
    try:
        name = path.rsplit("/", 1)[-1]
        files = []
        for label, text in (("base", base_text), ("ours", ours_text), ("theirs", theirs_text)):
            target = os.path.join(work, label + "_" + name)
            with open(target, "w", encoding="utf-8", errors="surrogateescape") as handle:
                handle.write(text or "")
            files.append(target)
        out = os.path.join(work, "out_" + name)
        try:
            done = subprocess.run([binary, "merge", files[0], files[1], files[2], "-o", out, "-p", path],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as error:
            return "error: %s" % type(error).__name__, None
        merged = None
        if os.path.exists(out):
            with open(out, encoding="utf-8", errors="surrogateescape") as handle:
                merged = handle.read()
        if done.returncode == 0 and merged is not None and "<<<<<<<" not in merged:
            return "clean", merged
        if merged is not None and "<<<<<<<" in merged:
            return "conflicts", merged
        return ("unsupported" if "language" in (done.stderr or "").lower() else
                "error: exit %d" % done.returncode), merged
    finally:
        shutil.rmtree(work, ignore_errors=True)


# The classifier -------------------------------------------------------------------------

def _moved_on_main(git, base, main, path):
    for status, new, old in git.changed_files(base, main):
        if status == "R" and old == path:
            return new
    return None


def _code_moved_elsewhere(git, base, main, path, region):
    block = [l for l in region["base"] if l.strip()]
    if len(block) < 2:
        return None
    joined = "\n".join(l.strip() for l in block)
    for status, other, _old in git.changed_files(base, main):
        if other == path or status == "D":
            continue
        text = git.show_file(main, other)
        if text and joined in "\n".join(l.strip() for l in text.split("\n")):
            return other
    return None


def classify_file(git, cfg, ctx, path):
    base, main, head = ctx["base"], ctx["main"], ctx["head"]
    base_text, main_text, head_text = (git.show_file(r, path) for r in (base, main, head))
    trace = []

    def done(rule, route, why, **extra):
        trace.append({"rule": rule, "matched": True, "why": why})
        return dict({"path": path, "rule": rule, "route": route, "why": why, "trace": trace}, **extra)

    def skip(rule, why):
        trace.append({"rule": rule, "matched": False, "why": why})

    # 1 generated
    snap = matches_any(path, cfg["paths"]["snapshots"])
    if snap:
        return done("generated", "take-main-rerun", "snapshot: take main's version and rerun; "
                    "hand off any mismatch, snapshots are never updated automatically")
    if churn_mod.is_generated(git, cfg, path, main) or churn_mod.is_generated(git, cfg, path, head):
        command = cfg["policy"]["regenerate"].get(path.rsplit("/", 1)[-1])
        return done("generated", "regenerate", "generated file: take main's version and regenerate "
                    "from the merged sources; never merged by hand", command=command)
    skip("generated", "not a generated file or snapshot")

    # 2 human-only
    reasons = []
    if ctx["human_branch_commits"]:
        reasons.append("the PR branch has human commits: %s" % ", ".join(
            c["commit"][:10] for c in ctx["human_branch_commits"]))
    risky = high_risk_match(path, cfg["paths"]["high_risk"])
    if risky:
        reasons.append("high-risk path (P4.1 list, %s)" % risky)
    if codeowned(git, main, path):
        reasons.append("code-owned path")
    if matches_any(path, cfg["paths"]["protected"]):
        reasons.append("protected path (tests, fixtures, workflows, agent context; P2.1)")
    pr_hunks = diff_hunks(git, base, head, [path]).get(path) or []
    recent = recent_human_lines(git, cfg, base, main, path, pr_hunks, ctx["now"]) if base_text is not None else []
    if recent:
        reasons.append("conflicts with human changes on main in the last %d days" % cfg["policy"]["recent_human_days"])
    if reasons:
        return done("human-only", "human", "; ".join(reasons), recent_human=recent)
    skip("human-only", "no recent human work, human branch commits, or high-risk, code-owned or protected path")

    # 3 manifest
    if matches_any(path, cfg["paths"]["dependency_manifests"]):
        decision = manifest_decision(path, base_text, head_text, main_text)
        if decision["route"]:
            extra = {k: v for k, v in decision.items() if k not in ("route", "why")}
            merged = merge_manifest(path, base_text, head_text, main_text) if decision["route"] == "trivial" else None
            return done("manifest", decision["route"], decision["why"], proposed=merged, **extra)
        skip("manifest", decision["why"])
    else:
        skip("manifest", "not a dependency manifest")

    # 4 binary
    binary = any(r and git.is_binary(r, path) for r in (base, main, head)) or \
        git.attr("binary", path, rev=main) == "set"
    if binary:
        return done("binary", "human", "binary file: cannot be merged")
    skip("binary", "text file" + ("; JSON/YAML go to the syntax-aware merge"
                                  if matches_any(path, cfg["paths"]["structured_data"]) else ""))

    # 5 syntax-aware merge
    if base_text is not None and main_text is not None and head_text is not None:
        status, merged = syntax_merge(cfg, path, base_text, head_text, main_text)
        if status == "clean":
            # Beyond the policy text: a clean structural merge can still interleave entries where
            # order or numbering matters (mergiraf merged two enum members onto one code in testing),
            # so the trivial rule's order exception applies to its result too.
            git_merged, git_regions = conflict_regions(head_text, base_text, main_text)
            git_lines = git_merged.split("\n")
            for region in git_regions:
                sensitive = order_sensitive(cfg, path, region,
                                            git_lines[max(0, region["line"] - 6):region["line"] - 1])
                if sensitive:
                    return done("syntax-merge", "human", "mergiraf merged it, but order may matter in the "
                                "conflicting region: %s" % sensitive)
            return done("syntax-merge", "syntax-merged", "mergiraf merged it cleanly; full CI still runs, "
                        "since a clean result can be semantically wrong", proposed=merged)
        skip("syntax-merge", "mergiraf: %s" % status)
    else:
        skip("syntax-merge", "file deleted on one side")

    # 6 trivial
    if base_text is None or main_text is None or head_text is None:
        skip("trivial", "add/delete conflicts are never trivial")
        regions = []
    else:
        _merged, regions = conflict_regions(head_text, base_text, main_text)
        kinds, why_not = [], None
        merged_lines = _merged.split("\n")
        for region in regions:
            kind = region_kind(path, region)
            kinds.append(kind)
            if kind == "other":
                why_not = "a region changes more than imports or appended lines"
                break
            sensitive = order_sensitive(cfg, path, region, merged_lines[max(0, region["line"] - 6):region["line"] - 1])
            if sensitive:
                return done("trivial", "human", "both-add region where order matters: %s" % sensitive)
        if regions and why_not is None:
            resolution, resolved = _apply(_merged, regions, kinds)
            return done("trivial", "trivial", "every region is %s" % " / ".join(sorted(set(kinds))),
                        proposed=resolution, region_kinds=kinds, resolved_lines=resolved,
                        after="run full CI; a test must execute the resolved lines and notice a "
                              "one-token change there (verify-lines), and both sides' tests must pass")
        skip("trivial", why_not or "no conflict regions in text (whole-file conflict)")

    # 7 structural
    if main_text is None:
        return done("structural", "human", "main deleted this file; a redo could rebuild what main removed on purpose")
    if head_text is None:
        return done("structural", "human", "the PR deleted a file main changed")
    moved = _moved_on_main(git, base, main, path)
    if moved:
        return done("structural", "human", "main moved this file to %s" % moved)
    for region in regions:
        if region["base"] and not [l for l in region["theirs"] if l.strip()] and region["ours"]:
            return done("structural", "human", "main deleted code the PR changes")
        elsewhere = _code_moved_elsewhere(git, base, main, path, region)
        if elsewhere:
            return done("structural", "human", "main moved code the PR changes to %s" % elsewhere)
    if ctx["size"]["over"]:
        return done("structural", "split-or-human", "PR is over the soft size limit (%d lines); split it "
                    "into smaller tasks or hand it to a human" % ctx["size"]["changed_lines"])
    if ctx["redo_attempts"] >= cfg["policy"]["max_redo_attempts"]:
        return done("structural", "human", "already redone %d time(s); hand off rather than redo again"
                    % ctx["redo_attempts"])
    return done("structural", "redo", "re-implement on latest main from the task description and the PR's "
                "review threads; the redo must pass the original PR's new tests")


def _apply(merged, regions, kinds):
    """Replace each conflict block in merge-file's output with its trivial resolution."""
    out, it, lines, resolved = [], iter(zip(regions, kinds)), merged.split("\n"), []
    i = 0
    while i < len(lines):
        if lines[i].startswith("<<<<<<< ours"):
            region, kind = next(it)
            for line in resolve_trivial(region, kind):
                out.append(line)
                resolved.append(len(out))
            while not lines[i].startswith(">>>>>>> theirs"):
                i += 1
        else:
            out.append(lines[i])
        i += 1
    return "\n".join(out), resolved


def classify(git, cfg, main, head, now, redo_attempts=0):
    base = git.merge_base(main, head)
    conflicted = guardrails.conflicted_files(git, head, main)
    ctx = {"base": base, "main": git.rev(main), "head": git.rev(head), "now": now,
           "redo_attempts": redo_attempts, "size": churn_mod.pr_size(git, cfg, main, head),
           "human_branch_commits": human_commits_on_branch(git, cfg, base, head)}
    files = [classify_file(git, cfg, ctx, path) for path in conflicted]
    return {"base": base, "main": ctx["main"], "head": ctx["head"], "conflicted": conflicted,
            "files": files, "route": _worst([f["route"] for f in files]),
            "rules_in_order": RULES, "mergiraf": bool(mergiraf_available(cfg)),
            "human_branch_commits": ctx["human_branch_commits"], "size": {
                k: ctx["size"][k] for k in ("changed_lines", "soft_limit", "over")}}
