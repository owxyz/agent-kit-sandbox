#!/usr/bin/env python3
"""G1.6: durable fix-loop state and conflicts audit log in the gate audit repo.

The flag ledger is already durable (R1.10, ledger_store.py). These two stores use
the same hash chain and the same audit-repo token. The agent never holds that token.

  durable_ledgers.py init        STORE
  durable_ledgers.py save-state  STORE --repo OWNER/NAME --pr N --state FILE
  durable_ledgers.py load-state  STORE --repo OWNER/NAME --pr N --output FILE
  durable_ledgers.py append-audit STORE --log LOCAL.jsonl [--allow-missing]
  durable_ledgers.py verify      STORE [--expect-head SEQ:HASH]
  durable_ledgers.py fetch       STORE --output LOCAL.jsonl

STORE is --store fix-loop|conflicts plus --audit-file PATH, or --audit-repo OWNER/NAME
with AUDIT_REPO_TOKEN. init creates the file once; append never creates it.

Exit 0 ok, 2 tool error.
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import ledger_store  # noqa: E402

STORES = {
    "fix-loop": {
        "path": "fix-loop-state.jsonl",
        "kind": "fix-loop-state",
        "required": ("time", "repo", "pr", "state"),
    },
    "conflicts": {
        "path": "conflicts-audit.jsonl",
        "kind": "conflicts-audit",
        "required": ("time", "repo", "pr"),
    },
}


def store_spec(name):
    if name not in STORES:
        raise ledger_store.ToolError("store must be fix-loop or conflicts")
    return STORES[name]


def record_key(store_name, record):
    if store_name == "fix-loop":
        return (record.get("repo"), record.get("pr"), record.get("time"))
    return (record.get("id") or record.get("time"), record.get("repo"), record.get("pr"))


def read_local(path, required, allow_missing):
    if not os.path.exists(path):
        if allow_missing:
            return []
        raise ledger_store.ToolError("local ledger %s does not exist" % path)
    records = []
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                raise ledger_store.ToolError("%s:%d: not valid JSON" % (path, number))
            if isinstance(record, dict) and not record.get("time") and record.get("at"):
                record["time"] = record["at"]
            if not isinstance(record, dict) or any(record.get(field) in (None, "") for field in required):
                raise ledger_store.ToolError("%s:%d: a record needs %s" % (path, number, ", ".join(required)))
            # conflicts audit records already use `kind` for resolution/redo; only the chain fields are reserved.
            reserved = ("schema", "seq", "prev_hash", "entry_hash")
            if any(field in record for field in reserved):
                raise ledger_store.ToolError("%s:%d: a record can't set chain fields" % (path, number))
            records.append(record)
    return records


def append_records(store, store_name, records):
    spec = store_spec(store_name)
    for attempt in range(ledger_store.MAX_ATTEMPTS):
        with store.locked():
            text, sha = store.read()
            entries = ledger_store.parse_chain(text)
            seen = {record_key(store_name, entry) for entry in entries}
            previous = entries[-1]["entry_hash"] if entries else ledger_store.GENESIS
            addition, seq, added = "", len(entries), 0
            for record in records:
                key = record_key(store_name, record)
                if key in seen:
                    continue
                seen.add(key)
                seq += 1
                payload = dict(record)
                if store_name == "conflicts" and "kind" in payload:
                    payload["audit_kind"] = payload.pop("kind")
                entry = {"schema": ledger_store.SCHEMA, "kind": spec["kind"], **payload,
                         "seq": seq, "prev_hash": previous}
                entry["entry_hash"] = ledger_store.entry_hash(entry)
                previous = entry["entry_hash"]
                addition += json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n"
                added += 1
            if not addition:
                return 0
            try:
                store.write(text, addition, sha)
                return added
            except ledger_store.Conflict:
                pass
        __import__("time").sleep(0.2 * (attempt + 1))
    raise ledger_store.ToolError("could not append to the ledger after %d attempts" % ledger_store.MAX_ATTEMPTS)


def latest_state(entries, repo, pr):
    found = None
    for entry in entries:
        if entry.get("repo") == repo and int(entry.get("pr", -1)) == int(pr):
            found = entry.get("state")
    return found


def open_target(args, store_name):
    spec = store_spec(store_name)
    if args.audit_file:
        return ledger_store.FileStore(args.audit_file)
    if not args.audit_repo:
        raise ledger_store.ToolError("give --audit-file or --audit-repo")
    return ledger_store.GitHubStore(args.audit_repo, args.audit_path or spec["path"], args.audit_branch)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["init", "save-state", "load-state", "append-audit", "verify", "fetch"])
    parser.add_argument("--store", required=True, choices=sorted(STORES))
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--audit-file")
    target.add_argument("--audit-repo")
    parser.add_argument("--audit-path")
    parser.add_argument("--audit-branch", default="main")
    parser.add_argument("--repo")
    parser.add_argument("--pr", type=int)
    parser.add_argument("--state", help="save-state: local State JSON")
    parser.add_argument("--log", help="append-audit: local conflicts audit JSONL")
    parser.add_argument("--allow-missing", action="store_true")
    parser.add_argument("--expect-head")
    parser.add_argument("--output")
    args = parser.parse_args(argv)
    try:
        spec = store_spec(args.store)
        target = open_target(args, args.store)
        if args.command == "init":
            target.create()
            print("created an empty %s ledger" % args.store)
        elif args.command == "save-state":
            if args.store != "fix-loop":
                raise ledger_store.ToolError("save-state needs --store fix-loop")
            if not (args.repo and args.pr and args.state):
                raise ledger_store.ToolError("save-state needs --repo, --pr and --state")
            with open(args.state, encoding="utf-8") as handle:
                state = json.load(handle)
            if not isinstance(state, dict):
                raise ledger_store.ToolError("state file must be a JSON object")
            record = {"time": ledger_store._now(), "repo": args.repo, "pr": args.pr, "state": state}
            added = append_records(target, args.store, [record])
            entries = ledger_store.parse_chain(target.read()[0])
            print("appended %d state record(s); head %s" % (added, ledger_store.head_of(entries)))
        elif args.command == "load-state":
            if args.store != "fix-loop":
                raise ledger_store.ToolError("load-state needs --store fix-loop")
            if not (args.repo and args.pr and args.output):
                raise ledger_store.ToolError("load-state needs --repo, --pr and --output")
            entries = ledger_store.parse_chain(target.read()[0])
            state = latest_state(entries, args.repo, args.pr)
            if state is None:
                state = {"repo": args.repo, "pr": args.pr, "attempts": [], "uncounted": [],
                         "cost_usd": 0.0, "stopped": None, "seen": {}}
            descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(state, handle, indent=2, sort_keys=True)
                handle.write("\n")
            print("loaded state for %s#%s" % (args.repo, args.pr))
        elif args.command == "append-audit":
            if args.store != "conflicts":
                raise ledger_store.ToolError("append-audit needs --store conflicts")
            if not args.log:
                raise ledger_store.ToolError("append-audit needs --log")
            records = read_local(args.log, spec["required"], args.allow_missing)
            for record in records:
                record.setdefault("time", record.get("at") or ledger_store._now())
            added = append_records(target, args.store, records)
            entries = ledger_store.parse_chain(target.read()[0])
            print("appended %d of %d record(s); head %s" % (added, len(records), ledger_store.head_of(entries)))
        elif args.command == "verify":
            entries = ledger_store.parse_chain(target.read()[0])
            if args.expect_head:
                ledger_store.check_head(entries, args.expect_head)
            print("ok: %d entries, head %s" % (len(entries), ledger_store.head_of(entries)))
        else:
            if not args.output:
                raise ledger_store.ToolError("fetch needs --output")
            entries = ledger_store.parse_chain(target.read()[0])
            descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                for entry in entries:
                    handle.write(json.dumps(ledger_store.strip_chain(entry), sort_keys=True) + "\n")
            print("fetched %d record(s), head %s" % (len(entries), ledger_store.head_of(entries)))
    except (ledger_store.ToolError, OSError, ValueError) as error:
        print("durable ledger error: %s" % error, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
