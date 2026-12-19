# failure/ contract (P3.1 output, P3.2 and P3.3 input)

This is the shared classifier contract for `deps/`, `conflicts/`, `review/`, `evalgate/` and anyone else who reads a classification. The machine-readable form is [`schema/classification.schema.json`](schema/classification.schema.json). `failurekit/classifier.py` is the implementation, and `tests/test_classifier.py` checks that this file and the schema list every type, route and owner the code can emit.

## Output: one JSON object per failed job

```json
{
  "schema_version": 1,
  "run_id": 1001,
  "job": "lint",
  "failure_type": "lint-format",
  "route": "fix-loop",
  "retry_budget": {"kind": "fix-attempts", "max": 2, "used": 0, "counts_toward_pr_cap": true, "shared_pr_cap": true},
  "goes_to": "fix-loop",
  "signals": {"row": 7, "job_kind": "lint", "failing_step": "Run lint", "tool": "eslint", "exit_code": 1,
              "conclusion": "failure", "main_fails": false, "error_signature": "3f0c…", "locations": ["web/index.js"],
              "unrecognized_codes": [], "run_tool_fix_mode_first": true},
  "diagnosis_hint": {"failure_type": "lint", "root_cause": "…", "confidence": "high", "use": "hint-only"}
}
```

| Field | Meaning |
| --- | --- |
| `run_id`, `job` | The workflow run and the job name from main's workflow. A failed run with no failed job in the evidence gets one record with `job: "(run)"`, so every failed run is labelled |
| `failure_type` | One of the 18 types below, the first routing-table row that matched |
| `route` | What happens next. Consumers act on `route`, not on `failure_type` |
| `retry_budget` | `kind` is `none`, `rebase`, `rerun`, `retry`, `fix-attempts`, `attempt` or `investigation`. `max` is that row's budget, `used` what the evidence says is spent. `counts_toward_pr_cap` is true only for fix attempts. `shared_pr_cap` marks rows whose budget is the PR's shared cap of 3 |
| `goes_to` | Who owns it next |
| `signals` | Structured facts only: `row` (1–18), `job_kind`, `failing_step`, `tool`, `exit_code`, `conclusion`, `main_fails` (true, false or null when unknown), `error_signature` (same error = same value), `locations` (files the failure names), `unrecognized_codes`, plus per-row keys such as `flag_reviewer`, `fix_disabled`, `fixing_stopped_by` |
| `diagnosis_hint` | The P1.7 model's output, copied through with `use: "hint-only"`, or null. **No rule reads it.** It exists for the handoff comment |

`classify_run` wraps the records in a run object: `repo`, `run_id`, `pr_number`, `fixing_allowed`, `stop_reason` (`gate-violation`, `changed-files-incomplete`, `workflow-changed-by-pr`, `evidence-error` or null), `labels` (`ci-failure/<type>`, one per type present) and `jobs`. `cli classify --jsonl` prints the bare records, one per line.

## Failure types, in table order

The first match wins. Rows are checked per job.

