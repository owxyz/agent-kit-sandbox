# Failure routing: classifier, bounded fix loop, handoff

Tickets **P3.1** (failure classifier), **P3.2** (bounded fix loop) and **P3.3** (handoff template). Python 3.9+, standard library only. No GitHub App, pilot repo or model is wired in yet, so every external piece (GitHub, the sandboxed agent, the claims service) sits behind an interface and is faked in the tests. The output schema other folders depend on is in [CONTRACT.md](CONTRACT.md).

## How it fits together

1. `collector.py` builds **run evidence** for a failed run, outside PR workflows (`templates/failure-collector.yml` on `workflow_run`, read-only token, main's code only). It reads the Jobs API, check runs, the PR's files, commits and reviews, and main's latest run through `github_read.py` (GET only), and the jobs' report artifacts through `reports.py`. Every report is cross-checked against the Jobs API before it counts ([CONTRACT.md](CONTRACT.md#input-run-evidence)).
2. `classifier.classify_run` walks the 18 routing-table rows top to bottom for each failed job, applies the run-level stop rules, and returns one record per job and the `ci-failure/<type>` labels. `check_run_payload` turns that into a neutral `failure-class` check run.
3. `fixloop.FixLoop.run` takes the `fix-loop` records. For each one it reproduces the failure in the sandbox, tries the tool's fix mode (not counted), then asks the agent for a fix. Every patch is checked against protected paths and the claims CLI, and verified in the sandbox before it is pushed. It applies the caps and stop rules on every pass.
4. Anything not fixed gets `handoff.render`, a PR comment body. `handoff_events.py` reads the PR's later comments, commits and runs into ledger events, and `metrics.py` measures how often a handoff is resolved without asking the agent again.

## Acceptance criteria

**Status:** *Tested* means a passing test here exercises it. *Needs repo* means the code is ready, but the criterion can only be proven on a real repository, App or service.

| Ticket | Criterion | Where | Status |
| --- | --- | --- | --- |
| P3.1 | Applies the routing table top to bottom, gate violations first | `classifier.RULES` (the list order is the algorithm); `test_classifier.EveryRow` (one test per row, 18 rows, plus variants), `Order.test_first_match_wins` | Tested |
| P3.1 | Multi-job runs classified job by job; a gate violation stops all fixing | `classify_run`; `RunLevel.test_multi_job_classified_job_by_job`, `test_gate_violation_in_any_job_stops_all_fixing`; `fixloop.run` refuses too, and remembers it for later runs (`StopRules.test_gate_violation_stops_everything`) | Tested |
| P3.1 | Structured signals only; diagnosis is a hint | No rule reads `log_excerpt` or `diagnosis_hint`; `test_injection.py` runs 6 injected log texts and 3 hostile hints over 7 job types and checks the result is byte-identical; a PR that edits workflows can't rename a job into the fix loop | Tested. Mutation check: making one row read the log or the hint fails these tests |
| P3.1 | Unclassified failures go to a human | Row 18 → `handoff` to `pr-author`; malformed evidence also lands there; `test_18_unclassified`, `test_malformed_evidence_is_unclassified_not_an_error` | Tested |
| P3.1 | Labels every failed run with its failure type | `labels`, `check_run_payload`; a run with no failed job in the evidence still gets `(run)` → `unclassified`; `test_every_failed_run_gets_a_label` | Tested; posting the check run or PR label needs repo |
| P3.1 | Type list and output schema published | `CONTRACT.md`, `schema/classification.schema.json`; `test_all_routes_and_owners_are_declared` keeps them in sync with the code | Tested |
| P3.2 | Acts only on allowlisted types | `FixLoop.allowlisted`: route must be `fix-loop`, type on the allowlist, and the allowlist may name only the table's fix-loop rows (`config.validate`); `Acts.test_only_fix_loop_routes_are_acted_on`, `test_type_removed_from_allowlist_is_not_acted_on` | Tested |
| P3.2 | Unit-test failures only once P2.2 test-edit rules block | Flag `unit_tests_fixable_p22_test_edit_rules_blocking`, cross-checked against `gates/tamper/rules.yml` when given; `test_unit_tests_need_the_p22_flag`, `test_unit_tests_flag_true_but_real_rules_file_still_warn` (the real file is all `warn` today) | Tested |
| P3.2 | At most 3 per PR, 2 per failure, AI review pushes count | `State`, `_budget_left`, `review_fix`; config can lower caps but not raise them; `Caps` tests, including the unit-test row's 1 attempt | Tested |
| P3.2 | Reruns, rebases, infra retries don't count | `State.record_uncounted`; tool fix mode is recorded there too; `test_reruns_rebases_infra_retries_do_not_count`, `test_tool_fix_mode_first_is_not_counted` | Tested |
| P3.2 | Every attempt reproduced in the sandbox first | `_fix_one` calls `sandbox.reproduce` before any agent call and requires the same error signature; `RuntimeSandbox` runs it through `runtime/sandbox/runner.py`; `test_not_reproduced_in_sandbox`, `test_reproduced_with_a_different_error_is_not_reproduced`, `test_fake_runner_end_to_end` | Tested with a fake sandbox and a fake runner; Needs repo and Docker for the real runner |
| P3.2 | Stops on same error twice | `seen` signatures per failure, in-loop and across CI runs; `test_same_error_twice`, `test_same_error_twice_across_ci_runs` | Tested |
| P3.2 | Stops on failure moving to unrelated code | `_pre_attempt`: after any attempt, the failure's files must be in the PR, earlier failures or earlier fixes; `test_failure_moving_to_unrelated_code` | Tested |
| P3.2 | Stops on protected or unclaimed files | `check_paths` for agent fixes, tool fix mode and review fixes; claims through the real `conflicts/bin/claims` over a real store (R2.1); a missing CLI or exit 2 fails closed; `StopRules` tests | Tested with the real claims CLI |
| P3.2 | Stops on budget exhausted | Attempt caps and `cost_budget_usd`; `test_two_attempts_per_failure`, `test_three_attempts_per_pr`, `test_cost_budget` | Tested |
| P3.3 | Comment has failure class, log excerpt, main-fails, each attempt, best-guess cause | `handoff.render`; `Contents.test_has_every_required_part` | Tested |
| P3.3 | Outside the allowlist: suggested patch as a reviewable diff, never a one-click commit | `patch_decision`; rendered in a ```diff fence, never ```suggestion; log text and diffs that try to open a suggestion block are neutralized or withheld; `SuggestedPatch` tests | Tested |
| P3.3 | No suggested patch for protected paths | Any protected file, including a rename into one, withholds the whole patch; `test_protected_paths_never_get_a_patch`, `test_rename_into_protected_path_is_caught` | Tested |
| P3.3 | Handoff quality measured (target 80%) | `metrics.py`, `--check` exits 0/1/2; `handoff_events.py` builds the events; `Metric`, `HandoffEvents` tests | Tested with API-shaped fixtures; Needs repo for real PR history |

### Evidence collector

| Requirement | Where | Status |
| --- | --- | --- |
| Runs outside PR workflows, read-only, no PR code | `templates/failure-collector.yml`: `workflow_run`, `permissions: {}` then read-only per job, checks out the default branch only, `persist-credentials: false`, full-SHA pins; `github_read.py` refuses any method but GET and sends the token only to api.github.com | `WorkflowTemplate`, `ReadOnly` tests; passes `kit/scripts/check_action_pins.py`, `lint_agent_workflows.py` and actionlint 1.7.12; never run on GitHub |
| Jobs API: steps, conclusions, timings, runner loss, timeouts | `collector.jobs_api_codes`, `is_failed` | `JobsApiFacts` |
| Exit codes, including 137 | advisory `logs.exit_code` inside the failing step's window; a lookalike printed by the job nulls it | `test_spoofed_exit_code_line_makes_exit_code_unverified`, `test_06_infrastructure` |
| JUnit XML, SARIF, ruff, eslint, mypy, tsc, pytest, jest, vitest, npm, pip | `reports.py`, 12 formats | `RecordedToolOutput`, on output recorded from the real tools (`tests/fixtures/collector/recorded/RECORDED.md`) |
| Registry or auth failures | npm `E401`/`E403`/`ENEEDAUTH`, pip `auth-failed`, failing registry-login or cloud-credentials step | `test_04_misconfigured_secret` |
| PR file list, main's latest run | `pr_facts` (renames, added lines, truncation), `latest_main_run` (sorted by the collector) | `PrFacts`, `test_03_broken_main`, `test_13_test_outside_diff` |
| Structured sources only; log text feeds nothing but the excerpt and the hint | No collector path reads log text except the exit-code line and `log_excerpt` | `test_log_text_feeds_only_the_excerpt` |
| A PR can't forge a signal that unlocks the fix loop | Kind from config only; format/kind check; failing-step match; exit-code check; `report_trust`: only `trusted-harness` reports reach the fix loop | `MalformedAndForged`, incl. `test_pr_written_junit_claiming_lint_stays_a_test_failure`, `test_pr_job_reports_never_reach_the_fix_loop` |
| …or hide a gate violation | Gates from the Jobs API and check runs only; an impersonating App is itself a violation | `Gates` |
| Malformed or truncated input fails toward a person | Taint rule, size and entry limits, no DOCTYPE, zip limits, bad artifact reads as empty | `test_truncated_sarif_still_routes_by_trusted_kind`, `test_zip_limits`, `test_parsers_refuse_bad_input` |
| Classifier end to end on collected evidence, every row | `EndToEndEveryRow`: 18 rows, from snapshot to classification | Tested |
| Real service responses | Jobs API shapes, npm and PyPI answers, a flake_tracker-written quarantine list | `test_real_shapes.py`, fixtures in `recorded/` |
| Unreadable log | Reports still label the failure; `report_trust` becomes `untrusted` | `test_missing_log_keeps_the_label_but_not_the_fix_loop` |
| Registry lookup (row 9) | `registry.py`: name rules per ecosystem, URL-quoting, module map for Python, cache and cap, only `true` counts | `QuarantineAndRegistry` tests, against a fake mirror |
| Quarantine store (P2.4) | `quarantine.py` reads gates/test-quality's list with its expiry rules; keys match its `file::name` ids | `QuarantineAndRegistry`, including the real list file |

Mutation check: turning off any one of the trust demotion, the step match, the exit-code conflict rule, impersonation detection, the format/kind check, the taint rule, the no-failure check, the DOCTYPE refusal, the artifact run-id filter, the token host restriction, trust without an exit code, the npm name check, the Python same-name rule, the registry answer check, "only true counts" or quarantine expiry makes the tests fail.

## Design decisions to review

- **Gate identity.** A job is a gate if its kind is `gate` or its name is in `gate_checks`. Tool errors in a gate (exit 2) count as violations too, since only a code owner should look at those. That P2.9 pins those checks to their App is what makes the name trustworthy.
- **Workflow edits stop fixing.** If the PR changes `.github/workflows/` or `.github/actions/`, fix-loop routes become handoffs, because the job names that drive classification came from the PR. This is stricter than the table.
- **Fixing the PR's own tests.** Test files are protected paths, but the test-quality row says to fix the PR's own tests. For `test-quality-gate` only, files the PR added that match `test_file_patterns` may be edited. Existing tests, `conftest.py`, fixtures, snapshots and runner config stay protected.
- **Every stop is PR-wide** and sticks in `State.stopped`. The plan lists the rules without saying whether a stop applies per failure or per PR. PR-wide is the safer reading.
- **A sandbox verify that still fails is not pushed.** The loop records the attempt and tries again within the caps, using the new error for the stop rules. Evidence from inside the sandbox can only stop the loop or spend an attempt, never unlock one.
- **`stale-base` matches every job** when the branch is behind main, as row 2 says. On busy repos this will send most failures to a rebase first.
- **Row 13 before row 14.** A snapshot or integration test failing entirely outside the diff, while main passes, matches row 13 ("investigate once") under first-match-wins. Snapshots never get a patch, because they're protected paths.
- **Only trusted-harness reports reach the fix loop.** Anything written in a job where PR code runs can be forged, including the exit-code line. So `collector.reports` specs default to `source: "pr-job"`, and those reports route failures to people (with better labels than `unclassified`) but never into the fix loop. Until a repo has a trusted-harness job, the fix loop acts only on `test-quality-gate`. For tests even a trusted harness runs PR code, since the tests themselves are in the PR, so a trusted unit-test report is still weaker than a trusted lint report. Behind it are the sandbox reproduction, the stop rules and every gate on the push.
- **Snapshots in jest and vitest.** Their JSON gives a run-level snapshot mismatch count, not which test mismatched. When it's non-zero, every failed test in that report is treated as a snapshot test and goes to a person.
- **pip has no JSON errors.** `templates/pip_result.py` runs pip and matches fixed phrases in pip's own stderr. A PR's build backend can print the same phrases, so these codes are untrusted, but they only reach rerun, retry and handoff rows.
- **Conflict with P2.1.** `package.json` and `pyproject.toml` are protected (kit CODEOWNERS), so the missing-dependency row's suggested patch is withheld for them. `requirements.txt` and similar unprotected manifests get one. Decide whether manifests should leave the protected list for patches only.

## Install

Copy this folder to `.github/agent-kit/failure/` through a reviewed PR. `advisory/` must sit next to it: the handoff uses its redactor and withholds the log excerpt if it is missing. Then:

1. Copy `config/failure-config.example.json` to `config/failure-config.json` on main and fill in the placeholders below. Map every CI job name to its kind in `job_kinds`.
2. In each CI job listed in `collector.reports`, write the tool's machine-readable output and upload it with `actions/upload-artifact` under the configured artifact name, with `if: failure()`. For pip, run installs through `templates/pip_result.py`.
3. Copy `templates/failure-collector.yml` to `.github/workflows/` and list the CI workflows in it. It runs `cli collect` then `cli classify` on every failed run, from main's code with a read-only token, and uploads the evidence and classification. A second job dispatches `agent-fix-loop.yml` only when `cli dispatch-decision` says the run has an allowlisted `fix-loop` record. The P1.7 service can call `collector.build_evidence` on a `github_read.fetch_snapshot` instead.
4. Post the `failure-class` check run from `classifier.check_run_payload` with the service's checks-only token. Never make it a required check.
5. Copy `templates/agent-fix-loop.yml` to `.github/workflows/`. It loads state from `owxyz/gate-audit` (`durable_ledgers.py load-state`), runs `failurekit.loop_run` with the harness sandbox, `RuntimeSandbox`, Claude Code, and the real claims CLI, then saves state. Until a trusted-harness lint job exists, the allowlist is `test-quality-gate` only.
6. Post `cli handoff` output as a PR comment. Periodically run `cli handoff-events` over each PR with handoffs, append the events to the metric ledger, and run `metrics.py --check`.

## Placeholders

| Placeholder | Where | Replace with |
| --- | --- | --- |
| `REPLACE_WITH_CUSTOM_QUALITY_GATE_RULE_PREFIX/` | `custom_static_rule_prefixes` | Rule-ID prefixes of in-house quality gates, which go to their owner |
| `job_kinds` entries | config | The pilot repo's real job names |
| `cost_budget_usd: 5.0` | `fix_loop` | Proposed; the plan names a cost budget without a number |
| `unit_tests_fixable_p22_test_edit_rules_blocking: false` | `fix_loop` | Set to `true` only when P2.2's test-and-fixture-edits rules are `block` in `gates/tamper/rules.yml` |
| `claims_command: [".github/agent-kit/conflicts/bin/claims"]` | `fix_loop` | Set to the `conflicts/` CLI at its install path (R2.1). The caller supplies the store as `CLAIMS_STORE` and GitHub access as `GITHUB_TOKEN`, as in `conflicts/CONTRACT.md` |
| `RuntimeSandbox.job_commands` | caller | Per job: `reproduce`, optional `fix_mode`, and `verify` commands, each ending with the harness's report parser printing `FAILURE_EVIDENCE {...}` |
| `Agent` implementation | caller | The real agent CLI inside the sandbox; only a fake exists |
| `collector.reports` | config | Each job's report files, artifact name and the step that writes them, matching the repo's CI. CI jobs must upload them with `actions/upload-artifact` under that name, `if: failure()` |
| `source: "pr-job"` | each report spec | `trusted-harness` only for a job that runs main's harness and config and deletes PR-supplied reports |
| `agent_logins`, `handoff_bot_login`, `agent_trigger_patterns` | `collector` | The agents' and the failure bot's logins, and how people invoke the agent |
| `gate_app_ids` | `collector` | The App id each gate check is pinned to, from `gates/integrity/config/required-checks.json` |
| `infra_steps`, `env_steps`, `job_timeout_minutes` | `collector` | The repo's real step names and each job's `timeout-minutes` (a timed-out job is otherwise skipped as a manual cancel) |
| `step_kinds` | config | Step names of jobs mapped to `multi`, from main's workflow |
| `REPLACE_WITH_CI_WORKFLOW_NAMES` | `templates/failure-collector.yml` | The workflows to watch |
| `collector.registry.npm_url`, `pypi_url` | config | The internal mirror's URLs (empty means no lookups, so missing modules go to a person). Avoid public registries: a yes leads to a suggested patch, and a same-named public package can be a typosquat |
| `python_module_map`, `workspace_packages` | `collector.registry` | Import-name to package-name pairs the repo uses, and its own workspace packages |

## What needs a real repo or service

- **The collector against real GitHub.** On 2026-11-09, `cli collect`'s code path (`fetch_snapshot`, `build_evidence`, `classify_run`) ran read-only against a real failed `pull_request` run in one of the user's private repos, with the user's `gh` token, GET only: 16 requests, all 200 or the expected 302. Confirmed: the job-log redirect to blob storage (token sent to api.github.com only), 4 pages of PR files (327), the real runner exit-code line, check runs, compare, and choosing main's latest run. Its one failed job came out `unclassified`, as expected with placeholder config and no report artifacts. Not yet seen live: report artifacts and their zip redirect, a run past the 3,000-file limit, a lost runner, and a real `timeout-minutes` cancellation (handled by duration, below). The workflow template has never run.
- **What real jobs taught.** A manual or concurrency cancel shows its step as `completed`/`cancelled`, which the runner-lost rule correctly ignores (`test_real_shapes.py`). A job that hits `timeout-minutes` also ends `cancelled`; it now counts as a failure when its run time reaches `job_timeout_minutes`, so that map must mirror the workflow. Real repos also run lint, types and tests as steps of one job, so a job can be mapped to `multi` and `step_kinds` picks the kind from the failing step. For a stacked PR, `branch_behind_main` compares against the PR's base branch, which may not be main.
- **Exit codes depend on the log.** Without a readable log, reports are still used to label the failure, but the job can't reach the fix loop. If the job printed a lookalike exit line, its reports are dropped.
- **Registry and quarantine.** The lookup gave the right answers against the real registry.npmjs.org and pypi.org (left-pad, a scoped package, a missing name, `yaml` → PyYAML, `PIL` → Pillow), and those responses are recorded as fixtures. npm is asked for abbreviated metadata (2.3 MB instead of 11 MB for `@types/node`), and answers over 20 MB count as unknown. No internal mirror exists yet, so the config URLs stay empty and missing modules go to a person until they are set. A quarantine list written by `gates/test-quality/scripts/flake_tracker.py` itself (from fed-in measurements, since `measure` needs Docker) matches JUnit, pytest-json and jest reports, and stops matching after its expiry date. No quarantine entry from a real nightly scan exists yet.
- **Sandbox.** `RuntimeSandbox` has been tested only against a fake runner script. Reproducing a real job in `runtime/`'s container needs Docker, a pinned agent image and the repo's commands.
- **Claims.** Since R2.1 the fix-loop tests run the real `conflicts/bin/claims` over a real store, written by its own `claim` command, with a GitHub fixture. No fake copy of the contract is left. Not yet run against the git-ref store or live GitHub.
- **GitHub.** Nothing here posts. Check-run labels, PR comments, pushes and the metric's events all need a real App and repo. Whether GitHub renders the nested-fence escaping exactly as intended hasn't been checked in a live comment.
- **Real models.** None were called. The fake agent shows the loop's control flow, not fix quality, and the hint path was tested with hostile fake hints only.
- **Second reviewer.** Proofs that need a second GitHub account stay pending, as for the other folders.

## Run the tests

Standard library only, so no virtual environment is needed. If you make one, keep it outside the project.

```bash
cd failure/tests && python3 -m unittest test_classifier test_injection test_fixloop test_handoff test_paths_cli test_collector test_collector_io test_real_shapes test_g32
```

They read `kit/templates/CODEOWNERS`, `gates/tamper/rules.yml` and `advisory/` (the redactor, log and signal helpers) from this repository, and write only to temporary directories. The collector's fixtures are in `tests/fixtures/collector/`: `recorded/` is real tool output (see `RECORDED.md`), `handwritten/` and `forged/` are written by hand, and the GitHub API objects come from `tests/apifix.py`.
