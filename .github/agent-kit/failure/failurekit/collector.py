"""Builds P3.1 run evidence for a failed run, outside PR workflows.

Trust tiers:

A. Trusted: GitHub API facts (run, jobs, steps, timings, runner, check runs
   with their App id, PR files, commits, reviews, compare, main's runs) and
   config read from main.
B. Untrusted, written inside the PR's job: report files in artifacts, the
   runner's exit-code line (PR code can print lookalikes), and log text.

Rules that follow from that:

1. Gate violations come only from tier A: failed jobs named as gates, and
   check runs for the head commit. A gate check posted by any App other than
   the pinned one is itself a gate violation. No report can add or remove one.
2. A job's kind comes only from config (by job name) or the P1.7 tool name. A
   report in a format the kind doesn't allow is ignored, so a PR-written JUnit
   file can't make a test job look like lint.
3. A report is believed only if it was configured for this job, sits in an
   artifact of this run, was produced by the step the Jobs API says failed,
   the exit code is known, unconflicted and means "findings", it parses, and
   it shows at least one failure. Otherwise it is dropped. A malformed or
   inconsistent report taints the job, and all its reports are dropped.
4. Codes in `infra`, `env` and `error_codes` only route to retry, rerun or
   handoff rows, never to the fix loop. Tier-A codes (timeouts, runner loss,
   step identity) are added independently of reports.
5. Log text feeds nothing except `log_excerpt` (redacted, for the handoff
   comment) and the separate P1.7 `diagnosis_hint`.

Everything fails toward `unclassified` or a person.
"""
from __future__ import annotations

import fnmatch
import os
import re
import sys
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import config as config_mod
from . import paths, reports

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if os.path.join(ROOT, "advisory") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "advisory"))
from advisory_service import logs as adv_logs  # noqa: E402
from advisory_service import signals as adv_signals  # noqa: E402

FAILED = ("failure", "timed_out")
GATE_BAD = ("failure", "timed_out", "cancelled", "action_required", "stale", "startup_failure")
TAINT = ("report-malformed", "report-shows-no-failure", "report-tool-mismatch")
DEFAULT_INFRA_STEPS = {"Set up job": "network-error", "Initialize containers": "image-pull-error",
                       "Run actions/checkout@*": "git-transient"}


def _ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def _match_step(name: str, table: Dict[str, str]) -> Optional[str]:
    for pattern, code in table.items():
        if fnmatch.fnmatchcase(name or "", pattern):
            return code
    return None


def collector_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    return cfg.get("collector") or {}


# ---------------------------------------------------------------------------
# Tier A: Jobs API facts


def jobs_api_codes(job: Dict[str, Any], cfg: Dict[str, Any]) -> Tuple[List[str], List[str], List[str]]:
    """(infra, env, notes) from the Jobs API alone."""
    cc = collector_cfg(cfg)
    infra, env, notes = set(), set(), []
    steps = job.get("steps") or []
    failed = [s for s in steps if s.get("conclusion") in FAILED]
    if job.get("conclusion") == "timed_out":
        infra.add("job-timeout")
    start, end = _ts(job.get("started_at")), _ts(job.get("completed_at"))
    limit = (cc.get("job_timeout_minutes") or {}).get(job.get("name"), (cc.get("job_timeout_minutes") or {}).get("default", 360))
    if start and end and (end - start).total_seconds() >= float(limit) * 60 - 30:
        infra.add("job-timeout")
    no_runner = not job.get("runner_id") and not job.get("runner_name")
    if not steps and no_runner and job.get("conclusion") in ("failure", "cancelled"):
        infra.add("runner-wait-timeout")
    elif steps and not failed and job.get("conclusion") in ("failure", "cancelled") and any(
            s.get("status") != "completed" or s.get("conclusion") is None for s in steps):
        # The job ended while a step never finished, and no step failed: the
        # runner went away.
        infra.add("runner-lost")
    if failed:
        name = failed[0].get("name") or ""
        code = _match_step(name, cc.get("infra_steps", DEFAULT_INFRA_STEPS))
        if code:
            infra.add(code)
        code = _match_step(name, cc.get("env_steps") or {})
        if code:
            env.add(code)
    return sorted(infra), sorted(env), notes


