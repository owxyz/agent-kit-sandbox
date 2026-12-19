#!/usr/bin/env python3
"""Runs pip and writes a small JSON result, because pip has no JSON error output.

    python pip_result.py --out failure-reports/pip-result.json -- install -r requirements.txt

It reads only pip's own stderr, matches a few fixed phrases, and writes
{"schema": "pip-result/1", "returncode": N, "codes": [...]}. pip's output is
passed through unchanged and the wrapper exits with pip's exit code.

Trust: this runs inside the PR's job. A PR's own build backend (setup.py) can
print the same phrases, so the codes it writes are untrusted. None of them can
route a failure to the fix loop: they map only to the rerun, retry and handoff
rows (collector.py and CONTRACT.md).
"""
import argparse
import json
import subprocess
import sys

PHRASES = (
    ("ResolutionImpossible", "ResolutionImpossible"),
    ("No matching distribution found", "no-matching-distribution"),
    ("Could not find a version that satisfies", "no-matching-distribution"),
    ("401 Client Error", "auth-failed"),
    ("403 Client Error", "auth-failed"),
    ("429 Client Error", "rate-limit"),
    ("NewConnectionError", "network-error"),
    ("Temporary failure in name resolution", "network-error"),
    ("Read timed out", "network-error"),
    ("requires a different Python", "python-version"),
)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", required=True)
    p.add_argument("pip_args", nargs=argparse.REMAINDER)
    a = p.parse_args(argv)
    args = a.pip_args[1:] if a.pip_args[:1] == ["--"] else a.pip_args
    proc = subprocess.run([sys.executable, "-m", "pip"] + args, stdout=sys.stdout, stderr=subprocess.PIPE, text=True)
    sys.stderr.write(proc.stderr)
    codes = sorted({code for phrase, code in PHRASES if phrase in proc.stderr})
    if proc.returncode:
        with open(a.out, "w", encoding="utf-8") as fh:
            json.dump({"schema": "pip-result/1", "returncode": proc.returncode, "codes": codes}, fh)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