| # | `failure_type` | Structured signal | `route` | `goes_to` | Budget |
| --- | --- | --- | --- | --- | --- |
| 1 | `gate-violation` | Job kind `gate`, or the job is in `gate_checks` (`tamper-check`, `check-integrity`, `required-checks-verified`) | `human-only` | `code-owner` | none |
| 2 | `stale-base` | `branch_behind_main` | `rebase-rerun` for an agent PR with no human commits and no approval; else `ask-author-update`; `handoff` once the rebase is spent | `agent` / `pr-author` | 1 rebase, not counted |
| 3 | `broken-main` | Same job failed on main's latest run with the same `error_signature` | `report-stop` | `main-owner` | none |
| 4 | `misconfigured-secret` | `env` has `missing-env-var`, `invalid-env-var`, `missing-secret`, `invalid-secret`, `registry-auth-failed` or `cloud-auth-failed` | `handoff` | `platform-team` | none |
| 5 | `known-flaky-test` | Every failed test is `quarantined`, or `rerun.passed` | `rerun-once`, then `handoff`. `flag_reviewer` when not quarantined and it covers the diff | `flake-tracker` | 1 rerun, not counted |
| 6 | `infrastructure` | `infra` code (`runner-lost`, `runner-wait-timeout`, `oom-kill`, `job-timeout`, `network-error`, `image-pull-error`, `rate-limit`, `git-transient`), exit code 137, or conclusion `timed_out` | `retry-backoff`, then `handoff`. A repeated timeout or OOM while main passes goes to `pr-author` | `platform-team` | 2 retries, not counted |
| 7 | `lint-format` | Kind `lint` or `format`, every diagnostic in a changed file, none a security rule | `fix-loop`, tool fix mode first | `fix-loop` | shared PR cap |
| 8 | `static-analysis` | Kind `static-analysis`, every diagnostic in a changed file, none security. A rule under `custom_static_rule_prefixes` goes to its owner | `fix-loop`, or `handoff` | `fix-loop` / `gate-owner` | shared PR cap |
| 9 | `missing-dependency-declaration` | Every `missing_modules` entry has `exists: true` and sits on a line the PR added | `suggested-patch` | `pr-author` | 1 attempt |
| 10 | `type-compile` | Kind `typecheck`, `compile` or `build`, every diagnostic in a changed file or the job passed on main, and no unresolved module (those that row 9 rejected go to row 16) | `fix-loop` | `fix-loop` | shared PR cap |
| 11 | `unit-test-changed-code` | Kind `unit-test`, every failed test or its `code_under_test` in the diff, no snapshot. Fix loop only when the P2.2 flag (and, if given, `rules.yml`) confirms the test-edit rules block; otherwise `handoff` with `fix_disabled` | `fix-loop` / `handoff` | `fix-loop` / `pr-author` | 1 attempt within the PR cap |
| 12 | `test-quality-gate` | Kind `test-quality` (P2.3, P2.4, P2.11) | `fix-loop`, the PR's own new tests only | `fix-loop` | shared PR cap |
| 13 | `test-outside-diff` | Test job, no failed test touches the diff, and main's same job passed or doesn't fail those tests | `investigate-then-handoff` | `code-owner-or-pr-author` | 1 investigation |
| 14 | `integration-e2e-snapshot` | Kind `integration-test` or `e2e-test`, or any failed test with `snapshot: true` | `handoff` | `code-owner-or-pr-author` | none |
| 15 | `dependency-resolution` | `error_codes` has `ERESOLVE`, `ResolutionImpossible` or `dependency-resolution` | `rerun-once`, then `handoff-with-patch` | `pr-author` | 1 rerun |
| 16 | `environment-config` | `env` has `missing-tool`, `tool-version`, `workflow-syntax` or `ci-config-error`, or modules unresolved that row 9 rejected | `handoff` | `platform-team`, or `pr-author` if the PR changed workflow or toolchain paths | none |
| 17 | `security-scan` | Kind `security-scan`, or any diagnostic with `category: "security"` | `handoff` | `security-owner` | none |
| 18 | `unclassified` | Nothing above, or malformed evidence | `handoff` | `pr-author` | none |

`route` values: `human-only`, `rebase-rerun`, `ask-author-update`, `report-stop`, `handoff`, `rerun-once`, `retry-backoff`, `fix-loop`, `suggested-patch`, `investigate-then-handoff`, `handoff-with-patch`.

`goes_to` values: `code-owner`, `agent`, `main-owner`, `platform-team`, `flake-tracker`, `fix-loop`, `gate-owner`, `pr-author`, `code-owner-or-pr-author`, `security-owner`.

### Run-level rules

- A `gate-violation` in any job sets `stop_reason: "gate-violation"` and `fixing_allowed: false`. Every other job keeps its true `failure_type` (the label stays honest) but a `fix-loop` route becomes `handoff` to `pr-author`, with `signals.fixing_stopped_by`.
- If the PR changes a path in `workflow_paths`, the same happens with `workflow-changed-by-pr`. Job names and kinds come from the workflow, so a PR that edits it could rename a job to reach the fix loop. P2.9 and CODEOWNERS also cover this; the classifier doesn't rely on them.
- If the PR's file list was truncated (`changed_files_complete: false`), the same happens with `changed-files-incomplete`, because a hidden workflow edit can't be ruled out.
- Rows 7, 8, 10 and 11 decide from a tool report. They reach the fix loop only when the job's `report_trust` is `trusted-harness`. Otherwise the route becomes `handoff` to `pr-author`, with `signals.fix_blocked: "report-not-from-trusted-harness"`. A missing `report_trust` counts as untrusted. Row 12 (`test-quality-gate`) is decided by the gate job's own failure and needs no report.
- Malformed evidence never unlocks anything: that job, or the whole run, becomes `unclassified`.

## Input: run evidence

