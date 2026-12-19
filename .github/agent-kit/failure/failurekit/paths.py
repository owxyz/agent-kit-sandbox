"""CODEOWNERS-style path patterns (the gitignore subset P2.1 uses)."""
from __future__ import annotations

import posixpath
import re
from functools import lru_cache
from typing import Iterable, List, Optional


class PathError(ValueError):
    pass


def normalize(path: str) -> str:
    """Repo-relative POSIX path. Refuses anything that could escape the repo."""
    if not isinstance(path, str) or not path or "\x00" in path:
        raise PathError("bad path: {!r}".format(path))
    p = path.replace("\\", "/")
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        raise PathError("absolute path: " + path)
    p = posixpath.normpath(p)
    if p == "." or p.startswith("../") or p == "..":
        raise PathError("path leaves the repo: " + path)
    return p


@lru_cache(maxsize=4096)
def _compile(pattern: str) -> "re.Pattern[str]":
    pat = pattern.strip()
    directory = pat.endswith("/")
    pat = pat.rstrip("/")
    anchored = pat.startswith("/") or "/" in pat
    pat = pat.lstrip("/")
    out = []
    i = 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    body = "".join(out)
    prefix = "" if anchored else "(?:.*/)?"
    # A directory pattern matches everything below it; a plain pattern also
    # matches a directory of that name and everything below it, as in git.
    suffix = "/.*" if directory else "(?:/.*)?"
    return re.compile("^" + prefix + body + suffix + "$")


def matches(path: str, pattern: str) -> bool:
    return bool(_compile(pattern).match(normalize(path)))


def first_match(path: str, patterns: Iterable[str]) -> Optional[str]:
    p = normalize(path)
    for pattern in patterns:
        if _compile(pattern).match(p):
            return pattern
    return None


def matching(paths: Iterable[str], patterns: Iterable[str]) -> List[str]:
    patterns = list(patterns)
    return sorted({normalize(p) for p in paths if first_match(p, patterns)})
