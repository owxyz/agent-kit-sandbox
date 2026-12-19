# Wiring conflicts/ into the agent runtime

G1.2: the runner, not the agent, calls these steps. The agent writes `plan.json` and stops. The runner claims on the host with the App token held outside the container, then a second invocation implements. `start`'s claim write stays on the host; the work-branch checkout and pre-push hook run in the container. Each step prints one JSON object and exits 0 (go on), 1 (stop, and flag a human with the JSON), or 2 (stop: couldn't decide).

The stand-in agent in `proof/agent-standin.yml` ran these steps on the throwaway repo (see the README's live-proof table). `tests/test_agent_steps.py` covers them locally.

## 1. After planning, before editing: `start`

```bash
python3 conflicts/scripts/agent_steps.py --store "$CLAIMS_STORE" start \
  --repo OWNER/NAME --issue 41 --agent agent-a --plan plan.json --branch agent/issue-41 --base origin/main
```

- `plan.json` is `{"issue": "41", "summary": "...", "paths": [...]}`, written from the agent's plan. The claim names exactly these paths.
- Exit 1 means the paths are held by another claim, are in an open human PR, are in an unclaimed agent PR, or are a hotspot that's busy. The agent must not edit. The JSON names the PR author to ask, if there is one.
- On success it cuts the branch from latest base and installs the `pre-push` hook. From then on, any push that would drop a commit a human added is refused before it leaves the sandbox.

## 2. After opening the PR: `attach`

```bash
python3 conflicts/scripts/agent_steps.py --store "$CLAIMS_STORE" attach --repo OWNER/NAME --issue 41 --pr 57
```

`start` records the branch on the claim, so `work-claims` doesn't have to wait for `attach`. Its first run fires as the PR opens, and it finds the claim by the PR's head branch. That's for same-repo PRs only; the workflow passes `--branch` only then. This was seen on the proof repo: PR 11 failed with "paths not claimed by this PR" before this change. PR 13 passed on its first run after it (`matched_by_branch`). Still call `attach` straight after opening the PR. Expiry on merge or close, and `limits/`, go by the PR number.

If the work needs more paths, the agent calls `claims extend`. Exit 1 means flag a human. On each push the runtime calls `claims touch`, so an active claim doesn't go idle after 3 days.

## 3. When the PR conflicts with base: `resolve`

```bash
python3 conflicts/scripts/agent_steps.py resolve --repo OWNER/NAME --pr 57 --base origin/main \
  --audit-log audit.jsonl --agent-name "$APP_BOT_NAME" --agent-email "$APP_BOT_EMAIL"
git push origin agent/issue-41   # through the pre-push hook
```

`resolve` runs `classify`. It acts only if every conflicted file routes to `trivial` or `syntax-merged`. It then:

1. applies the mechanical resolution and commits it as the agent;
2. runs `verify-lines` on the trivially resolved lines;
3. runs `both-sides`;
4. runs `survival`;
5. appends to the audit log.

If any check fails, it resets the branch to where it was and exits 1. The PR is left untouched and goes to a human. Routes `regenerate`, `take-main-rerun`, `redo`, `split-or-human` and `human` are never acted on here:

- `regenerate` needs the repo's own commands, through `conflicts regenerate`.
- `redo` is the agent re-implementing on latest main, then `conflicts redo-check`. If that redo was after approval, it also needs `conflicts range-diff`.

This step runs PR code (the tests), so it belongs in the sandbox, never in a `pull_request_target` job.

## What the runtime must provide

| Need | Why |
| --- | --- |
| **An App installation token for the push and the PR** | Pushes and PRs made with `GITHUB_TOKEN` don't trigger other workflows, so `work-claims`, `conflict-guardrails` and `conflict-policy` wouldn't run. The proof org also doesn't allow `GITHUB_TOKEN` to open PRs. Both were seen on the proof repo. With the App's token, all three ran on their own (PR 11). Permissions: Contents and Pull requests read and write |
| **Write access to the `agent-claims` ref, for that App only** | It's the claims store. A ruleset with update and deletion rules on `refs/heads/agent-claims` and the App as its only bypass actor does this (ruleset `26927567` on the proof repo). A user token, even an admin's, is then refused, and `claims` exits 2. Rulesets on a private repo need a paid plan |
| **A durable audit log** | The stand-in uploaded `audit.jsonl` as an artifact, which expires. Keep it on a ref the same way as claims, or in the metrics store |
| **Agent commit identity `<app>[bot]` and `…[bot]@users.noreply.github.com`** | The guardrails recognise agent commits by that identity. Anything else counts as a human |
| **mergiraf** | `scripts/install_mergiraf.sh <dir>` installs the pinned release on Linux x86_64 |