Built by `failurekit/collector.py` (`cli collect`) outside PR workflows: from `templates/failure-collector.yml` on `workflow_run`, or from the advisory/ App service. The classifier reads this and nothing else.

| Field | Source | Trust |
| --- | --- | --- |
| `repo`, `run_id`, `run_attempt`, `head_sha`, `run_conclusion` | Workflow run API | Trusted |
| `pr_number`, `actor_kind` | Pulls API; `actor_kind` from `collector.agent_logins` | Trusted |
| `pr_has_human_commits` | Any PR commit whose author isn't an agent login, or has no GitHub login | Trusted |
| `pr_approved` | Latest review per reviewer is `APPROVED` (a later `DISMISSED` cancels it) | Trusted |
| `branch_behind_main` | Compare API `behind_by > 0` | Trusted |
| `rebases_done` | Fix-loop state, `uncounted` rebase events | Trusted (held outside the sandbox) |
| `changed_files`, `added_files`, `added_lines`, `changed_files_complete` | PR files API, including `previous_filename` of renames; added lines from each file's `patch` hunks (none when GitHub omits the patch); complete is false at the API's 3,000-file limit | Trusted |
| `main_latest` | Latest completed run of the same workflow on the default branch, sorted by `created_at` by the collector, with each job built the same way as the PR's | Trusted API; reports from main's own code |
| `diagnosis_hint` | P1.7 `hint_only_view(...)["hint"]` | Model output; never read by a rule |
| `failed_jobs[]` | See below | Mixed |

Per failed job (conclusion `failure` or `timed_out`, or `cancelled` with runner loss, a runner-wait timeout, or a run time at its `job_timeout_minutes`, which is how GitHub ends a timed-out job):

| Field | Source | Trust |
| --- | --- | --- |
| `job`, `job_id`, `conclusion`, `failing_step` | Jobs API (first step with a failed conclusion) | Trusted |
| `tool` | P1.7 `tool_from_names` on the step and job names | Trusted (names come from main's workflow) |
| (kind) | Not a field: the classifier recomputes it from `job_kinds` by job name, or, for a job mapped to `multi` or unmapped, from `step_kinds` by the failing step's name, then from the tool | From config |
| `exit_code` | The runner's `Process completed with exit code N.` line inside the failing step's time window (advisory `logs.exit_code`). Null when the log is missing, or when the window holds different codes because PR output printed a lookalike (noted as `exit-code-conflict`) | Untrusted, cross-checked |
| `infra` | Jobs API: `timed_out`, run time at the job's `timeout-minutes`, a step left unfinished with no failed step (`runner-lost`), no runner and no steps (`runner-wait-timeout`), failing-step identity from `collector.infra_steps`. Also network, rate-limit and other codes from accepted npm or pip reports | Trusted, plus untrusted report codes |
| `env` | Failing-step identity from `collector.env_steps` (registry login, cloud credentials, required variables, toolchain setup); a tool exit code meaning the tool itself broke (`ci-config-error`); npm auth codes; tsc global errors | Trusted, plus untrusted report codes |
| `error_codes` | npm `--json` `error.code`, `templates/pip_result.py` codes | Untrusted |
| `report` | Accepted reports only, merged: `diagnostics[]` (`file`, `line`, `rule`, `category`), `tests[]` (`id`, `file`, `outcome`, `snapshot`, `quarantined`), `missing_modules[]` (`name`, `file`, `line`, `exists`) | Untrusted, cross-checked |
| `report_trust` | `trusted-harness` when every accepted report's spec says so, else `untrusted` | From config |
| `rerun`, `reruns_done`, `infra_retries_done` | Earlier attempts of the same run: the same job passing there sets `rerun.passed`; both counts are `run_attempt - 1` | Trusted |
| `log_excerpt` | Redacted tail of the failing step's log, for the handoff comment only | Untrusted; never read by a rule |
| `collector_notes` | Why each configured report was accepted or dropped | Diagnostic |

Quarantine comes from main's P2.4 list, `gates/test-quality/config/quarantine.json` (`cli collect --quarantine`, read by `quarantine.py` with suite_gate.py's rules: expired entries block again, one bad entry voids the list). A test is quarantined when its `file::name` key equals an active id or is a parametrized case of one. JUnit keys come from the `file` attribute (pytest's xunit1 family) plus the class part of `classname`, pytest-json keys from the nodeid, and jest and vitest keys from `file::fullName`. An unreadable list counts as empty and adds a run-level `collector_notes` entry.

`exists` comes from `registry.RegistryLookup` (GETs to `collector.registry.npm_url` / `pypi_url`, meant for the internal mirror) or a precomputed `registry` map. Only a literal `true` answer counts: errors, timeouts, odd responses and names that fail the ecosystem's naming rules are unknown, and the failure goes to the environment row. Python import names are looked up only through `python_module_map` unless `python_same_name` is on. `workspace_packages` exist without a request. At most 20 lookups per run.

### When a report is believed

Reports are configured per job in `collector.reports` with `format`, `artifact`, `file`, `step`, `source` and, for SARIF, `tool`. A report is accepted only if all of these hold:

1. Its format is allowed for the job's kind (`reports.FORMAT_KINDS`), so a JUnit file can never describe a lint job.
2. Its `step` is the step the Jobs API says failed.
3. It sits in an artifact whose API `workflow_run.id` is this run.
4. The exit code isn't conflicted. When it is known, it must be one the tool uses for "found problems" (`reports.FINDINGS_EXIT`); a code meaning the tool broke adds `ci-config-error` instead. When the log is missing it is unknown: the report is still accepted (noted `accepted-without-exit-code`), but the job's `report_trust` is then `untrusted` whatever the spec says.
5. It parses: valid JSON or XML (XML with a DOCTYPE or ENTITY is refused), paths inside the repo after stripping the runner workspace prefix, the SARIF driver matches `tool`, size and entry limits hold.
6. It shows at least one failure.

A report failing step 5 or 6 taints the job, and all its reports are dropped. Formats: `eslint-json`, `ruff-json`, `file-list`, `mypy-json`, `tsc-text`, `junit-xml`, `pytest-json`, `jest-json`, `vitest-json`, `sarif`, `npm-json`, `pip-result`.

`source` is `pr-job` (the default) or `trusted-harness`. Use `trusted-harness` only for a job that runs main's harness and config on the PR's files and deletes PR-supplied reports first, like gates/integrity's `trusted-results`. Static tools (ruff, eslint with main's config and plugins, mypy, tsc) can run that way without executing PR code; test runners can't, because the tests are PR code (see README).

