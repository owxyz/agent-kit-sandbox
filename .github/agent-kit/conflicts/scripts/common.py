"""Shared pieces for conflicts/: exit codes, config, path globs and a git runner.

Exit contract, the same as the other gates: 0 pass, 1 block, 2 could not decide.
A tool error always wins over a block.
"""
import datetime
import json
import os
import re
import subprocess

EXIT_OK, EXIT_BLOCK, EXIT_TOOL_ERROR = 0, 1, 2
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(os.path.dirname(HERE), "config", "conflicts.json")


class ToolError(Exception):
    """Anything that means the check could not decide. Exit 2."""


# Config ---------------------------------------------------------------------

REQUIRED_KEYS = {
    "claims": ["idle_days", "hotspot_days", "hotspot_min_commits", "hotspot_group_depth"],
    "size": ["soft_limit_lines"],
    "identities": ["agent_logins", "agent_emails", "agent_label_prefix"],
    "paths": ["generated", "snapshots", "protected", "high_risk_file", "dependency_manifests",
              "lockfiles", "order_sensitive"],
    "policy": ["recent_human_days", "max_redo_attempts", "order_sensitive_content"],
}


def load_config(path=None):
    path = path or os.environ.get("CONFLICTS_CONFIG") or DEFAULT_CONFIG
    try:
        with open(path, encoding="utf-8") as handle:
            cfg = json.load(handle)
    except (OSError, ValueError) as error:
        raise ToolError("cannot read config %s: %s" % (path, error))
    for section, keys in REQUIRED_KEYS.items():
        if not isinstance(cfg.get(section), dict):
            raise ToolError("config is missing section %r" % section)
        for key in keys:
            if key not in cfg[section]:
                raise ToolError("config is missing %s.%s" % (section, key))
    if not isinstance(cfg["size"]["soft_limit_lines"], int) or cfg["size"]["soft_limit_lines"] <= 0:
        raise ToolError("size.soft_limit_lines must be a positive whole number")
    cfg["_dir"] = os.path.dirname(os.path.abspath(path))
    cfg["paths"]["high_risk_path"] = high_risk_path(cfg)
    cfg["paths"]["high_risk"] = load_path_list(cfg["paths"]["high_risk_path"])
    return cfg


def high_risk_path(cfg):
    """Where the high-risk list is. `paths.high_risk_file_root` says what `high_risk_file` is relative to:
    "repo" is the git work tree holding the config (so `review/high-risk-paths.json` is the same file in this
    repo and on an installed one); "config" (the default) is the config file's folder."""
    name = cfg["paths"]["high_risk_file"]
    root = cfg["paths"].get("high_risk_file_root", "config")
    if root == "config":
        return os.path.join(cfg["_dir"], name)
    if root != "repo":
        raise ToolError("paths.high_risk_file_root must be \"repo\" or \"config\", not %r" % root)
    here = cfg["_dir"]
    while True:
        if os.path.exists(os.path.join(here, ".git")):
            return os.path.join(here, name)
        parent = os.path.dirname(here)
        if parent == here:
            raise ToolError("paths.high_risk_file_root is \"repo\" but %s is not inside a git work tree"
                            % cfg["_dir"])
        here = parent


def load_path_list(path):
    """One glob per line with # comments, or P4.1's JSON shape ({"patterns": [{"pattern": ...}]},
    as in review/high-risk-paths.json). A missing or empty list is a tool error, never no paths."""
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as error:
        raise ToolError("cannot read path list %s: %s" % (path, error))
    if path.endswith(".json"):
        try:
            entries = json.loads(text)["patterns"]
            patterns = [e["pattern"] if isinstance(e, dict) else e for e in entries]
        except (ValueError, KeyError, TypeError) as error:
            raise ToolError("path list %s is not {\"patterns\": [...]}: %s" % (path, error))
        if not all(isinstance(p, str) and p.strip() for p in patterns):
            raise ToolError("path list %s has a non-string pattern" % path)
    else:
        patterns = [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]
    if not patterns:
        raise ToolError("path list %s is empty" % path)
    return [p.strip() for p in patterns]


# Paths ----------------------------------------------------------------------

_GLOB_CACHE = {}