def is_failed(job: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    if job.get("conclusion") in FAILED:
        return True
    infra, _, _ = jobs_api_codes(job, cfg)
    # GitHub ends a job that hits timeout-minutes as "cancelled"; a person or a
    # concurrency group cancelling it leaves no such sign and is not a failure.
    return job.get("conclusion") == "cancelled" and bool({"runner-lost", "runner-wait-timeout", "job-timeout"} & set(infra))


# ---------------------------------------------------------------------------
# Tier B: reports, believed only after cross-checks


def _accept_report(spec: Dict[str, Any], kind: str, failing_step: Optional[str], exit_code: Optional[int],
                   artifacts: Dict[str, Dict[str, bytes]], roots: List[str], limit: int, exit_conflict: bool = False):
    """Returns (Report or None, note, extra env codes)."""
    fmt = spec.get("format")
    if fmt not in reports.PARSERS:
        return None, "report-format-unknown", []
    if kind not in reports.FORMAT_KINDS[fmt]:
        return None, "report-format-not-allowed-for-kind", []
    if spec.get("step") != failing_step:
        return None, "report-step-did-not-fail", []
    files = artifacts.get(spec.get("artifact") or "")
    if files is None or spec.get("file") not in files:
        return None, "report-missing", []
    if exit_conflict:
        # The job printed a lookalike exit line: someone is trying to steer this.
        return None, "exit-code-unverified", []
    if exit_code is not None:
        if exit_code in reports.TOOL_BROKE_EXIT.get(fmt, set()):
            return None, "tool-broke", ["ci-config-error"]
        allowed = reports.FINDINGS_EXIT[fmt]
        if (allowed is not None and exit_code not in allowed) or exit_code == 0:
            return None, "exit-code-not-findings", []
    raw = files[spec["file"]]
    if len(raw) > limit:
        return None, "report-malformed", []
    try:
        text = raw.decode("utf-8")
        kw = {"expect_tool": spec["tool"]} if fmt == "sarif" and spec.get("tool") else {}
        rep = reports.parse(fmt, text, roots, **kw)
    except reports.ReportError as exc:
        return None, "report-tool-mismatch" if "expected" in str(exc) else "report-malformed", []
    except UnicodeDecodeError:
        return None, "report-malformed", []
    if rep.failures() == 0:
        return None, "report-shows-no-failure", []
    if exit_code is None:
        # No readable log. The report still labels the failure for a person,
        # but the job is untrusted, so it can't reach the fix loop.
        return rep, "accepted-without-exit-code:" + fmt, []
    return rep, "accepted:" + fmt, []


def build_job(job: Dict[str, Any], raw_log: Optional[str], artifacts: Dict[str, Dict[str, bytes]],
              cfg: Dict[str, Any], quarantined: Iterable[str] = (), registry: Optional[Dict[str, bool]] = None,
              prior_attempts: Iterable[Dict[str, Any]] = (), run_attempt: int = 1,
              excerpt: bool = True) -> Dict[str, Any]:
    cc = collector_cfg(cfg)
    sig = adv_signals.job_signal(job, raw_log)
    step = sig.get("failing_step") or None
    step_name = step.get("name") if step else None
    exit_code = None if sig.get("exit_code_conflict") else sig.get("exit_code")
    name = job.get("name") or ""
    kind = config_mod.job_kind(cfg, name, sig.get("tool"), step_name)
    infra, env, notes = jobs_api_codes(job, cfg)
    error_codes: List[str] = []
    merged = reports.Report("merged")
    accepted = []
    accepted_sources = []
    tainted = False
    for spec in (cc.get("reports") or {}).get(name, []):
        rep, note, extra_env = _accept_report(spec, kind, step_name, exit_code, artifacts,
                                              cc.get("workspace_roots") or [], int(cc.get("max_report_bytes", 5 * 2 ** 20)),
                                              bool(sig.get("exit_code_conflict")))
        notes.append("{}: {}".format(spec.get("file"), note))
        env += extra_env
        if note in TAINT:
            tainted = True
        if rep is not None:
            accepted.append(rep)
            accepted_sources.append(spec.get("source") == "trusted-harness" and exit_code is not None)
    if tainted:
        accepted = []
        notes.append("reports-tainted")
    trust = "trusted-harness" if accepted and all(s for s in accepted_sources) else "untrusted"
    for rep in accepted:
        merged.diagnostics += rep.diagnostics
        merged.tests += rep.tests
        merged.missing_modules += rep.missing_modules
        error_codes += rep.error_codes
        env += rep.env
        infra += rep.infra
    q = list(quarantined)
    for t in merged.tests:
        key = t.pop("quarantine_key", None) or t["id"]
        # Same matching as gates/test-quality: exact, or a parametrized case of it.
        t["quarantined"] = any(key == qid or key.startswith(qid + "[") for qid in q)
    for m in merged.missing_modules:
        m["exists"] = _exists(registry, m)
    out = {
        "job": name,
        "job_id": job.get("id"),
        "conclusion": job.get("conclusion"),
        "failing_step": {"number": step.get("number"), "name": step_name} if step else None,
        "tool": sig.get("tool") if sig.get("tool") != "unknown" else None,
        "exit_code": exit_code,
        "infra": sorted(set(infra)),
        "env": sorted(set(env)),
        "error_codes": sorted(set(error_codes)),
        "report": merged.to_report(),
        "report_trust": trust,
        "reruns_done": max(0, int(run_attempt) - 1),
        "infra_retries_done": max(0, int(run_attempt) - 1),
        "collector_notes": notes + (["exit-code-conflict"] if sig.get("exit_code_conflict") else []),
    }
    # Passed in an earlier attempt of this same run, on the same commit: flaky.
    for att in prior_attempts:
        for pj in att.get("jobs") or []:
            if pj.get("name") == name and pj.get("conclusion") == "success":
                out["rerun"] = {"attempted": True, "passed": True}
    if excerpt and raw_log:
        started, completed = _step_times(job, step)
        prepared = adv_logs.prepare(raw_log, started, completed, max_lines=60, max_chars=6000)
        out["log_excerpt"] = prepared.text
    return out


def _exists(registry, module) -> bool:
    """True only on a positive answer. A dict maps name to bool; a callable
    takes (name, ecosystem) and returns True, False or None (unknown)."""
    if registry is None:
        return False
    if callable(registry):
        try:
            return registry(module["name"], module.get("ecosystem")) is True
        except Exception:  # noqa: BLE001 - any lookup failure is "unknown"
            return False
    return registry.get(module["name"]) is True


def _step_times(job, step):
    if not step:
        return None, None
    for s in job.get("steps") or []:
        if s.get("number") == step.get("number"):
            return s.get("started_at"), s.get("completed_at")
    return None, None


# ---------------------------------------------------------------------------
# Gates from check runs


def gate_jobs(check_runs: Iterable[Dict[str, Any]], cfg: Dict[str, Any], already: Iterable[str]) -> List[Dict[str, Any]]:
    pins = collector_cfg(cfg).get("gate_app_ids") or {}
    seen = set(already)
    out = []
    for name, app_id in pins.items():
        runs = [c for c in check_runs if c.get("name") == name]
        rules = []
        conclusion = None
        for c in runs:
            if (c.get("app") or {}).get("id") != app_id:
                rules.append("impersonated-check-run")
            elif c.get("status") == "completed" and c.get("conclusion") in GATE_BAD:
                rules.append("check-{}".format(c.get("conclusion")))
                conclusion = c.get("conclusion")
        if rules and name not in seen:
            out.append({"job": name, "conclusion": conclusion or "failure", "failing_step": None, "tool": None,
                        "exit_code": None, "gate": {"rules_fired": sorted(set(rules))},
                        "infra": [], "env": [], "error_codes": [], "report": {},
                        "collector_notes": ["from-check-runs"]})
            seen.add(name)
        elif rules:
            for j in out:
                if j["job"] == name:
                    j["gate"]["rules_fired"] = sorted(set(j["gate"]["rules_fired"]) | set(rules))
    return out


# ---------------------------------------------------------------------------
# PR facts

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def added_lines(patch: Optional[str]) -> Optional[List[int]]:
    if not patch:
        return None
    lines, new = [], None
    for line in patch.split("\n"):
        m = HUNK.match(line)
        if m:
            new = int(m.group(1))
            continue
        if new is None:
            continue
        if line.startswith("+"):
            lines.append(new)
            new += 1
        elif line.startswith("-"):
            continue
        elif line.startswith("\\"):
            continue
        else:
            new += 1
    return lines


def pr_facts(snapshot: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    agents = set(collector_cfg(cfg).get("agent_logins") or [])
    pr = snapshot.get("pr") or {}
    files = snapshot.get("pr_files") or []
    changed, added, lines = set(), [], {}
    for f in files:
        try:
            name = paths.normalize(f["filename"])
        except (KeyError, paths.PathError):
            continue
        changed.add(name)
        if f.get("previous_filename"):
            try:
                changed.add(paths.normalize(f["previous_filename"]))
            except paths.PathError:
                pass
        if f.get("status") == "added":
            added.append(name)
        al = added_lines(f.get("patch"))
        if al is not None:
            lines[name] = al
    complete = len(files) < 3000 and bool(snapshot.get("pr_files_complete", True)) and int(pr.get("changed_files", len(files)) or 0) <= len(files)
    commits = snapshot.get("pr_commits") or []
    human = any(((c.get("author") or {}).get("login") not in agents) for c in commits)
    latest = {}
    for r in snapshot.get("pr_reviews") or []:
        login = (r.get("user") or {}).get("login")
        if r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[login] = r.get("state")
    compare = snapshot.get("compare") or {}
    return {
        "pr_number": pr.get("number"),
        "actor_kind": "agent" if (pr.get("user") or {}).get("login") in agents else "human",
        "pr_has_human_commits": human,
        "pr_approved": "APPROVED" in latest.values(),
        "branch_behind_main": int(compare.get("behind_by") or 0) > 0 if compare else False,
        "changed_files": sorted(changed),
        "changed_files_complete": complete,
        "added_files": sorted(added),
        "added_lines": lines,
    }


def latest_main_run(runs: Iterable[Dict[str, Any]], workflow_id: Any, default_branch: str) -> Optional[Dict[str, Any]]:
    """Sort ourselves: list order from the API is not guaranteed (see the limits/ note)."""
    cands = [r for r in runs if r.get("workflow_id") == workflow_id and r.get("head_branch") == default_branch
             and r.get("event") in ("push", "schedule", "merge_group", "workflow_dispatch") and r.get("status") == "completed"]
    cands.sort(key=lambda r: (r.get("created_at") or "", r.get("id") or 0))
    return cands[-1] if cands else None


# ---------------------------------------------------------------------------


def build_evidence(snapshot: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """snapshot: what github_read.fetch_snapshot returns (or recorded fixtures)."""
    run = snapshot["run"]
    q = snapshot.get("quarantined_tests") or []
    reg = snapshot.get("registry_lookup") or snapshot.get("registry") or {}
    failed_jobs = []
    for job in snapshot.get("jobs") or []:
        if not is_failed(job, cfg):
            continue
        failed_jobs.append(build_job(job, (snapshot.get("logs") or {}).get(job.get("id")),
                                     snapshot.get("artifacts") or {}, cfg, q, reg,
                                     snapshot.get("prior_attempts") or [], run.get("run_attempt", 1)))
    failed_jobs += gate_jobs(snapshot.get("check_runs") or [], cfg, [j["job"] for j in failed_jobs])

    main = None
    m = snapshot.get("main") or {}
    if m.get("run"):
        mj = {}
        for job in m.get("jobs") or []:
            if job.get("conclusion") == "success":
                mj[job["name"]] = {"conclusion": "success"}
            elif is_failed(job, cfg):
                built = build_job(job, (m.get("logs") or {}).get(job.get("id")), m.get("artifacts") or {}, cfg,
                                  q, reg, excerpt=False)
                built["conclusion"] = job.get("conclusion")
                mj[job["name"]] = built
        main = {"run_id": m["run"].get("id"), "head_sha": m["run"].get("head_sha"), "jobs": mj}

    fix_state = snapshot.get("fix_state") or {}
    evidence = {
        "schema_version": 1,
        "source": "failure-collector",
        "repo": snapshot.get("repo"),
        "run_id": run.get("id"),
        "run_attempt": run.get("run_attempt", 1),
        "head_sha": run.get("head_sha"),
        "workflow_path": run.get("path"),
        "run_conclusion": run.get("conclusion"),
        "rebases_done": sum(1 for e in fix_state.get("uncounted", []) if e.get("kind") == "rebase"),
        "main_latest": main,
        "failed_jobs": failed_jobs,
        "diagnosis_hint": snapshot.get("diagnosis_hint"),
        "collector_notes": list(snapshot.get("collector_notes") or []),
    }
    evidence.update(pr_facts(snapshot, cfg))
    return evidence
