#!/usr/bin/env python3
"""G1.2: the runner claims paths. The agent never holds the claims-store token.

The agent writes plan.json and stops. This module reads that file as untrusted
data, then runs the conflicts claims CLI on the host with the App token.
"""
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLAN_CONTAINER_PATH = "/workspace/repo/plan.json"
ISSUE = re.compile(r"^[1-9][0-9]{0,9}$")
MAX_PLAN_BYTES = 65536
MAX_PATHS = 200
MAX_SUMMARY = 500


class ClaimsError(Exception):
    """The plan or the claims CLI could not be used. Treat as a refused claim."""


def covered_by(path, claimed):
    """True if path is a claimed file or sits under a claimed directory."""
    for item in claimed:
        if path == item:
            return True
        if item.endswith("/") and (path == item[:-1] or path.startswith(item)):
            return True
    return False


def normalize_path(path):
    if not isinstance(path, str):
        raise ClaimsError("plan path must be a string")
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if (not path or path.startswith("/") or ".." in path.split("/")
            or path.startswith(".git/") or path == ".git"):
        raise ClaimsError("invalid repo path %r" % path)
    if len(path) > 400:
        raise ClaimsError("plan path is too long")
    return path


def parse_plan(raw, issue):
    """Return a cleaned plan dict. `issue` is the trusted issue number as a string."""
    if not isinstance(raw, (bytes, bytearray)):
        raise ClaimsError("plan must be bytes")
    if len(raw) > MAX_PLAN_BYTES:
        raise ClaimsError("plan.json is over %d bytes" % MAX_PLAN_BYTES)
    try:
        plan = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ClaimsError("plan.json is not JSON: %s" % error)
    if not isinstance(plan, dict):
        raise ClaimsError("plan.json must be an object")
    if str(plan.get("issue", "")) != str(issue):
        raise ClaimsError("plan issue must be %s" % issue)
    summary = plan.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ClaimsError("plan needs a summary")
    if len(summary) > MAX_SUMMARY:
        raise ClaimsError("plan summary is too long")
    paths = plan.get("paths")
    if not isinstance(paths, list) or not paths:
        raise ClaimsError("plan must list the paths it will touch")
    if len(paths) > MAX_PATHS:
        raise ClaimsError("plan lists too many paths")
    cleaned = []
    for item in paths:
        cleaned.append(normalize_path(item))
    return {"issue": str(issue), "summary": summary.strip(), "paths": cleaned}


def runner_flag(kind, summary, detail):
    return {"kind": kind, "source": "runner", "summary": summary, "detail": detail}


def claim_refused_flag(detail):
    text = detail if isinstance(detail, str) else json.dumps(detail, sort_keys=True)[:1500]
    return runner_flag(
        "claim-refused",
        "The runner could not claim the planned paths, so the agent did not edit.",
        text,
    )


def extend_flag(extra):
    return runner_flag(
        "claim-extend",
        "The plan needs paths outside the current claim. The runner did not extend it.",
        "Unclaimed paths: " + ", ".join(extra),
    )


def missing_plan_flag():
    return runner_flag(
        "claim-refused",
        "The agent did not write plan.json, so the runner claimed nothing and did not start the edit.",
        "Write /workspace/repo/plan.json with issue, summary and paths, then stop.",
    )


class HostClaims:
    """Calls conflicts/scripts/claims.py on the host. The token stays here."""

    def __init__(self, conflicts_dir, store, repo, repo_dir, token, agent, config=None):
        self.conflicts_dir = os.path.abspath(conflicts_dir)
        self.claims_py = os.path.join(self.conflicts_dir, "scripts", "claims.py")
        if not os.path.isfile(self.claims_py):
            raise ClaimsError("claims CLI is missing: " + self.claims_py)
        self.store = store
        self.repo = repo
        self.repo_dir = os.path.abspath(repo_dir)
        self.token = token or ""
        self.agent = agent
        self.config = config or os.path.join(self.conflicts_dir, "config", "conflicts.json")

    def _env(self):
        env = os.environ.copy()
        env["GITHUB_TOKEN"] = self.token
        env["CLAIMS_STORE"] = self.store
        env["GIT_TERMINAL_PROMPT"] = "0"
        if self.token:
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "http.extraheader"
            env["GIT_CONFIG_VALUE_0"] = "AUTHORIZATION: bearer " + self.token
        return env

    def _run(self, args):
        cmd = [sys.executable, self.claims_py, "--config", self.config, "--store", self.store] + args
        done = subprocess.run(cmd, cwd=self.repo_dir, env=self._env(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            payload = json.loads(done.stdout)
        except ValueError:
            payload = {"error": (done.stderr or done.stdout or "claims CLI printed no JSON")[-400:]}
        return done.returncode, payload

    def status(self):
        return self._run(["status", "--repo", self.repo])

    def find_claim(self, issue=None, pr=None, branch=None):
        code, payload = self.status()
        if code != 0:
            raise ClaimsError(payload.get("error") or "claims status failed")
        for claim in payload.get("claims") or []:
            if issue is not None and str(claim.get("issue")) == str(issue):
                return claim
            if pr is not None and claim.get("pr") == pr:
                return claim
        if branch:
            # status does not print branch; read the store through a second status is not enough.
            # Fall back to issue/pr match only. Callers that have the issue use that.
            pass
        return None

    def claim(self, issue, plan_path, branch):
        return self._run(["claim", "--repo", self.repo, "--issue", str(issue), "--agent", self.agent,
                          "--plan", plan_path, "--branch", branch, "--repo-dir", self.repo_dir])

    def attach(self, issue, pr):
        return self._run(["attach", "--repo", self.repo, "--issue", str(issue), "--pr", str(pr)])

    def touch(self, issue):
        return self._run(["touch", "--repo", self.repo, "--issue", str(issue)])

    def extra_paths(self, plan, claim):
        held = claim.get("paths") or []
        return [path for path in plan["paths"] if not covered_by(path, held)]