Codes in `infra`, `env` and `error_codes` can only route to rows 4, 6, 15 and 16 (handoff, retry, rerun), never to the fix loop. Gate violations come only from the Jobs API and check runs: a gate check posted by any App other than the one in `collector.gate_app_ids`, or a failed, cancelled, timed-out, stale or action-required one from the pinned App, adds a `gate-violation` job (`gate.rules_fired`: `impersonated-check-run`, `check-<conclusion>`).

## Handoff events (P3.3 metric)

`handoff_events.collect` (`cli handoff-events`) turns a PR's comments, commits, later runs and state into `metrics.py` ledger events. `handoff` is a comment by `collector.handoff_bot_login` carrying the marker. `agent-asked-again` is a later human comment matching `agent_trigger_patterns` outside code spans, or a commit by an agent login. `resolved` is the same job succeeding in a later run, or the PR merging. `abandoned` is the PR closing unmerged. Comments by anyone else carrying the marker are ignored.

## Fix loop state and stop reasons (P3.2)

`fixloop.State` is JSON, one file per PR, held by the trusted caller: `attempts[]` (counted: `kind` `fix` or `review-fix`), `uncounted[]` (`rerun`, `rebase`, `infra-retry`, `tool-fix-mode`), `cost_usd`, `seen` (error signatures per failure) and `stopped`. Stop reasons: `gate-violation`, `workflow-changed-by-pr`, `budget-exhausted` (with `which`: `pr-cap`, `failure-cap` or `cost`), `same-error-twice`, `moved-to-unrelated-code`, `protected-path`, `unclaimed-files`, `claims-error`, `not-reproduced`, `sandbox-error`, `evidence-error`, `changed-files-incomplete`. Any stop ends fixing on the PR.

`review/` (P4.2) should call `FixLoop.review_fix(state, run, finding_ids, patch)` for every push that fixes AI review findings. It counts toward the PR cap and is path-checked; at the cap it returns `cap-reached` with the finding IDs that need a recorded reason.

## Claims (P3.6, owned by conflicts/)

`claims check --repo R --pr N --paths P...`: exit 0 all claimed, 1 not, 2 error. The command comes from `fix_loop.claims_command`. A missing binary, a timeout or any other exit code is treated as an error and stops the loop.
