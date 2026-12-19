#!/usr/bin/env python3
"""Vulnerability check after a conflict resolution regenerates a lockfile (R1.7, P3.5's scanner).

Runs in the checkout being resolved. It exports main's tree as the base, then runs deps/'s own two steps:
`dep_diff.py` (what dependency versions the resolution changes against main) and `vuln_gate.py` (osv-scanner on
those versions; blocks a known-vulnerable version that has a patched release). Nothing is reimplemented here.

`conflicts regenerate` runs this as `policy.vulnerability_check` and sets CONFLICTS_MAIN to the main ref.

Exit 0 pass, 1 block, 2 tool error, the same as the other gates.
"""
import argparse
import os
import subprocess
import sys
import tarfile
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
# deps/ sits beside conflicts/ both in this repo and when installed under .github/agent-kit/.
DEFAULT_DEPS = os.path.join(os.path.dirname(os.path.dirname(HERE)), "deps")
EXIT_OK, EXIT_BLOCK, EXIT_TOOL_ERROR = 0, 1, 2


def git(cwd, *args, binary=False):
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=not binary)
    if done.returncode != 0:
        err = done.stderr if not binary else done.stderr.decode("utf-8", "replace")
        raise RuntimeError("git %s: %s" % (" ".join(args), err.strip()))
    return done.stdout


def changed_paths(checkout, main):
    """Tracked files that differ from main, plus untracked ones (a lockfile the resolution created)."""
    tracked = git(checkout, "diff", "--name-only", "--no-renames", main, "--").splitlines()
    untracked = git(checkout, "ls-files", "--others", "--exclude-standard").splitlines()
    return sorted({p for p in tracked + untracked if p})


def export_tree(checkout, main, target):
    """main's tree, read from git as data. No checkout of main, no hooks, nothing run."""
    archive = os.path.join(target, "main.tar")
    with open(archive, "wb") as handle:
        handle.write(git(checkout, "archive", "--format=tar", main, binary=True))
    base = os.path.join(target, "base")
    os.makedirs(base)
    with tarfile.open(archive) as tar:
        members = [m for m in tar.getmembers() if m.isfile() or m.isdir()]
        safe = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        tar.extractall(base, members=members, **safe)
    return base


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--main", default=os.environ.get("CONFLICTS_MAIN"),
                        help="main ref to compare with (default: $CONFLICTS_MAIN)")
    parser.add_argument("--checkout", default=".", help="the checkout holding the resolution (default: .)")
    parser.add_argument("--deps", default=DEFAULT_DEPS, help="deps/ folder (default: beside conflicts/)")
    parser.add_argument("--policy", help="deps policy (default: <deps>/config/deps-policy.json)")
    parser.add_argument("--osv-scanner", default="osv-scanner", help="osv-scanner binary")
    parser.add_argument("--osv-extra-arg", action="append", default=[], help="passed through to vuln_gate.py")
    args = parser.parse_args(argv)
    if not args.main:
        print("TOOL ERROR: no main ref (pass --main or set CONFLICTS_MAIN)", file=sys.stderr)
        return EXIT_TOOL_ERROR
    scripts = os.path.join(args.deps, "scripts")
    policy = args.policy or os.path.join(args.deps, "config", "deps-policy.json")
    for path in (os.path.join(scripts, "dep_diff.py"), os.path.join(scripts, "vuln_gate.py"), policy):
        if not os.path.isfile(path):
            print("TOOL ERROR: %s is missing; is deps/ installed beside conflicts/?" % path, file=sys.stderr)
            return EXIT_TOOL_ERROR
    checkout = os.path.abspath(args.checkout)
    with tempfile.TemporaryDirectory(prefix="conflicts-vuln-") as tmp:
        try:
            main_sha = git(checkout, "rev-parse", "--verify", args.main + "^{commit}").strip()
            changed = changed_paths(checkout, main_sha)
            base = export_tree(checkout, main_sha, tmp)
        except (RuntimeError, OSError, tarfile.TarError) as error:
            print("TOOL ERROR: %s" % error, file=sys.stderr)
            return EXIT_TOOL_ERROR
        listing = os.path.join(tmp, "changed.txt")
        with open(listing, "w", encoding="utf-8") as handle:
            handle.write("".join(p + "\n" for p in changed))
        diff = os.path.join(tmp, "dep-diff.json")
        step = subprocess.run([sys.executable, "-I", os.path.join(scripts, "dep_diff.py"), "--base", base,
                               "--head", checkout, "--changed-files", listing, "--out", diff],
                              stdout=subprocess.DEVNULL)
        if step.returncode != 0:
            print("TOOL ERROR: dep_diff.py exited %d" % step.returncode, file=sys.stderr)
            return EXIT_TOOL_ERROR
        gate = [sys.executable, "-I", os.path.join(scripts, "vuln_gate.py"), "--diff", diff, "--policy", policy,
                "--scan", checkout, "--osv-scanner", args.osv_scanner]
        gate += ["--osv-extra-arg=%s" % extra for extra in args.osv_extra_arg]
        code = subprocess.run(gate).returncode
    return code if code in (EXIT_OK, EXIT_BLOCK) else EXIT_TOOL_ERROR


if __name__ == "__main__":
    sys.exit(main())
