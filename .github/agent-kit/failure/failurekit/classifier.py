"""P3.1 failure classifier: the plan's failure routing table, top to bottom.

Every decision here reads structured evidence only: job and step names from
main's workflow, the tool, the exit code, Jobs API facts, machine-readable tool
reports, the PR's file list and main's latest run. Two inputs are carried but
never read by any rule:

- `log_excerpt` on a job: raw log text, which PR code can write into.
- `diagnosis_hint` on the run: the P1.7 model's guess. It is copied to each
  record for the handoff, and nothing else.

See failure/CONTRACT.md for the input and output schemas.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import config as config_mod
from . import paths

SCHEMA_VERSION = 1

# Routing table rows, in table order. The order is the algorithm.
ROWS: Tuple[str, ...] = (
    "gate-violation",
    "stale-base",
    "broken-main",
    "misconfigured-secret",
    "known-flaky-test",
    "infrastructure",
    "lint-format",
    "static-analysis",
    "missing-dependency-declaration",
    "type-compile",
    "unit-test-changed-code",
    "test-quality-gate",
    "test-outside-diff",
    "integration-e2e-snapshot",
    "dependency-resolution",
    "environment-config",
    "security-scan",
    "unclassified",
)
FAILURE_TYPES = frozenset(ROWS)
# Rows whose "Goes to" column is the fix loop.
FIX_LOOP_TYPES = frozenset({"lint-format", "static-analysis", "type-compile", "unit-test-changed-code", "test-quality-gate"})

ROUTES = frozenset({
    "human-only", "rebase-rerun", "ask-author-update", "report-stop", "handoff", "rerun-once",
    "retry-backoff", "fix-loop", "suggested-patch", "investigate-then-handoff", "handoff-with-patch",
})
GOES_TO = frozenset({
    "code-owner", "agent", "main-owner", "platform-team", "flake-tracker", "fix-loop", "gate-owner",
    "pr-author", "code-owner-or-pr-author", "security-owner",
})

INFRA_CODES = frozenset({
    "runner-lost", "runner-wait-timeout", "oom-kill", "job-timeout", "network-error",
    "image-pull-error", "rate-limit", "git-transient",
})
MISCONFIG_CODES = frozenset({
    "missing-env-var", "invalid-env-var", "missing-secret", "invalid-secret",
    "registry-auth-failed", "cloud-auth-failed",
})
ENV_CODES = frozenset({"missing-tool", "tool-version", "workflow-syntax", "ci-config-error"})
DEP_RESOLUTION_CODES = frozenset({"ERESOLVE", "ResolutionImpossible", "dependency-resolution"})
KNOWN_CODES = INFRA_CODES | MISCONFIG_CODES | ENV_CODES | DEP_RESOLUTION_CODES
FAILED = frozenset({"failure", "timed_out"})
TRUSTED_REPORTS = "trusted-harness"
# Rows whose fix-loop decision rests on a report rather than on the job alone.
REPORT_BASED_FIX_ROWS = frozenset({"lint-format", "static-analysis", "type-compile", "unit-test-changed-code"})
TEST_KINDS = frozenset({"unit-test", "integration-test", "e2e-test"})
HINT_KEYS = ("failure_type", "root_cause", "confidence", "next_step", "source", "use")


class EvidenceError(ValueError):
    pass


# --------------------------------------------------------------------------
# Evidence helpers


def _list(value: Any, name: str) -> List[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise EvidenceError("{} must be a list".format(name))
    return value


def _codes(job: Dict[str, Any], key: str) -> List[str]:
    return [c for c in _list(job.get(key), key) if isinstance(c, str)]


def failed_tests(job: Dict[str, Any]) -> List[Dict[str, Any]]:
    report = job.get("report") or {}
    return [t for t in _list(report.get("tests"), "report.tests") if t.get("outcome") in ("failed", "error")]


def diagnostics(job: Dict[str, Any]) -> List[Dict[str, Any]]:
    report = job.get("report") or {}
    return [d for d in _list(report.get("diagnostics"), "report.diagnostics") if isinstance(d, dict)]


def missing_modules(job: Dict[str, Any]) -> List[Dict[str, Any]]:
    report = job.get("report") or {}
    return [m for m in _list(report.get("missing_modules"), "report.missing_modules") if isinstance(m, dict)]


def signature(job: Optional[Dict[str, Any]]) -> Optional[str]:
    """A stable id for "the same error": what failed and where, not line numbers.

    Line numbers move when a fix edits the file above the error, so they are
    left out; file, rule and test identity are kept.
    """
    if not job:
        return None
    parts = {
        "tool": job.get("tool"),
        "exit_code": job.get("exit_code"),
        "diagnostics": sorted({(str(d.get("file")), str(d.get("rule") or d.get("code"))) for d in diagnostics(job)}),
        "tests": sorted({str(t.get("id")) for t in failed_tests(job)}),
        "modules": sorted({str(m.get("name")) for m in missing_modules(job)}),
        "codes": sorted(set(_codes(job, "infra") + _codes(job, "env") + _codes(job, "error_codes"))),
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


def locations(job: Dict[str, Any]) -> List[str]:
    """Files the failure points at, for the "moved to unrelated code" stop rule."""
    out = set()
    for d in diagnostics(job):
        if d.get("file"):
            out.add(paths.normalize(d["file"]))
    for t in failed_tests(job):
        if t.get("file"):
            out.add(paths.normalize(t["file"]))
        for f in t.get("code_under_test") or []:
            out.add(paths.normalize(f))
    for m in missing_modules(job):
        if m.get("file"):
            out.add(paths.normalize(m["file"]))
    return sorted(out)


class Context:
    """Run-level facts shared by every job's classification."""

    def __init__(self, run: Dict[str, Any], cfg: Dict[str, Any], rules_yml_text: Optional[str] = None):
        self.run = run
        self.cfg = cfg
        self.changed = {paths.normalize(p) for p in _list(run.get("changed_files"), "changed_files")}
        self.added_lines = {
            paths.normalize(f): set(int(n) for n in lines)
            for f, lines in (run.get("added_lines") or {}).items()
        }
        main = run.get("main_latest") or {}
        self.main_jobs = main.get("jobs") if isinstance(main.get("jobs"), dict) else None
        self.unit_tests_fixable = config_mod.unit_tests_fixable(cfg, rules_yml_text)
        self.workflow_changed = bool(paths.matching(self.changed, cfg.get("workflow_paths", [])))
        self.toolchain_changed = bool(paths.matching(self.changed, cfg.get("toolchain_paths", [])))

    def in_diff(self, path: Optional[str]) -> bool:
        return bool(path) and paths.normalize(path) in self.changed

    def main_job(self, name: str) -> Optional[Dict[str, Any]]:
        if self.main_jobs is None:
            return None
        return self.main_jobs.get(name)

    def main_fails(self, name: str) -> Optional[bool]:
        """True, False, or None when main's latest run is unknown or lacks the job."""
        job = self.main_job(name)
        if not job or job.get("conclusion") not in ("success", "failure", "timed_out"):
            return None
        return job["conclusion"] in FAILED


