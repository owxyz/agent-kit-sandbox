# Work claims contract (P3.6)

This is the interface other folders use to read work claims. `failure/` uses `claims check`. `limits/` reads only a config flag today; see [How limits/ reads claims](#how-limits-reads-claims).

## `claims check`

```
conflicts/bin/claims [--store SPEC] [--github-fixture FILE] [--config FILE] \
    check --repo OWNER/NAME --pr N [--branch HEAD_BRANCH] --paths PATH [PATH ...] [--offline]
```

| Exit | Meaning |
| --- | --- |
| `0` | Every path is covered by an active claim attached to PR `N`, or, with `--branch`, made for that branch and not attached to any PR yet |
| `1` | At least one path isn't covered: no claim, a claim held for another PR, or a claim that has cleared |
| `2` | Couldn't decide: no store, a corrupt store, bad config, a bad path, or GitHub couldn't answer |

**Tool errors win.** If anything goes wrong, the result is `2`, never `0`. A consumer must treat `2` as "don't proceed", not as "unclaimed".

**Read-only.** `check` never writes the store. It clears merged, closed and idle claims in a copy before deciding, so a claim that has cleared answers `1` even before `sweep` runs.

**`--branch` (optional, added 2026-11-10).** This is the PR's head branch. Pass it only when the PR's head is in the same repo as its base; a fork can use any branch name, so never pass it for a fork. It covers the first run of the check, which fires as the PR opens and before the runtime can `attach` the claim to the PR number. Once a claim is attached to a PR, it matches that PR only. Each active claim has at most one branch, and each branch at most one active claim. Callers that leave it out get the same answers as before.

**Paths.** These are repo-relative files, or directories ending in `/`. A claimed directory covers everything under it. Leading `./` is stripped. Absolute paths and `..` exit `2`.

**Idle.** A claim is idle once `claims.idle_days` (3) days pass with no activity. Activity is the later of the claim's last `claim`, `extend`, `attach` or `touch`, and the PR's `updated_at` from GitHub. With `--offline`, only the claim's own activity counts and GitHub isn't called. That can only make the answer stricter.

**Output.** One JSON object on stdout:

```json
{"command": "check", "exit": 1, "repo": "o/r", "pr": 9, "claimed": false,
 "unclaimed": ["README.md"], "claimed_paths": ["src/"], "claims": ["<id>"], "matched_by_branch": [],
 "refused": "paths not claimed by this PR"}
```

On exit `2` the object is `{"command": "check", "exit": 2, "error": "..."}`. A single line also goes to stderr: `CLAIMS_DECISION {"command": ..., "exit": ..., "why": ...}`.

## Inputs

| Input | Flag | Environment |
| --- | --- | --- |
| Store | `--store` | `CLAIMS_STORE`. Either a JSON file path, or `git:<remote>#<ref>` (a ref holding `claims.json`, updated by compare-and-swap push) |
| GitHub | none | `GITHUB_TOKEN`, with optional `GITHUB_API_URL`. Read-only: it lists PRs, files and reviews |
| GitHub fixture | `--github-fixture` | `CLAIMS_GITHUB_FIXTURE`. A JSON file used instead of the API, for tests and dry runs |
| Config | `--config` | `CONFLICTS_CONFIG`. Defaults to `conflicts/config/conflicts.json` |
| Clock | `--now` | `CONFLICTS_NOW`. ISO time with a zone, for tests |

## Store format

```json
{"version": 1, "claims": [
  {"id": "hex", "repo": "o/r", "issue": "41", "agent": "agent-a", "pr": 9, "branch": "agent/issue-41",
   "paths": ["src/items.py", "tests/"], "plan_sha256": "hex", "status": "active",
   "created_at": "...Z", "last_activity": "...Z",
   "cleared_at": null, "cleared_reason": null, "next_action": null,
   "history": [{"at": "...Z", "event": "claimed", "paths": ["..."]}]}]}
```

`status` is `active` or `cleared`. `cleared_reason` is `pr-merged`, `pr-closed`, `idle`, or `released: <why>`. An idle claim gets `next_action: "re-implement on latest main or close the PR"`. Readers must ignore fields they don't know. Writers keep `version: 1` until the shape changes in a way that breaks readers.

## Other commands

These belong to the agent runtime and checks, not to consumers:

| Command | Exit 1 means |
| --- | --- |
| `claim --repo --issue --agent --plan FILE [--pr] --repo-dir` | A path is held by another claim, is in an open human PR (wait, or ask the named author), is in an unclaimed agent PR, or is a hotspot while another claim holds a hotspot in the same group |
| `extend --repo --issue --paths ... --repo-dir` | A new path isn't free. Flag a human |
| `attach --pr`, `touch`, `release --reason` | Not used |
| `sweep --repo` | Not used. It clears claims and reports what it cleared |
| `status --repo [--offline]` | Not used. Prints `active_claims`, `agents` and `claims` |
| `size --base --head` | Over the soft limit. Split the PR |
| `churn --base --head (--claimed ... \| --repo --pr)` | Blocking churn: an unclaimed file, a whitespace-only hunk, an import reorder, or a rename |
| `blame-ignore [--rev]` | `.git-blame-ignore-revs` is missing, or lists a commit that changes more than formatting |
| `hotspots`, `schedule --tasks FILE [--split]` | Not used |

The plan file for `claim` is `{"issue": "41", "summary": "...", "paths": [...]}`. Without a summary and paths the claim is refused (exit 2). That's how "claims are recorded after planning" is enforced.

## How limits/ reads claims

`limits/` decides its concurrency cap in `limits/scripts/check_limits.py`, in `effective_cap`. It reads no claims data. It reads one flag, `concurrency.work_claims_enabled` in `limits/config/limits.json`, and the cap stays at 1 while that flag is `false`. With the flag `true`, the cap rises to `raised_max_jobs` only while `metrics/`'s cross-agent conflict rate stays under target, with enough fresh samples. `limits/` has no reason to read individual claims: claims make overlapping work wait, and the conflict rate measures whether that works.

Before anyone sets `work_claims_enabled: true` through a reviewed PR, all of these must hold on that repo:

1. The agent runtime runs `claims claim` after planning and before editing, and stops on exit 1 or 2.
2. `work-claims` (`workflows/work-claims.yml`) is a required check, so an agent PR with unclaimed files can't merge.
3. The store ref (`agent-claims`) can be pushed only by the agent runtime's App, through a ruleset.
4. `claims status --repo R` shows the claims you expect.

If `limits/` ever wants to check claims directly (for example, to admit a second run only when claims exist for every active run), it should call `claims status --repo R --offline` and read `active_claims` and `agents`. Exit `2` means keep the cap at 1. Nothing calls it that way today, and `limits/` hasn't been changed.
