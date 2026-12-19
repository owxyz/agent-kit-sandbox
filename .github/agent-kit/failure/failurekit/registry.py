"""Registry lookups for the missing-dependency row (row 9): does this module exist?

Module names come from untrusted tool reports, so each is checked against the
ecosystem's name rules before it goes near a URL, and is URL-quoted.

Point the lookups at the internal mirror (P1.1's REPLACE_WITH_INTERNAL_REGISTRY_MIRROR),
not the public registries. "Exists" leads to a suggested patch adding the
package, so a same-named public package could be a typosquat. For Python, the
import name often differs from the package name (`yaml` is PyYAML), so only
names in `python_module_map` are looked up unless `python_same_name` is true.

Answers: True (exists), False (registry says no), None (unknown: error,
timeout, unsupported). Only True counts.
"""
from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any, Callable, Dict, Optional, Tuple

from .github_read import ReadError, urllib_transport

Transport = Callable[[str, str, Dict[str, str]], Tuple[int, Dict[str, str], bytes]]
NPM_NAME = re.compile(r"^(?:@[a-z0-9][a-z0-9._~-]{0,213}/)?[a-z0-9][a-z0-9._~-]{0,213}$")
PY_MODULE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
MAX_BODY = 20 * 2 ** 20
PY_DIST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$")


class RegistryLookup:
    def __init__(self, cfg: Dict[str, Any], transport: Transport = urllib_transport, max_lookups: int = 20):
        rc = (cfg.get("collector") or {}).get("registry") or {}
        self.npm = (rc.get("npm_url") or "").rstrip("/")
        self.pypi = (rc.get("pypi_url") or "").rstrip("/")
        self.module_map = dict(rc.get("python_module_map") or {})
        self.same_name = rc.get("python_same_name") is True
        self.workspace = set(rc.get("workspace_packages") or [])
        self.transport = transport
        self.left = max_lookups
        self.cache: Dict[Tuple[str, str], Optional[bool]] = {}

    def __call__(self, name: str, ecosystem: Optional[str]) -> Optional[bool]:
        key = (ecosystem or "", name)
        if key not in self.cache:
            self.cache[key] = self._lookup(name, ecosystem)
        return self.cache[key]

    def package_for(self, name: str, ecosystem: Optional[str]) -> Optional[str]:
        """The package a suggested patch would add, or None if it can't be named safely."""
        if ecosystem == "npm":
            return name if NPM_NAME.match(name) else None
        if ecosystem == "pypi":
            if not PY_MODULE.match(name):
                return None
            dist = self.module_map.get(name) or (name if self.same_name else None)
            return dist if dist and PY_DIST.match(dist) else None
        return None

    def _lookup(self, name: str, ecosystem: Optional[str]) -> Optional[bool]:
        if not isinstance(name, str):
            return None
        if name in self.workspace:
            return True
        pkg = self.package_for(name, ecosystem)
        if pkg is None:
            return None
        if ecosystem == "npm" and self.npm:
            url = "{}/{}".format(self.npm, urllib.parse.quote(pkg, safe="@"))
        elif ecosystem == "pypi" and self.pypi:
            url = "{}/{}/json".format(self.pypi, urllib.parse.quote(pkg, safe=""))
        else:
            return None
        if not url.startswith("https://") or self.left <= 0:
            return None
        self.left -= 1
        accept = "application/vnd.npm.install-v1+json; q=1.0, application/json; q=0.8" if ecosystem == "npm" else "application/json"
        try:
            status, _, body = self.transport("GET", url, {"Accept": accept, "User-Agent": "failure-collector"})
        except (OSError, ReadError, ValueError):
            return None
        if status == 404:
            return False
        if status != 200 or len(body) > MAX_BODY:
            return None
        try:
            data = json.loads(body.decode("utf-8"))
        except ValueError:
            return None
        if ecosystem == "npm":
            return isinstance(data, dict) and data.get("name") == pkg and bool(data.get("versions"))
        info = data.get("info") if isinstance(data, dict) else None
        return isinstance(info, dict) and _norm(info.get("name")) == _norm(pkg) and bool(data.get("releases") or data.get("urls"))


def _norm(name: Any) -> str:
    return re.sub(r"[-_.]+", "-", str(name)).lower()