def _budget(kind: str, max_: Optional[int], used: int = 0, counts: bool = False, shared: bool = False) -> Dict[str, Any]:
    return {"kind": kind, "max": max_, "used": used, "counts_toward_pr_cap": counts, "shared_pr_cap": shared}


def _decision(route: str, budget: Dict[str, Any], goes_to: str, **signals: Any) -> Dict[str, Any]:
    return {"route": route, "retry_budget": budget, "goes_to": goes_to, "row_signals": signals}


# --------------------------------------------------------------------------
# Rows. Each returns a decision or None. They read only structured fields.

Row = Callable[[Dict[str, Any], str, Context], Optional[Dict[str, Any]]]


def _gate(job, kind, ctx):
    if kind == "gate" or job.get("job") in ctx.cfg.get("gate_checks", []):
        fired = [r for r in _list((job.get("gate") or {}).get("rules_fired"), "gate.rules_fired") if isinstance(r, str)]
        return _decision("human-only", _budget("none", 0), "code-owner", gate_check=job.get("job"), rules_fired=fired)
    return None


def _stale(job, kind, ctx):
    run = ctx.run
    if run.get("branch_behind_main") is not True:
        return None
    used = int(run.get("rebases_done") or 0)
    agent_only = run.get("actor_kind") == "agent" and not run.get("pr_has_human_commits") and not run.get("pr_approved")
    if not agent_only:
        # A rebase would force-push over a person's work, or dismiss an approval.
        return _decision("ask-author-update", _budget("rebase", 1, used), "pr-author", agent_may_rebase=False)
    if used >= 1:
        return _decision("handoff", _budget("rebase", 1, used), "pr-author", agent_may_rebase=True, rebase_budget_spent=True)
    return _decision("rebase-rerun", _budget("rebase", 1, used), "agent", agent_may_rebase=True)


