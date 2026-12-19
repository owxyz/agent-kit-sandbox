"""Command line: classify a failed run, or render a handoff comment.

  python -m failurekit.cli classify --config C --evidence run.json [--rules-yml R] [--jsonl]
  python -m failurekit.cli handoff  --config C --evidence run.json --job NAME [--state S] [--patch P]
  python -m failurekit.cli collect  --config C (--snapshot snap.json | --repo R --run-id N) --out evidence.json
  python -m failurekit.cli handoff-events --config C --history pr.json >> ledger.jsonl

Exit codes: 0 done, 2 bad input. `collect --repo` makes GET requests to
GitHub with $GITHUB_TOKEN; nothing else touches the network or a model.
"""
from __future__ import annotations

import argparse
import json
import sys

import os

from . import classifier, collector, config, github_read, handoff, handoff_events, quarantine, registry
from .fixloop import State
from . import dispatch


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def load_snapshot(path):
    """A recorded snapshot. Artifact members are text, or {"base64": ...}."""
    import base64
    snap = json.loads(_read(path))
    arts = {}
    for name, members in (snap.get("artifacts") or {}).items():
        arts[name] = {f: (base64.b64decode(v["base64"]) if isinstance(v, dict) else v.encode("utf-8")) for f, v in members.items()}
    snap["artifacts"] = arts
    snap["logs"] = {int(k): v for k, v in (snap.get("logs") or {}).items()}
    if snap.get("main"):
        snap["main"]["logs"] = {int(k): v for k, v in (snap["main"].get("logs") or {}).items()}
        snap["main"].setdefault("artifacts", {})
    return snap


def _collect(a) -> int:
    try:
        cfg = config.load(a.config)
        if a.snapshot:
            snap = load_snapshot(a.snapshot)
        else:
            token = os.environ.get("GITHUB_TOKEN")
            if not (a.repo and a.run_id and token):
                print("error: --repo, --run-id and $GITHUB_TOKEN are required without --snapshot", file=sys.stderr)
                return 2
            client = github_read.ReadOnlyClient(token, a.repo)
            snap = github_read.fetch_snapshot(client, a.run_id, cfg, a.default_branch)
        if a.quarantine:
            try:
                text = _read(a.quarantine)
            except OSError:
                text = None
            ids, problems = quarantine.active_ids(text)
            snap["quarantined_tests"] = ids
            snap.setdefault("collector_notes", []).extend(problems)
        rc = (cfg.get("collector") or {}).get("registry") or {}
        if not a.snapshot and (rc.get("npm_url") or rc.get("pypi_url")):
            snap["registry_lookup"] = registry.RegistryLookup(cfg)
        evidence = collector.build_evidence(snap, cfg)
    except (OSError, ValueError, KeyError, github_read.ReadError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2
    text = json.dumps(evidence, indent=2, sort_keys=True)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(text)
    else:
        print(text)
    return 0


def _events(a) -> int:
    try:
        cfg = config.load(a.config)
        h = json.loads(_read(a.history))
        events = handoff_events.collect(h["repo"], h["pr"], h.get("comments", []), h.get("commits", []),
                                        h.get("later_runs", []), cfg)
    except (OSError, ValueError, KeyError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2
    for e in events:
        print(json.dumps(e, sort_keys=True))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="failure/ classifier and handoff")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--config", default=None)
    c.add_argument("--snapshot")
    c.add_argument("--repo")
    c.add_argument("--run-id", type=int)
    c.add_argument("--default-branch", default="main")
    c.add_argument("--out")
    c.add_argument("--quarantine", help="gates/test-quality/config/quarantine.json from main")
    e = sub.add_parser("handoff-events")
    e.add_argument("--config", default=None)
    e.add_argument("--history", required=True, help="JSON: repo, pr, comments, commits, later_runs")
    for name in ("classify", "handoff"):
        s = sub.add_parser(name)
        s.add_argument("--config", default=None)
        s.add_argument("--evidence", required=True)
        s.add_argument("--rules-yml", help="gates/tamper/rules.yml from main, to confirm P2.2 blocks")
    sub.choices["classify"].add_argument("--jsonl", action="store_true", help="one record per failed job")
    h = sub.choices["handoff"]
    h.add_argument("--job", required=True)
    h.add_argument("--state")
    h.add_argument("--patch")
    d = sub.add_parser("dispatch-decision")
    d.add_argument("--config", default=None)
    d.add_argument("--classification", required=True)
    a = p.parse_args(argv)
    if a.cmd == "collect":
        return _collect(a)
    if a.cmd == "handoff-events":
        return _events(a)
    if a.cmd == "dispatch-decision":
        try:
            cfg = config.load(a.config)
            classification = json.loads(_read(a.classification))
        except (OSError, ValueError) as exc:
            print("error: {}".format(exc), file=sys.stderr)
            return 2
        allow = (cfg.get("fix_loop") or {}).get("allowlist") or []
        decision = {
            "dispatch": dispatch.should_dispatch(classification, allow),
            "pr_number": classification.get("pr_number"),
            "jobs": [j.get("job") for j in dispatch.allowlisted_fix_jobs(classification, allow)],
        }
        print(json.dumps(decision, sort_keys=True))
        return 0
    try:
        cfg = config.load(a.config)
        run = json.loads(_read(a.evidence))
        rules = _read(a.rules_yml) if a.rules_yml else None
    except (OSError, ValueError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2
    result = classifier.classify_run(run, cfg, rules)
    if a.cmd == "classify":
        if a.jsonl:
            for r in result["jobs"]:
                print(json.dumps(r, sort_keys=True))
        else:
            print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    record = next((r for r in result["jobs"] if r["job"] == a.job), None)
    if record is None:
        print("error: job not in the run's failed jobs", file=sys.stderr)
        return 2
    job = next((j for j in run.get("failed_jobs") or [] if j.get("job") == a.job), {})
    state = State.load(a.state, run.get("repo"), run.get("pr_number")) if a.state else None
    body = handoff.render(record, job, state.attempts if state else [], cfg,
                          stopped=state.stopped if state else None,
                          suggested_diff=_read(a.patch) if a.patch else None,
                          main_run_id=(run.get("main_latest") or {}).get("run_id"), rules_yml_text=rules)
    print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
