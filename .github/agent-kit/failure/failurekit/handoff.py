"""P3.3 handoff comment.

One PR comment per handed-off failure, with the failure class, a redacted log
excerpt, whether main also fails, every attempt and a best-guess cause. For a
failure outside the allowlist it may add a suggested patch, rendered as a
```diff block to review and apply by hand. It is never a ```suggestion block,
which GitHub turns into a one-click commit, and never touches protected paths.
"""
from __future__ import annotations

import os
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import classifier, paths
from . import config as config_mod

MARKER = "<!-- failure-handoff:{run_id}:{job} -->"
MARKER_RE = re.compile(r"<!-- failure-handoff:(\d+):([^>\s]{1,200}) -->")

# Types outside the allowlist for which no code patch is the right answer.
NO_PATCH = {
    "gate-violation": "a gate violation goes to a code owner with no agent change",
    "stale-base": "the fix is updating the branch, not a code change",
    "broken-main": "main itself is failing; its owner fixes it there",
    "misconfigured-secret": "agents never touch secrets or credentials",
    "known-flaky-test": "flaky tests are never edited by an agent",
    "infrastructure": "infrastructure failures are retried, not patched",
}


def _redactor():
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    advisory = os.path.join(root, "advisory")
    if advisory not in sys.path:
        sys.path.insert(0, advisory)
    try:
        from advisory_service.redact import redact  # type: ignore
    except Exception:  # noqa: BLE001 - any import failure means no redactor
        return None
    return redact


def fence(text: str, lang: str = "") -> str:
    """A fence longer than any backtick run inside, so the text cannot close it."""
    longest = max([len(m) for m in re.findall(r"`+", text)] + [2])
    ticks = "`" * (longest + 1)
    return "{}{}\n{}\n{}".format(ticks, lang, text.rstrip("\n"), ticks)


def neutralize(text: str) -> str:
    """Stop untrusted text from pinging people, closing issues or opening fences."""
    zw = "\u200b"
    text = text.replace("@", "@" + zw)
    # A line opening a fence could start a ```suggestion block outside ours.
    text = re.sub(r"(?m)^(\s*)`", lambda m: m.group(1) + zw + "`", text)
    return re.sub(r"(?i)\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)(\s+#\d)", lambda m: m.group(1) + zw + m.group(2), text)


def excerpt(log_text: Optional[str], max_lines: int, max_chars: int) -> Tuple[Optional[str], str]:
    """Redacted tail of the log. Returns (text, note)."""
    if not log_text:
        return None, "No log excerpt was available."
    redact = _redactor()
    if redact is None:
        return None, "Log excerpt withheld: the redactor (advisory/) is not installed."
    cleaned = redact(log_text).text
    lines = cleaned.splitlines()[-max_lines:]
    text = "\n".join(lines)[-max_chars:]
    return neutralize(text), "Last {} lines, redacted. This is untrusted text from the job log.".format(len(lines))


def best_guess(record: Dict[str, Any], job: Dict[str, Any]) -> List[str]:
    out = []
    diags = classifier.diagnostics(job)
    tests = classifier.failed_tests(job)
    mods = classifier.missing_modules(job)
    if diags:
        first = diags[:3]
        out.append("From the tool report: " + "; ".join(
            "`{}` at `{}`{}".format(_code(d.get("rule") or d.get("code")), _code(d.get("file")),
                                    ":{}".format(d["line"]) if isinstance(d.get("line"), int) else "")
            for d in first) + (" and {} more".format(len(diags) - 3) if len(diags) > 3 else ""))
    if tests:
        out.append("Failing tests: " + ", ".join("`{}`".format(_code(t.get("id"))) for t in tests[:5]))
    if mods:
        out.append("Unresolved modules: " + ", ".join("`{}`".format(_code(m.get("name"))) for m in mods[:5]))
    codes = sorted(set(classifier._codes(job, "infra") + classifier._codes(job, "env") + classifier._codes(job, "error_codes")))
    if codes:
        out.append("Error codes: " + ", ".join("`{}`".format(_code(c)) for c in codes))
    if not out:
        out.append("The structured signals name no file or test: failing step `{}`, tool `{}`, exit code `{}`.".format(
            _code(record["signals"].get("failing_step")), _code(record["signals"].get("tool")),
            _code(record["signals"].get("exit_code"))))
    hint = record.get("diagnosis_hint")
    if hint and hint.get("root_cause"):
        out.append("Diagnosis agent (P1.7, model-written, may be wrong): " + neutralize(
            " ".join(str(hint["root_cause"]).split())[:600]))
    return out


def _code(value: Any) -> str:
    return neutralize(str(value)).replace("`", "'").replace("\n", " ")[:200]


DIFF_FILE = re.compile(r"^(?:--- a/|\+\+\+ b/|rename from |rename to |copy from |copy to )(.+?)\s*$")
GIT_HEADER = re.compile(r"^diff --git a/(\S+) b/(\S+)")


def patch_files(diff: str) -> Tuple[List[str], int, bool]:
    """Files a unified diff touches, its changed-line count, and whether it is binary."""
    files = set()
    changed = 0
    binary = False
    for line in diff.splitlines():
        m = GIT_HEADER.match(line)
        if m:
            files.update(m.groups())
            continue
        m = DIFF_FILE.match(line)
        if m:
            if m.group(1) != "/dev/null":
                files.add(m.group(1))
            continue
        if line.startswith("GIT binary patch") or line.startswith("Binary files "):
            binary = True
        elif line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            changed += 1
    return sorted(files), changed, binary