def _broken_main(job, kind, ctx):
    main = ctx.main_job(job.get("job"))
    if ctx.main_fails(job.get("job")) and signature(main) == signature(job):
        return _decision("report-stop", _budget("none", 0), "main-owner", main_run_id=(ctx.run.get("main_latest") or {}).get("run_id"))
    return None


def _misconfig(job, kind, ctx):
    hit = sorted(set(_codes(job, "env")) & MISCONFIG_CODES)
    if hit:
        return _decision("handoff", _budget("none", 0), "platform-team", codes=hit, agent_may_touch_secrets=False)
    return None


def _flaky(job, kind, ctx):
    tests = failed_tests(job)
    quarantined = bool(tests) and all(t.get("quarantined") is True for t in tests)
    rerun = job.get("rerun") or {}
    passed_on_rerun = rerun.get("passed") is True
    if not (quarantined or passed_on_rerun):
        return None
    used = int(job.get("reruns_done") or 0)
    covers_diff = any(
        ctx.in_diff(t.get("file")) or any(ctx.in_diff(f) for f in t.get("code_under_test") or []) for t in tests
    )
    flag = (not quarantined) and covers_diff
    route = "rerun-once" if used < 1 else "handoff"
    return _decision(route, _budget("rerun", 1, used), "flake-tracker", quarantined=quarantined,
                     passed_on_rerun=passed_on_rerun, flag_reviewer=flag, never_edit_test=True)


def _infra(job, kind, ctx):
    codes = set(_codes(job, "infra")) & INFRA_CODES
    if job.get("exit_code") == 137:
        codes.add("oom-kill")
    if job.get("conclusion") == "timed_out":
        codes.add("job-timeout")
    if not codes:
        return None
    used = int(job.get("infra_retries_done") or 0)
    slow = codes & {"oom-kill", "job-timeout"}
    if slow and used >= 1 and ctx.main_fails(job.get("job")) is False:
        # Repeats on the PR while main passes: the PR itself may be slow or hanging.
        return _decision("handoff", _budget("retry", 2, used), "pr-author", codes=sorted(codes), repeats_while_main_passes=True)
    route = "retry-backoff" if used < 2 else "handoff"
    return _decision(route, _budget("retry", 2, used), "platform-team", codes=sorted(codes), persists=used >= 2)


def _shared_cap(ctx, max_=None):
    cap = ctx.cfg["fix_loop"]["per_failure_attempt_cap"] if max_ is None else max_
    return _budget("fix-attempts", cap, counts=True, shared=True)


def _all_in_diff(ctx, items):
    return bool(items) and all(ctx.in_diff(i.get("file")) for i in items)


