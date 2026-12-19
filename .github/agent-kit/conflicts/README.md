# Work claims, conflict guardrails and the conflict resolution policy

This folder covers tickets **P3.6** (work claims), **P3.8** (conflict guardrails) and **P3.7** (conflict resolution policy), built in that order. Everything here is tested locally against real throwaway git repos in the system temp directory, with GitHub replaced by a JSON fixture. The templates, the git-ref store and the REST reader were then proven on a throwaway private repo; see [What needs a real repo](#what-needs-a-real-repo). **Nothing is installed on any real repo, and no other folder was changed.** The shared claims interface is in [CONTRACT.md](CONTRACT.md).

It needs Python 3.9+ and git 2.38+ (`merge-tree --write-tree`, `--since-as-filter`). It has no third-party dependencies. Tests use stdlib `unittest`:

```bash
cd conflicts/tests && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest
```

## What's here

| Path | Purpose |
| --- | --- |
| `bin/claims`, `scripts/claims.py` | P3.6 CLI: `claim`, `extend`, `attach`, `touch`, `release`, `sweep`, `check`, `status`, `size`, `churn`, `blame-ignore`, `hotspots`, `schedule` |
| `scripts/claims_store.py` | Claims store: a locked JSON file, or a git ref updated by compare-and-swap push |
| `scripts/ghsource.py` | Read-only GitHub PR source (REST or a JSON fixture) |
| `scripts/churn.py`, `scripts/imports.py` | Soft size limit, churn diff check, the format-once check, and import-line detection |
| `scripts/schedule.py` | Hotspots and non-overlapping task waves |
| `bin/conflicts`, `scripts/conflicts.py` | P3.7 and P3.8 CLI |
| `scripts/guardrails.py` | P3.8: conflicted-file detection, survival and evil-line check, labels, both-sides report, force-push check |
| `scripts/policy.py` | P3.7 classifier: the seven rules, in order |
| `scripts/linecheck.py`, `scripts/_trace/sitecustomize.py` | P3.7: resolved lines must run under a test and survive no one-token mutant |
| `scripts/checks.py` | P3.7: both sides' tests, redo check, range-diff after approval, regenerate |
| `scripts/audit.py` | P3.7 audit log: record, monthly sample, verdicts, and correctness report |
| `config/conflicts.json` | All settings |
| `scripts/vuln_check.py` | P3.7 rule 1: after a lockfile is regenerated, runs `deps/`'s P3.5 scanner (`dep_diff.py`, then `vuln_gate.py`) against main |
| `workflows/work-claims.yml`, `workflows/conflict-guardrails.yml`, `workflows/conflict-policy.yml` | Templates for the three required checks. Not installed on any real repo |
| `scripts/agent_steps.py` | The runtime's side: `start` (claim, branch, pre-push hook), `attach`, `resolve` (policy, checks, audit) |
| `scripts/install_mergiraf.sh` | Installs mergiraf 0.20.0 on Linux x86_64, pinned by SHA-256 |
| `proof/agent-standin.yml`, `proof/proof-tests.yml` | Proof-only workflows used on the throwaway repo: a stand-in agent, and this test suite running on a runner with mergiraf installed |
| `CONTRACT.md` | `claims check` contract, store format, and how `limits/` reads claims |
| `RUNTIME.md` | What the agent runtime calls, in order, and what it must provide |

Exit codes match the other gates: 0 pass, 1 block or goes to a human, 2 couldn't decide. A tool error wins. Every command prints JSON on stdout and a `CLAIMS_DECISION` or `CONFLICTS_DECISION` line on stderr.

## Acceptance criteria

**Status:** *Built* means implemented and covered by tests here. *Needs repo* means it can only be proven on GitHub. *Process* means a person has to do it.

### P3.6 Work claims

| Criterion | Where | Status |
| --- | --- | --- |
| Claims are recorded after planning | `claims claim --plan` refuses a plan with no summary or paths, and records the plan's SHA-256. `tests/test_claims.py` `Claiming` | Built. Wiring it into the agent runtime is Needs repo |
| Claims can be extended to free paths | `claims extend` adds only free paths and otherwise says to flag a human. `test_extend_to_free_paths_only` | Built |
| Claims check for open human PRs first | `blockers()` reads open PRs. A human PR on the paths refuses the claim and names its author ("wait, or ask @x"). An agent PR with no claim also blocks. `test_open_human_pr_blocks_and_names_author` | Built against a fixture. The REST reader is Needs repo |
| A second agent can't start overlapping work until the claim clears | `held-by-agent` blocker. Concurrent claimers on both stores: `Stores` | Built |
| Claims expire on merge or close | `sweep()`, also applied inside `check`. `Expiry` | Built |
| Claims expire after 3 idle days, then redo on latest main or close | `claims.idle_days: 3`. An idle claim gets `next_action`. `test_idle_three_days_clears_with_redo_advice` | Built. The redo itself is the agent's job |
| Soft PR size limit (about 400 changed lines, generated files excluded) is enforced before review | `claims size`: lockfiles, generated globs and `linguist-generated` don't count. `tests/test_churn.py` `Size`. `work-claims.yml` runs it on every agent PR | Built. Making it required is Needs repo |
| Churn diff check flags whitespace-only and import-only hunks and unclaimed files | `claims churn`: `whitespace-only`, `import-reorder`, `import-only` (shown, not blocking), `unclaimed-file`, `rename` (allowed with `refactor-only`). `Churn` | Built |
| Repo formatted once, commit in `.git-blame-ignore-revs` | `claims blame-ignore` checks that the file exists and that each listed commit changes formatting only. `FormatOnce` | Built check. Formatting each repo once is Process |
| Formatters run only on changed lines | None. The formatter setup is per repo | Process. The churn check catches the result |
| Agents run one at a time on frequently changed files | `hotspots()`: files with at least `hotspot_min_commits` commits in `hotspot_days`. A claim is refused while another claim holds a hotspot in the same group. `claims schedule` splits tasks into non-overlapping waves, and `--split` moves shared files to a task that runs first. `Hotspots` | Built. Thresholds are proposed |
| `claims check` CLI for `failure/` | `CONTRACT.md`. `CheckContract` covers exits 0, 1 and 2, read-only behaviour, and offline mode | Built |
| How `limits/` reads claims to raise its cap | `CONTRACT.md#how-limits-reads-claims`. `limits/` itself is unchanged | Documented |

### P3.8 Conflict guardrails

| Criterion | Where | Status |
| --- | --- | --- |
| Agent-resolved conflicts are labelled | `conflicts scan`: re-merges each merge's parents with `git merge-tree` to find conflicted files. An agent-authored merge with conflicts gets `agent-resolved-conflict`, plus `conflict:needs-human` if it fails survival. `--agent-resolved` covers rebases. `tests/test_guardrails.py` `LabelsAndView` | Built. Applying the label is the template's label job, Needs repo |
| Shown against both sides | `both_sides_report()`: per conflicted file, a diff of the resolution against the PR branch and against main, plus the survival summary. The template posts it as a comment and step summary | Built. Posting is Needs repo |
| Force-pushes over commits a human added are blocked | `conflicts forcepush`: commits that leave the branch, by author, with a note on whether the content survived. `conflicts pre-push` is a git pre-push hook for the agent sandbox, which refuses the push before it happens: `test_pre_push_hook_refuses_a_real_force_push` pushes to a real bare remote. The workflow step fails the check after the fact | Built. Installing the hook in the sandbox, and the check, are Needs repo |
| Every hunk from each side survived, unless deliberately removed | `survival()`: each side's `-U0` hunks against the base. Added lines must appear together and in order in the result, and removed lines must not come back. A deliberate drop is declared in `--allow-drops` with a reason, and an unused declaration fails. `Survival` | Built |
| Lines found in neither parent are flagged | `new_in_result()`: lines the diff marks new against both parents. Text in neither parent's version of the file is `evil` and blocks. Text that exists elsewhere in a parent is `moved` and is only shown | Built |
| No model | Pure git and Python | Built |

### P3.7 Conflict resolution policy

Rules run in this order for each conflicted file, and the first match decides. Each file's `trace` lists every rule it was checked against, and `test_redo_on_latest_main` checks the full order.

| # | Rule | Where | Status |
| --- | --- | --- | --- |
| 1 | Generated files: take main's version and regenerate. Snapshots: take main's, rerun, hand off any mismatch | `policy.classify_file` and `conflicts regenerate`, which runs `policy.regenerate[file]` and then the vulnerability check for lockfiles. `Generated`, `Regenerate`, `RegenerateRunsP35` | Built. Regenerate commands are per-repo examples. The vulnerability check is `deps/`'s P3.5 scanner, tested with real osv-scanner 2.7.1 on recorded data |
| 2 | Human-only: human lines on main in the last 14 days (`git blame`), any human commit on the PR branch, high-risk paths (config file), code-owned paths (CODEOWNERS on main), protected paths (P2.1 list) | `HumanOnly` | Built. The high-risk list is `review/high-risk-paths.json` (P4.1) |
| 3 | Dependency manifests: different packages added on both sides is trivial, with a mechanical union for `requirements*.txt` and `package.json`. The same package changed on both sides goes to a human. Then regenerate the lockfile and run the vulnerability check | `Manifests` | Built |
| 4 | Binary files go to a human. JSON and YAML go on to the syntax-aware merge | `BinaryAndSyntax` | Built |
| 5 | Syntax-aware merge with mergiraf, when installed. A clean merge is taken and full CI still runs; otherwise the next rule applies. A clean merge is still sent to a human when the conflicting region is order-sensitive (plan P3.7 states this since R2.5), because real mergiraf merged `MISSING = 1` and `DENIED = 1` into one enum with a duplicate code | `syntax_merge()`. `RealMergiraf` runs mergiraf 0.20.0 on JSON key additions, Python methods added on both sides, YAML, a same-line conflict it leaves in place, and the numbered enum. `FakeMergiraf` keeps the wiring covered where it isn't installed | Built and tested against real mergiraf 0.20.0 (Homebrew). Installing it in the runner image is Needs repo |
| 6 | Trivial: import-only regions, or regions where both sides only add lines, except where order matters (order-sensitive paths, `MIDDLEWARE`/plugins/migrations, enum values with numeric codes), which go to a human. The classifier outputs a mechanical resolution and `resolved_lines` | `Trivial` | Built |
| 6a | At least one test executes the resolved lines, and every one-token mutant there is killed, or the conflict goes to a human | `conflicts verify-lines`: Python is traced with `sys.settrace` at statement level, like coverage.py. JavaScript and TypeScript run by Node use Node's built-in V8 block coverage (`NODE_V8_COVERAGE`, no install). TypeScript works when Node's own type stripping runs it, which keeps offsets. Other languages need `policy.coverage_command`, or the conflict goes to a human. Mutants: operator, boolean, number, string and import-name swaps, checked to compile (`compile()` for Python, `node --check` for JS/TS). `VerifyLines`, `VerifyNode`, `test_js_trivial_conflict` | Built for Python, JS and Node-run TS. Other languages are a placeholder |
| 7 | Structural: redo on latest main. Goes to a human if main deleted the file or the code the PR changes, if main moved that code, if the PR is over the size limit (split or human), or after one redo (`max_redo_attempts`, counted from the audit log) | `Structural`. `conflicts redo-check` checks the redo is on latest main, doesn't conflict again, and passes the original PR's new tests | Built. The redo itself is the agent's job |
| 8 | Both sides' tests: main's tests added since the branch point and the PR's own new tests pass on the result, each restored from its own side so a resolution can't weaken them | `conflicts both-sides`. `BothSidesAndRedo` | Built |
| 9 | Timing: after approval, a redo voids the review, and the reviewer gets `git range-diff` | `conflicts range-diff`, which reads approval from GitHub or a flag. `test_range_diff_after_approval` | Built. Dismissing the review and posting are Needs repo |
| 10 | Audit: log every agent resolution, sample one month for human audit, and score correct or not by tests and human judgment, never by text similarity | `conflicts audit record/sample/judge/report`. Similarity-like fields are refused. The report gives the share judged correct, by conflict type, for the autonomy register (P0.13). `Audit` | Built. The monthly audit and register updates are Process |
| — | High-risk path list agreed before this ships, ahead of P4.1 | `review/high-risk-paths.json`, read directly (R1.6) | Built. P4.1 owns the list; this folder keeps no copy |

`tests/test_end_to_end.py` runs one PR through the whole path: claim, check, a real conflict, classify, apply the proposal, verify-lines, both-sides, survival, scan, then audit. The other test in that file shows both-sides catching a "trivial" resolution that breaks main's test.

## Placeholders and proposed values

| Item | Where | Status |
| --- | --- | --- |
| High-risk paths | `paths.high_risk_file`, `high_risk_file_root` | Set: `review/high-risk-paths.json`, resolved from the root of the git work tree that holds the config, so it's the same file here and on an installed repo, where `review/` sits at the root. It's matched with `review/risktier/globs.py`'s semantics, which differ from this folder's other globs: a name also covers what's below it, and `[...]` classes work. `tests/test_high_risk.py` fails if the two matchers disagree on any pattern in the list. A missing or empty list is exit 2, never no paths |
| `identities.agent_logins`, `agent_emails` | `config/conflicts.json` | Set for owxyz (R1.8): `owxyz-coding-agent[bot]` with its bot-user email, and Cursor's `cursoragent` and `cursoragent@cursor.com`, which don't end in `[bot]` and so count only because they're listed. Claude Code on the web commits as the maintainer, so it's marked by its `agent:` label and co-author trailer, never by identity. Add any new agent here when it's registered. `tests/test_identities.py` checks the list |
| `policy.vulnerability_check` | Config | Set to `scripts/vuln_check.py` at its installed path. It needs `deps/` installed beside `conflicts/` under `.github/agent-kit/`, and `osv-scanner` on the path (pin it as `deps/config/deps-policy.json` does). A block, a tool error or an empty setting hands the conflict off. It runs in the agent's checkout, so it guards the agent's own step. The required `dependency-check` gate still runs on the PR |
| `policy.regenerate` | Config | Example commands for npm, poetry and uv. Set per repo |
| `policy.test_command`, `test_files_command`, `test_file_patterns`, `coverage_command` | Config | Python `unittest` defaults. Set per repo. `node_coverage: true` covers JS/TS when `node` is on the path. `coverage_command` is null, so resolved lines in other languages go to a human |
| `idle_days: 3`, `soft_limit_lines: 400`, `recent_human_days: 14` | Config | Proposed in the plan |
| `hotspot_days: 90`, `hotspot_min_commits: 10`, `hotspot_group_depth: 1`, `max_redo_attempts: 1`, `audit_sample_size: 10` | Config | Our numbers. Tune them from pilots |
| Order-sensitive patterns, protected and generated globs | Config | Starting lists. Protected paths follow P2.1's list |
| Store ref `agent-claims`, labels `agent-resolved-conflict` and `conflict:needs-human`, label `refactor-only` | Templates and config | Proposed names |

No action SHA is new or invented. The templates reuse `kit/`'s `actions/checkout` pin and `gates/`'s `upload-artifact` and `download-artifact` pins.

## What needs a real repo

**Proven on the throwaway private repo `owxyz/conflicts-proof-20261109`, 2026-11-10.** That repo was deleted on 2026-11-11, so its PRs and workflow runs are gone; this section is now the record of what it showed. The repo had `conflicts/` installed at `.github/agent-kit/conflicts/` and both templates in `.github/workflows/`. Agent commits used a `proof-agent[bot]` identity and were pushed by the maintainer's account. PRs were marked as agent PRs with an `agent:proof` label.

| Scenario | Result |
| --- | --- |
| `claim` over HTTPS to the `agent-claims` ref, using the real REST API for open PRs | Exit 0. The claim is on the ref |
| Three agents race to claim the same path over HTTPS | One wins. The other two get `held-by-agent` after compare-and-swap retries |
| `work-claims`, PR with only claimed files | Pass: `check` 0, `size` 0, `churn` 0, reading the store and PR state with the workflow's read-only token |
| `work-claims`, PR adding an unclaimed `docs/x.md` | Fail: `check` 1, naming `docs/x.md`. `xargs` turns the exit into 123, and the job still fails |
| `conflict-guardrails`, agent merge of main with a real conflict, resolved correctly | Pass. Label `agent-resolved-conflict` and a comment showing the resolution against both sides |
| The same with main's `'m'` dropped | Fail: `scan` 1. Labels `agent-resolved-conflict` and `conflict:needs-human`. The comment names the dropped line |
| Human commit pushed to an agent PR, then force-pushed away | Fail: `forcepush` 1 with the human SHA. GitHub still served the old tip for fetching by SHA |
| Plain push, and an agent force-pushing an amend of its own commit | Pass (`forced: false`, then `forced: true` with no human commits lost) |

**The proof found one template bug, now fixed.** With `persist-credentials: false`, fetching `refs/pull/N/head` failed on a private repo ("could not read Username"). Both templates now pass the job's read-only token to git for those fetches only. The fix was proven by the reruns above.

**Second round on the same repo, 2026-11-10.**

| Scenario | Result |
| --- | --- |
| This test suite on a GitHub-hosted runner, with mergiraf installed by `install_mergiraf.sh` (Python 3.12, git 2.56, Node 22.23) | 141 tests, OK. 2 skipped, both project-tree doc checks. All 7 `RealMergiraf` and 6 `VerifyNode` cases ran |
| Stand-in agent `start` while PRs 1, 3 and 4 were open | Refused in Actions. PR 1's claim and two open human PRs (no `agent:` label) held `src/items.py`, and the JSON says to ask the author |
| Stand-in agent `start` after those PRs closed and `sweep` cleared PR 1's claim (`pr-closed`) | Claimed, cut the branch, installed the hook, pushed through it |
| Stand-in agent `resolve` on a real conflict with main | Route `trivial`. `verify_lines`, `both_sides` and `survival` all passed, the audit entry was written, and the push went through the hook |
| That PR's checks | `work-claims`, `conflict-guardrails` (labelled and commented) and `conflict-policy` all passed. Merged |
| `sweep` after the merge | The claim cleared as `pr-merged`, read from the real API |
| `conflict-policy` on agent PRs conflicting with main | JSON keys: `syntax-merged` by mergiraf 0.20.0 on the runner, so it passed. Binary file: `human`, so it failed |
| Reopening the PR whose branch had a force-push over a human commit | Failed: the check reads every force-push from the activity API |

**The proof found three template problems, all fixed:**

1. **Private-repo fetch.** With `persist-credentials: false`, fetching `refs/pull/N/head` fails on a private repo. All templates now pass the job's read-only token to git for those fetches only.
2. **A masked force-push.** The force-push check ran only on `synchronize`, so any later run (a label, a reopen) passed and replaced the failing result. The check now runs on every event over every force-push on the head branch, read from GitHub's repository activity API. Fork PRs fail closed (exit 2).
3. **An older result winning.** An `opened` run that fired before the agent label was added passed as "not an agent PR". If it finished after the labelled run, it could become the latest result. All three templates now use a per-PR `concurrency` group with `cancel-in-progress`. `work-claims` and `conflict-policy` always run and pass quickly on human PRs, instead of being skipped, which P2.9 counts as blocking.

**What the proof showed about the runtime:** pushes and PRs made with `GITHUB_TOKEN` don't trigger the checks, and this org doesn't let `GITHUB_TOKEN` open PRs at all. The stand-in's PR was opened locally, and its checks were triggered by toggling the label. The real runtime needs an App token ([RUNTIME.md](RUNTIME.md)); that is proven below. Since ruleset `26927567`, the stand-in's own claim writes with `GITHUB_TOKEN` are refused, as intended.

**Required checks, after `owxyz` moved to GitHub Team, 2026-11-10.** Ruleset `26923413` on the default branch requires `work-claims`, `conflict-guardrails` and `conflict-policy`, each pinned to the GitHub Actions app (`integration_id` 15368). It has no bypass actors (`current_user_can_bypass: never`) and blocks non-fast-forward pushes.

| Scenario | Result |
| --- | --- |
| Direct push to `main` | Refused: GH013, "3 of 3 required status checks are expected" |
| Agent PR with an unclaimed file, no conflict | `work-claims` fail, the other two pass. Merge refused |
| Agent PR whose files are all claimed | All three pass. Merged, and `sweep` cleared the claim as `pr-merged` |
| Human PR (no agent label) | All three pass quickly ("not an agent PR"). Merged |
| Agent PR failing `conflict-policy` (binary conflict) | Merge refused |

An admin `--admin` merge wasn't attempted; the ruleset's settings show no one can bypass it.

**Install note:** create the labels `agent-resolved-conflict` and `conflict:needs-human` first.

**App token, 2026-11-10.** The App `owxyz-conflicts-proof` (ID 5694062) is installed on the proof repo only, with Contents and Pull requests set to read and write. Ruleset `26927567` on `refs/heads/agent-claims` blocks update, deletion and non-fast-forward pushes. Its only bypass actor is that App.

| Scenario | Result |
| --- | --- |
| `claims claim` with the repo admin's user token | Refused: GH013 "Cannot update this protected ref". Exit 2 with "claims store refused the write". Before this run, the store retried it as a lost race and said "contended after 5 attempts". It now retries only on `stale info` and similar lease failures. `tests/test_claims.py` `test_git_ref_store_refused_write_is_an_error_not_a_race` |
| `claims claim` with the App's installation token | Claim written (commit `36f7c6a` on `agent-claims`) |
| Branch pushed and PR 11 opened with the App token, commit author `owxyz-conflicts-proof[bot]` | All three checks started on their own, with no label. Counted as an agent PR from the `[bot]` login |
| `work-claims` on that first run | Failed: the PR opened before `attach` tied the claim to PR 11. After `attach` (an App-token write), a re-run passed and the PR went `CLEAN`. See [RUNTIME.md](RUNTIME.md#2-after-opening-the-pr-attach) |
| Fix for that, merged to the proof repo's `main` through human PR 12 (required checks passed, normal merge) | Claims record their branch, and `claims check` and `churn` take `--branch` for same-repo PRs. The App then claimed issue 41 with `--branch agent/issue-41` and opened PR 13 without calling `attach`. `work-claims` passed on its first attempt, matching the claim by branch, and the PR went `CLEAN`. `proof-tests` on the new `main` passed (146 tests) |

**Still unproven:**
- **Turning on `limits/`'s `work_claims_enabled`.** The required checks are now proven on the proof repo, but the flag is `limits/`'s to set, on a real repo, through a reviewed PR ([CONTRACT.md](CONTRACT.md#how-limits-reads-claims)).
- **Reviews.** Approval-aware paths (`range-diff` after approval, dismissing the approval, `RestSource`'s approval reading) need a second account, which is parked.
- **Runtime wiring in `runtime/` itself.** The steps are proven through the stand-in. `runtime/` and `kit/` haven't changed.
- **Old tips.** GitHub may prune a force-pushed-away tip eventually. The step then exits 2.
- **A durable audit log.** It's an artifact in the stand-in.

## Known limits

- **Claims can't catch semantic conflicts.** Changes that merge cleanly but break together are caught only by the merge queue's tests (P4.4).
- **Survival is line-based.** It matches exact lines. A side's hunk that a correct resolution legitimately reshapes (for example, both sides editing the same line) shows as dropped, and needs a declared drop with a reason. That's deliberate: the reviewer sees it. Removal checks count whole blocks, so a removed block that also exists elsewhere in the file can hide a reinstated copy.
- **Merges with more than one merge base** exit 2 in the survival check.
- **Import detection** covers Python, JS/TS, Go, Java/Kotlin/Scala, C#, Rust and C/C++. Other languages have no import-only hunks.
- **The force-push check can't block a push that already happened on GitHub.** It only fails the check, on every later run of the PR. It can't see force-pushes to a fork's branch. Prevention is the pre-push hook in the agent sandbox, plus a ruleset that blocks force-pushes from anything but the agent runtime.
- **Recent human work on main** is judged by blame on main's changed lines near the PR's hunks. Deleted lines can't be blamed, so any human commit to that file in the window counts.
- **The `sitecustomize` tracer** shadows a repo's own `sitecustomize.py` during `verify-lines`. Runs that use `python -I` aren't traced, so the conflict goes to a human.
- **Mutants for languages other than Python, JS and TS** aren't checked to compile, so a syntax error counts as killed.
- **V8 coverage offsets** are UTF-16 code units, so a line after non-BMP characters (such as emoji) in a JS/TS file can map to the wrong line.
- **mergiraf's review cache**: each merge it solves writes a review entry under mergiraf's own cache directory, outside the repo.