def outside_allowlist(record: Dict[str, Any], cfg: Dict[str, Any], rules_yml_text: Optional[str] = None) -> bool:
    ftype = record["failure_type"]
    allow = set(cfg["fix_loop"].get("allowlist", [])) & classifier.FIX_LOOP_TYPES
    if ftype == "unit-test-changed-code" and not config_mod.unit_tests_fixable(cfg, rules_yml_text):
        allow.discard(ftype)
    return ftype not in allow


def patch_decision(record: Dict[str, Any], job: Dict[str, Any], diff: Optional[str], cfg: Dict[str, Any],
                   rules_yml_text: Optional[str] = None) -> Tuple[Optional[str], str]:
    """Returns (diff to show or None, reason)."""
    ftype = record["failure_type"]
    if not outside_allowlist(record, cfg, rules_yml_text):
        return None, "This type is on the fix-loop allowlist, so no suggested patch is added."
    if ftype in NO_PATCH:
        return None, "No suggested patch: " + NO_PATCH[ftype] + "."
    if ftype == "dependency-resolution" and record["route"] != "handoff-with-patch":
        return None, "No suggested patch yet: dependency resolution is rerun once first."
    if not diff:
        return None, "No suggested patch was produced."
    if has_one_click_suggestion(diff):
        return None, "Suggested patch withheld: it contains a suggestion block."
    try:
        files, changed, binary = patch_files(diff)
        files = [paths.normalize(f) for f in files]
    except paths.PathError as exc:
        return None, "Suggested patch withheld: {}.".format(exc)
    if not files:
        return None, "Suggested patch withheld: it names no files."
    if binary:
        return None, "Suggested patch withheld: it contains a binary change."
    protected = paths.matching(files, cfg["protected_paths"])
    if protected:
        return None, "Suggested patch withheld: it touches protected paths ({}), which need their owner.".format(
            ", ".join("`{}`".format(_code(p)) for p in protected))
    if ftype == "security-scan":
        located = {paths.normalize(d["file"]) for d in classifier.diagnostics(job) if d.get("file")}
        if changed > int(cfg.get("security_patch_max_lines", 20)) or not located or not set(files) <= located:
            return None, "No suggested patch: security patches are offered only for small alerts located in the patched files."
    return diff, "Suggested patch for review. Apply it yourself with `git apply` if it is right; it is not a commit."


def render(record: Dict[str, Any], job: Dict[str, Any], attempts: Sequence[Dict[str, Any]],
           cfg: Dict[str, Any], stopped: Optional[Dict[str, Any]] = None, suggested_diff: Optional[str] = None,
           main_run_id: Optional[int] = None, rules_yml_text: Optional[str] = None) -> str:
    h = cfg.get("handoff", {})
    sig = record["signals"]
    lines = [MARKER.format(run_id=int(record["run_id"] or 0), job=re.sub(r"[^\w.-]", "_", str(record["job"]))[:200])]
    lines.append("### CI failure handed off: `{}`".format(_code(record["job"])))
    lines.append("")
    lines.append("| | |")
    lines.append("| --- | --- |")
    lines.append("| Failure class | `{}` (routing table row {}) |".format(record["failure_type"], sig.get("row")))
    lines.append("| Route | `{}`, goes to `{}` |".format(record["route"], record["goes_to"]))
    main = {True: "Yes, the same job fails on main", False: "No, it passes on main", None: "Unknown"}[sig.get("main_fails")]
    if main_run_id and sig.get("main_fails") is not None:
        main += " (run {})".format(int(main_run_id))
    lines.append("| Main also fails | {} |".format(main))
    lines.append("| Failing step | `{}`, tool `{}`, exit code `{}` |".format(
        _code(sig.get("failing_step")), _code(sig.get("tool")), _code(sig.get("exit_code"))))
    if stopped:
        lines.append("| Fix loop stopped | `{}` |".format(_code(stopped.get("reason"))))
    lines.append("")

    lines.append("#### Best-guess cause")
    lines.extend("- " + g for g in best_guess(record, job))
    lines.append("")

    lines.append("#### Attempts")
    if attempts:
        lines.append("| # | Kind | Failure | Files | Outcome |")
        lines.append("| --- | --- | --- | --- | --- |")
        for a in attempts:
            lines.append("| {} | {} | {} | {} | {} |".format(
                a.get("n"), _code(a.get("kind")), _code(a.get("failure_type") or a.get("failure_key")),
                ", ".join("`{}`".format(_code(f)) for f in (a.get("files") or [])[:6]) or "-", _code(a.get("outcome"))))
    else:
        lines.append("No fix attempts were made.")
    lines.append("")

    text, note = excerpt(job.get("log_excerpt"), int(h.get("excerpt_max_lines", 40)), int(h.get("excerpt_max_chars", 4000)))
    lines.append("#### Log excerpt")
    lines.append(note)
    if text:
        lines.append(fence(text, "text"))
    lines.append("")

    diff, reason = patch_decision(record, job, suggested_diff, cfg, rules_yml_text)
    lines.append("#### Suggested patch")
    lines.append(reason)
    if diff:
        lines.append(fence(diff, "diff"))
    lines.append("")
    lines.append("Resolve this by hand where you can. Re-asking the agent is recorded in the handoff-quality metric.")
    return "\n".join(lines)


def has_one_click_suggestion(body: str) -> bool:
    """True if any fence opens a GitHub suggestion block."""
    return bool(re.search(r"(?m)^`{3,}\s*suggestion\b", body))