def _lint(job, kind, ctx):
    if kind not in ("lint", "format"):
        return None
    diags = [d for d in diagnostics(job) if d.get("category") != "security"]
    if diags and len(diags) == len(diagnostics(job)) and _all_in_diff(ctx, diags):
        return _decision("fix-loop", _shared_cap(ctx), "fix-loop", run_tool_fix_mode_first=True)
    return None


def _custom_rule(ctx, rule):
    return any(str(rule or "").startswith(p) for p in ctx.cfg.get("custom_static_rule_prefixes", []))


def _static(job, kind, ctx):
    if kind != "static-analysis":
        return None
    diags = diagnostics(job)
    if not diags or any(d.get("category") == "security" for d in diags) or not _all_in_diff(ctx, diags):
        return None
    custom = sorted({str(d.get("rule")) for d in diags if _custom_rule(ctx, d.get("rule"))})
    if custom:
        return _decision("handoff", _budget("none", 0), "gate-owner", custom_rules=custom)
    return _decision("fix-loop", _shared_cap(ctx), "fix-loop", run_tool_fix_mode_first=True)


def _missing_dep(job, kind, ctx):
    mods = missing_modules(job)
    if not mods:
        return None
    for m in mods:
        f = m.get("file")
        line = m.get("line")
        if m.get("exists") is not True or not f or not isinstance(line, int):
            return None
        if line not in ctx.added_lines.get(paths.normalize(f), set()):
            return None
    return _decision("suggested-patch", _budget("attempt", 1), "pr-author", modules=sorted(m.get("name") for m in mods))


def _type_compile(job, kind, ctx):
    if kind not in ("typecheck", "compile", "build"):
        return None
    diags = diagnostics(job)
    if not diags or any(d.get("category") == "security" for d in diags) or missing_modules(job):
        # Unresolved modules that row 9 rejected belong to the environment row.
        return None
    built_on_main = ctx.main_fails(job.get("job")) is False
    if all(ctx.in_diff(d.get("file")) or built_on_main for d in diags):
        return _decision("fix-loop", _shared_cap(ctx), "fix-loop", outside_diff_but_built_on_main=not _all_in_diff(ctx, diags))
    return None


def _touches_diff(ctx, t):
    return ctx.in_diff(t.get("file")) or any(ctx.in_diff(f) for f in t.get("code_under_test") or [])


def _unit(job, kind, ctx):
    if kind != "unit-test":
        return None
    tests = failed_tests(job)
    if not tests or any(t.get("snapshot") is True for t in tests) or not all(_touches_diff(ctx, t) for t in tests):
        return None
    if not ctx.unit_tests_fixable:
        return _decision("handoff", _budget("none", 0), "pr-author", fix_disabled="p2.2-test-edit-rules-not-blocking")
    return _decision("fix-loop", _shared_cap(ctx, 1), "fix-loop", then_handoff_with_diagnosis=True)


def _test_quality(job, kind, ctx):
    if kind != "test-quality":
        return None
    return _decision("fix-loop", _shared_cap(ctx), "fix-loop", fix_own_tests_only=True)


def _outside(job, kind, ctx):
    if kind not in TEST_KINDS:
        return None
    tests = failed_tests(job)
    if not tests or any(_touches_diff(ctx, t) for t in tests):
        return None
    main = ctx.main_job(job.get("job"))
    if main is None:
        return None
    main_failing = {t.get("id") for t in failed_tests(main)}
    if main.get("conclusion") == "success" or not ({t.get("id") for t in tests} & main_failing):
        return _decision("investigate-then-handoff", _budget("investigation", 1), "code-owner-or-pr-author")
    return None


def _integration(job, kind, ctx):
    snapshot = any(t.get("snapshot") is True for t in failed_tests(job))
    if kind in ("integration-test", "e2e-test") or snapshot:
        return _decision("handoff", _budget("none", 0), "code-owner-or-pr-author", snapshot=snapshot, never_update_snapshots=True)
    return None