def _glob_regex(pattern):
    if pattern in _GLOB_CACHE:
        return _GLOB_CACHE[pattern]
    anchored = "/" in pattern.rstrip("/")
    body = pattern.lstrip("/")
    if body.endswith("/"):
        body += "**"
    out, i = "", 0
    while i < len(body):
        if body.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif body.startswith("**", i):
            out, i = out + ".*", i + 2
        elif body[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif body[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(body[i]), i + 1
    regex = re.compile(("^" if anchored else "^(?:.*/)?") + out + "$")
    _GLOB_CACHE[pattern] = regex
    return regex


def path_matches(path, pattern):
    """gitignore-like: a pattern with no inner slash matches at any depth; trailing / is a directory."""
    return bool(_glob_regex(pattern).match(path))


def matches_any(path, patterns):
    return any(path_matches(path, p) for p in patterns)


# High-risk paths use review/'s semantics (review/risktier/globs.py), not the ones above: the list is
# review's, so a pattern must mean what it means there. test_high_risk.py checks the two agree.

_REVIEW_GLOB_CACHE = {}


def _review_glob_regex(pattern):
    if pattern in _REVIEW_GLOB_CACHE:
        return _REVIEW_GLOB_CACHE[pattern]
    raw = pattern.strip()
    if not raw or raw.startswith("#") or raw.startswith("!"):
        raise ToolError("unsupported high-risk pattern %r" % pattern)
    body = raw.rstrip("/")
    anchored = "/" in body
    body = body.lstrip("/")
    if not anchored:
        body = "**/" + body
    out, i = [], 0
    while i < len(body):
        if body.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif body.startswith("/**", i) and i + 3 == len(body):
            out.append("/.+")
            i += 3
        elif body.startswith("**", i):
            out.append(".*")
            i += 2
        elif body[i] == "*":
            out.append("[^/]*")
            i += 1
        elif body[i] == "?":
            out.append("[^/]")
            i += 1
        elif body[i] == "[":
            end = body.find("]", i + 1)
            if end < 0:
                raise ToolError("unclosed class in high-risk pattern %r" % pattern)
            klass = body[i + 1:end].replace("\\", "\\\\")
            if klass.startswith("!"):
                klass = "^" + klass[1:]
            out.append("[%s]" % klass)
            i = end + 1
        else:
            out.append(re.escape(body[i]))
            i += 1
    # A name also matches everything below it, as in gitignore and CODEOWNERS.
    regex = re.compile("^" + "".join(out) + "(?:/.*)?$")
    _REVIEW_GLOB_CACHE[pattern] = regex
    return regex


def high_risk_match(path, patterns):
    """The first high-risk pattern `path` matches, or None."""
    path = path.lstrip("/")
    for pattern in patterns:
        if _review_glob_regex(pattern).match(path):
            return pattern
    return None


def normalize_path(path):
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if not path or path.startswith("/") or ".." in path.split("/"):
        raise ToolError("invalid repo path %r" % path)
    return path


def paths_overlap(a, b):
    """Claims are files or directories (ending in /). Two overlap if either contains the other."""
    if a == b:
        return True
    if a.endswith("/") and b.startswith(a):
        return True
    if b.endswith("/") and a.startswith(b):
        return True
    return False


def covered_by(path, claimed):
    return any(path == c or (c.endswith("/") and path.startswith(c)) for c in claimed)


# Identities -----------------------------------------------------------------

def is_agent_identity(cfg, login=None, email=None, name=None):
    ids = cfg["identities"]
    login = (login or "").lower()
    if login and (login in [x.lower() for x in ids["agent_logins"]] or login.endswith("[bot]")):
        return True
    email = (email or "").lower()
    if email and email in [x.lower() for x in ids["agent_emails"]]:
        return True
    if email.endswith("[bot]@users.noreply.github.com"):
        return True
    return False


# Time -----------------------------------------------------------------------

def parse_time(value):
    if isinstance(value, (int, float)):
        return datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
    try:
        text = str(value).replace("Z", "+00:00")
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise ToolError("bad timestamp %r" % (value,))
    if parsed.tzinfo is None:
        raise ToolError("timestamp %r has no time zone" % (value,))
    return parsed.astimezone(datetime.timezone.utc)


def now_utc(override=None):
    if override:
        return parse_time(override)
    env = os.environ.get("CONFLICTS_NOW")
    if env:
        return parse_time(env)
    return datetime.datetime.now(datetime.timezone.utc)


def iso(moment):
    return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Git ------------------------------------------------------------------------

class Git:
    def __init__(self, repo_dir):
        self.dir = repo_dir

    def run(self, *args, ok=(0,), input_text=None, env=None):
        full_env = dict(os.environ)
        full_env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
        if env:
            full_env.update(env)
        try:
            done = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=self.dir,
                                  input=input_text, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=full_env, errors="surrogateescape", timeout=300)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ToolError("git %s could not run: %s" % (args[0], type(error).__name__))
        if done.returncode not in ok:
            raise ToolError("git %s exited %d: %s" % (" ".join(args[:3]), done.returncode,
                                                       done.stderr.strip()[-500:]))
        return done

    def out(self, *args, **kwargs):
        return self.run(*args, **kwargs).stdout

    def rev(self, ref):
        return self.out("rev-parse", "--verify", "--quiet", ref + "^{commit}").strip()

    def merge_base(self, a, b):
        return self.out("merge-base", a, b).strip()

    def show_file(self, rev, path):
        """File text at rev, or None if absent. Bytes are decoded with surrogateescape."""
        done = self.run("cat-file", "-e", "%s:%s" % (rev, path), ok=(0, 1, 128))
        if done.returncode != 0:
            return None
        return self.out("show", "%s:%s" % (rev, path))

    def is_binary(self, rev, path):
        blob = self.run("cat-file", "-p", "%s:%s" % (rev, path), ok=(0, 128))
        if blob.returncode != 0:
            return False
        data = blob.stdout.encode("utf-8", "surrogateescape")
        return b"\0" in data[:8000]

    def attr(self, attribute, path, rev=None):
        args = ["check-attr"] + (["--source", rev] if rev else []) + [attribute, "--", path]
        line = self.out(*args).strip()
        return line.rsplit(": ", 1)[-1] if line else "unspecified"

    def changed_files(self, a, b):
        """[(status, path, old_path)] with renames detected."""
        raw = self.out("diff", "--name-status", "-z", "-M", a, b)
        parts, result, i = raw.split("\0"), [], 0
        while i < len(parts) and parts[i]:
            status = parts[i]
            if status[0] in "RC":
                result.append((status[0], parts[i + 2], parts[i + 1]))
                i += 3
            else:
                result.append((status[0], parts[i + 1], None))
                i += 2
        return result

    def commits(self, rev_range):
        """[(sha, author_name, author_email, committer_email, author_time_iso, subject)]"""
        fmt = "%H%x1f%an%x1f%ae%x1f%ce%x1f%aI%x1f%s%x1e"
        raw = self.out("log", "--format=" + fmt, rev_range)
        rows = []
        for record in raw.split("\x1e"):
            record = record.strip("\n")
            if record:
                rows.append(tuple(record.split("\x1f")))
        return rows

    def parents(self, rev):
        return self.out("rev-list", "--parents", "-n", "1", rev).split()[1:]


def parse_unified(diff_text):
    """Parse `git diff -U0` output into {path: [hunk]}, hunk = dict(old_start, old_lines, new_start,
    new_lines, removed=[...], added=[...]). Only text files; binary files map to None."""
    files, current, hunk = {}, None, None
    header = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
    old_path = None
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            current, hunk, old_path = None, None, None
        elif line.startswith("--- "):
            old_path = line[4:]
        elif line.startswith("+++ "):
            target = line[4:]
            if target == "/dev/null":
                target = old_path
            current = target[2:] if target.startswith(("a/", "b/")) else target
            files.setdefault(current, [])
        elif line.startswith("Binary files "):
            match = re.match(r"Binary files (?:a/)?(.*?) and (?:b/)?(.*) differ", line)
            if match:
                name = match.group(2) if match.group(2) != "/dev/null" else match.group(1)
                files[name] = None
        elif current is not None and files.get(current) is not None:
            match = header.match(line)
            if match:
                hunk = dict(old_start=int(match.group(1)),
                            old_lines=int(match.group(2) if match.group(2) is not None else 1),
                            new_start=int(match.group(3)),
                            new_lines=int(match.group(4) if match.group(4) is not None else 1),
                            removed=[], added=[])
                files[current].append(hunk)
            elif hunk is not None and line.startswith("-"):
                hunk["removed"].append(line[1:])
            elif hunk is not None and line.startswith("+"):
                hunk["added"].append(line[1:])
    return files


def diff_hunks(git, a, b, paths=None):
    args = ["diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames", a, b]
    if paths:
        args += ["--"] + list(paths)
    return parse_unified(git.out(*args))


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)
