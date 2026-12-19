"""Where claims live. Two backends with one interface:

  FileStore     a JSON file guarded by an exclusive lock (one runner, or tests)
  GitRefStore   a JSON file on a git ref, updated by compare-and-swap push, so
                concurrent runners on different machines cannot both win

`read()` returns the document; `transact(fn)` reruns fn on a fresh copy until the
write lands, and returns fn's result. fn must be safe to rerun.
"""
import copy
import fcntl
import json
import os
import shutil
import subprocess
import tempfile

from common import ToolError

EMPTY = {"version": 1, "claims": []}
CAS_ATTEMPTS = 5
# How git reports that the lease lost (someone moved the ref): only these are retried.
LOST_RACE = ("(stale info)", "(fetch first)", "cannot lock ref", "failed to update ref",
             "incorrect old value")


def _validate(doc, where):
    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("claims"), list):
        raise ToolError("claims store %s has the wrong shape" % where)
    return doc


class FileStore:
    def __init__(self, path):
        self.path = path

    def _load(self):
        if not os.path.exists(self.path):
            return copy.deepcopy(EMPTY)
        try:
            with open(self.path, encoding="utf-8") as handle:
                return _validate(json.load(handle), self.path)
        except ValueError as error:
            raise ToolError("claims store %s is corrupt: %s" % (self.path, error))

    def read(self):
        return self._load()

    def transact(self, fn):
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        with open(self.path + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            doc = self._load()
            result = fn(doc)
            _validate(doc, self.path)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(doc, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(tmp, self.path)
            return result


class GitRefStore:
    """`git:<remote>#<ref>`. The remote is any git URL; the ref holds one file, claims.json."""

    FILE = "claims.json"

    def __init__(self, spec):
        body = spec[len("git:"):]
        if "#" not in body:
            raise ToolError("git store must be git:<remote>#<ref>")
        self.remote, self.ref = body.rsplit("#", 1)
        if not self.ref.startswith("refs/"):
            self.ref = "refs/heads/" + self.ref
        self.work = tempfile.mkdtemp(prefix="claims-store-")
        self._git("init", "-q", "--bare", ".")

    def __del__(self):
        shutil.rmtree(getattr(self, "work", ""), ignore_errors=True)

    def _git(self, *args, ok=(0,), input_text=None):
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_NAME="agent-claims",
                   GIT_AUTHOR_EMAIL="agent-claims@localhost", GIT_COMMITTER_NAME="agent-claims",
                   GIT_COMMITTER_EMAIL="agent-claims@localhost")
        done = subprocess.run(["git", *args], cwd=self.work, env=env, input=input_text,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        if done.returncode not in ok:
            raise ToolError("claims store git %s failed: %s" % (args[0], done.stderr.strip()[-300:]))
        return done

    def _fetch(self):
        done = self._git("fetch", "-q", "--no-tags", self.remote, "+%s:refs/claims/tip" % self.ref,
                         ok=(0, 128))
        if done.returncode != 0:
            if "couldn't find remote ref" in done.stderr or "not our ref" in done.stderr:
                return None, copy.deepcopy(EMPTY)
            raise ToolError("claims store fetch failed: %s" % done.stderr.strip()[-300:])
        tip = self._git("rev-parse", "refs/claims/tip").stdout.strip()
        raw = self._git("show", "%s:%s" % (tip, self.FILE)).stdout
        try:
            return tip, _validate(json.loads(raw), self.ref)
        except ValueError as error:
            raise ToolError("claims store %s is corrupt: %s" % (self.ref, error))

    def read(self):
        return self._fetch()[1]

    def transact(self, fn):
        for _ in range(CAS_ATTEMPTS):
            tip, doc = self._fetch()
            before = json.dumps(doc, sort_keys=True)
            result = fn(doc)
            _validate(doc, self.ref)
            if tip and json.dumps(doc, sort_keys=True) == before:
                return result  # nothing changed: no commit, no push
            blob = self._git("hash-object", "-w", "--stdin",
                             input_text=json.dumps(doc, indent=2, sort_keys=True) + "\n").stdout.strip()
            tree = self._git("mktree", input_text="100644 blob %s\t%s\n" % (blob, self.FILE)).stdout.strip()
            args = ["commit-tree", tree, "-m", "claims update"] + (["-p", tip] if tip else [])
            commit = self._git(*args).stdout.strip()
            # The lease makes the push fail if anyone moved the ref since our fetch.
            lease = "--force-with-lease=%s:%s" % (self.ref, tip or "")
            pushed = self._git("push", "-q", lease, self.remote, "%s:%s" % (commit, self.ref), ok=(0, 1))
            if pushed.returncode == 0:
                return result
            if not any(sign in pushed.stderr for sign in LOST_RACE):
                # Not a lost race (a ruleset, missing write access, ...): retrying won't help.
                raise ToolError("claims store refused the write to %s: %s"
                                % (self.ref, pushed.stderr.strip()[-400:]))
        raise ToolError("claims store stayed contended after %d attempts" % CAS_ATTEMPTS)


def open_store(spec=None):
    spec = spec or os.environ.get("CLAIMS_STORE")
    if not spec:
        raise ToolError("no claims store (pass --store or set CLAIMS_STORE)")
    if spec.startswith("git:"):
        return GitRefStore(spec)
    return FileStore(spec)