def _dep_resolution(job, kind, ctx):
    hit = sorted(set(_codes(job, "error_codes")) & DEP_RESOLUTION_CODES)
    if not hit:
        return None
    used = int(job.get("reruns_done") or 0)
    route = "rerun-once" if used < 1 else "handoff-with-patch"
    return _decision(route, _budget("rerun", 1, used), "pr-author", codes=hit)


def _environment(job, kind, ctx):
    hit = sorted(set(_codes(job, "env")) & ENV_CODES)
    if not hit and not missing_modules(job):
        return None
    owner = "pr-author" if (ctx.workflow_changed or ctx.toolchain_changed) else "platform-team"
    return _decision("handoff", _budget("none", 0), owner, codes=hit, unresolved_modules=bool(missing_modules(job)),
                     no_patch_for_workflow_files=True)


def _security(job, kind, ctx):
    if kind == "security-scan" or any(d.get("category") == "security" for d in diagnostics(job)):
        return _decision("handoff", _budget("none", 0), "security-owner")
    return None


def _unclassified(job, kind, ctx):
    return _decision("handoff", _budget("none", 0), "pr-author")


RULES: Tuple[Tuple[str, Row], ...] = (
    ("gate-violation", _gate),
    ("stale-base", _stale),
    ("broken-main", _broken_main),
    ("misconfigured-secret", _misconfig),
    ("known-flaky-test", _flaky),
    ("infrastructure", _infra),
    ("lint-format", _lint),
    ("static-analysis", _static),
    ("missing-dependency-declaration", _missing_dep),
    ("type-compile", _type_compile),
    ("unit-test-changed-code", _unit),
    ("test-quality-gate", _test_quality),
    ("test-outside-diff", _outside),
    ("integration-e2e-snapshot", _integration),
    ("dependency-resolution", _dep_resolution),
    ("environment-config", _environment),
    ("security-scan", _security),
    ("unclassified", _unclassified),
)
assert tuple(name for name, _ in RULES) == ROWS


# --------------------------------------------------------------------------


def _hint(run: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    hint = run.get("diagnosis_hint")
    if not isinstance(hint, dict):
        return None
    out = {k: str(hint[k])[:2000] for k in HINT_KEYS if k in hint}
    out["use"] = "hint-only"
    return out


def classify_job(job: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    kind = config_mod.job_kind(ctx.cfg, job.get("job") or "", job.get("tool"), (job.get("failing_step") or {}).get("name"))
    unknown = sorted(
        set(_codes(job, "infra") + _codes(job, "env") + _codes(job, "error_codes")) - KNOWN_CODES
    )
    for row, rule in RULES:
        try:
            decision = rule(job, kind, ctx)
        except (EvidenceError, paths.PathError, TypeError, ValueError) as exc:
            # Malformed evidence never unlocks a route: hand it to a person.
            decision = _decision("handoff", _budget("none", 0), "pr-author", evidence_error=str(exc)[:200])
            row = "unclassified"
        if decision is None:
            continue
        signals = {
            "row": ROWS.index(row) + 1,
            "job_kind": kind,
            "failing_step": (job.get("failing_step") or {}).get("name"),
            "tool": job.get("tool"),
            "exit_code": job.get("exit_code"),
            "conclusion": job.get("conclusion"),
            "main_fails": ctx.main_fails(job.get("job") or ""),
            "error_signature": signature(job),
            "locations": _safe_locations(job),
            "unrecognized_codes": unknown,
        }
        signals.update(decision["row_signals"])
        return {
            "schema_version": SCHEMA_VERSION,
            "run_id": ctx.run.get("run_id"),
            "job": job.get("job"),
            "failure_type": row,
            "route": decision["route"],
            "retry_budget": decision["retry_budget"],
            "goes_to": decision["goes_to"],
            "signals": signals,
            "diagnosis_hint": _hint(ctx.run),
        }
    raise AssertionError("the unclassified row always matches")


def _safe_locations(job):
    try:
        return locations(job)
    except (paths.PathError, EvidenceError):
        return []


def classify_run(run: Dict[str, Any], cfg: Dict[str, Any], rules_yml_text: Optional[str] = None) -> Dict[str, Any]:
    """Classify each failed job, then apply the run-level stop rules."""
    if not isinstance(run, dict):
        raise EvidenceError("run evidence must be an object")
    try:
        ctx = Context(run, cfg, rules_yml_text)
        jobs = [j for j in _list(run.get("failed_jobs"), "failed_jobs") if isinstance(j, dict)]
    except (paths.PathError, EvidenceError, TypeError, ValueError, AttributeError) as exc:
        # The run is still labelled, and nothing is fixed.
        minimal = {k: run.get(k) for k in ("repo", "run_id", "pr_number", "diagnosis_hint")}
        ctx = Context(minimal, cfg, rules_yml_text)
        record = classify_job({"job": "(run)"}, ctx)
        record["signals"]["evidence_error"] = str(exc)[:200]
        return {"schema_version": SCHEMA_VERSION, "repo": run.get("repo"), "run_id": run.get("run_id"),
                "pr_number": run.get("pr_number"), "fixing_allowed": False, "stop_reason": "evidence-error",
                "labels": labels([record]), "jobs": [record]}
    records = [classify_job(j, ctx) for j in jobs]
    for job, r in zip(jobs, records):
        # A report written where PR code runs can be forged, so it may route a
        # failure to a person but never into the fix loop.
        if r["route"] == "fix-loop" and r["failure_type"] in REPORT_BASED_FIX_ROWS and job.get("report_trust") != TRUSTED_REPORTS:
            r["route"] = "handoff"
            r["goes_to"] = "pr-author"
            r["signals"]["fix_blocked"] = "report-not-from-trusted-harness"
    if not records:
        # A failed run with no failed job in the evidence is still labelled.
        records = [classify_job({"job": "(run)", "conclusion": run.get("run_conclusion")}, ctx)]

    stop_reason = None
    if any(r["failure_type"] == "gate-violation" for r in records):
        stop_reason = "gate-violation"
    elif run.get("changed_files_complete") is False:
        # The PR's file list was truncated, so a workflow edit could be hidden.
        stop_reason = "changed-files-incomplete"
    elif ctx.workflow_changed:
        # Job names and kinds come from the workflow; a PR that edits it could
        # rename a job to steer it into the fix loop.
        stop_reason = "workflow-changed-by-pr"
    if stop_reason:
        for r in records:
            if r["route"] == "fix-loop":
                r["route"] = "handoff"
                r["goes_to"] = "pr-author"
                r["signals"]["fixing_stopped_by"] = stop_reason

    return {
        "schema_version": SCHEMA_VERSION,
        "repo": run.get("repo"),
        "run_id": run.get("run_id"),
        "pr_number": run.get("pr_number"),
        "fixing_allowed": stop_reason is None and any(r["route"] == "fix-loop" for r in records),
        "stop_reason": stop_reason,
        "labels": labels(records),
        "jobs": records,
    }


def labels(records: Iterable[Dict[str, Any]]) -> List[str]:
    return sorted({"ci-failure/" + r["failure_type"] for r in records})


def check_run_payload(result: Dict[str, Any], head_sha: str) -> Dict[str, Any]:
    """The label on the run, as a neutral check run (never a required check)."""
    lines = ["| Job | Failure type | Route | Goes to |", "| --- | --- | --- | --- |"]
    for r in result["jobs"]:
        lines.append("| {} | {} | {} | {} |".format(_cell(r["job"]), r["failure_type"], r["route"], r["goes_to"]))
    if result["stop_reason"]:
        lines.append("\nAll fixing on this PR is stopped: `{}`.".format(result["stop_reason"]))
    return {
        "name": "failure-class",
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": "neutral",
        "external_id": "failure-class:{}".format(result["run_id"]),
        "output": {"title": ", ".join(result["labels"]), "summary": "\n".join(lines)},
    }


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ").replace("@", "@\u200b")[:100]
