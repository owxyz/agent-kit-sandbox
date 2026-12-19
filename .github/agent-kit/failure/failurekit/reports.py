"""Parsers for machine-readable tool output, into the classifier's `report` shape.

Every file parsed here was written inside a PR's job, where PR code runs, so it
is untrusted. The parsers only turn it into structure and refuse anything
malformed. Whether a report is believed at all is decided in collector.py,
which cross-checks it against the Jobs API.

Formats: eslint-json, ruff-json, mypy-json, tsc-text, file-list, junit-xml,
pytest-json, jest-json, vitest-json, sarif, npm-json, pip-result.
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, List, Optional

from . import paths


class ReportError(ValueError):
    pass


class Report:
    def __init__(self, fmt: str):
        self.format = fmt
        self.diagnostics: List[Dict[str, Any]] = []
        self.tests: List[Dict[str, Any]] = []
        self.missing_modules: List[Dict[str, Any]] = []
        self.error_codes: List[str] = []
        self.env: List[str] = []
        self.infra: List[str] = []
        self.snapshot_mismatch = False

    def failures(self) -> int:
        failed_tests = sum(1 for t in self.tests if t["outcome"] in ("failed", "error"))
        return (len([d for d in self.diagnostics if d.get("severity") != "warning"]) + failed_tests
                + len(self.missing_modules) + len(self.error_codes) + len(self.env) + len(self.infra))

    def to_report(self) -> Dict[str, Any]:
        return {
            "diagnostics": [{k: v for k, v in d.items() if k != "severity"} for d in self.diagnostics if d.get("severity") != "warning"],
            "tests": [{k: v for k, v in t.items() if k != "quarantine_key"} for t in self.tests],
            "missing_modules": self.missing_modules,
        }


# Workspace roots that tools print as absolute paths. Stripped, then the rest
# must be a clean repo-relative path or the report is refused.
WORKSPACE = re.compile(r"^(?:/home/runner/work/[^/]+/[^/]+/|/__w/[^/]+/[^/]+/|/github/workspace/|[A-Za-z]:[\\/]a[\\/][^\\/]+[\\/][^\\/]+[\\/])")
MAX_ITEMS = 5000


def repo_path(raw: Any, roots: Optional[List[str]] = None) -> str:
    if not isinstance(raw, str) or not raw:
        raise ReportError("missing file path")
    p = raw.replace("\\", "/")
    if p.startswith("file://"):
        p = p[len("file://"):]
    for root in roots or []:
        if root and p.startswith(root.rstrip("/") + "/"):
            p = p[len(root.rstrip("/")) + 1:]
            break
    else:
        p = WORKSPACE.sub("", p)
    try:
        return paths.normalize(p)
    except paths.PathError as exc:
        raise ReportError(str(exc))


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ReportError("not valid JSON: {}".format(str(exc)[:100]))


def _cap(items: List[Any]) -> List[Any]:
    if not isinstance(items, list):
        raise ReportError("expected a list")
    if len(items) > MAX_ITEMS:
        raise ReportError("too many entries")
    return items


def _int(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


# ---------------------------------------------------------------------------
# Lint and format


def eslint_json(text: str, roots=None) -> Report:
    r = Report("eslint-json")
    for f in _cap(_json(text)):
        if not isinstance(f, dict) or not isinstance(f.get("messages"), list):
            raise ReportError("eslint: file entry without messages")
        path = repo_path(f.get("filePath"), roots)
        for m in _cap(f["messages"]):
            sev = m.get("severity")
            if sev not in (1, 2):
                raise ReportError("eslint: bad severity")
            rule = m.get("ruleId") or ("parse-error" if m.get("fatal") else None)
            if rule is None:
                raise ReportError("eslint: message without ruleId")
            r.diagnostics.append({"file": path, "line": _int(m.get("line")), "rule": str(rule),
                                  "severity": "error" if sev == 2 else "warning",
                                  **({"category": "security"} if str(rule).startswith("security/") else {})})
    return r


def ruff_json(text: str, roots=None) -> Report:
    r = Report("ruff-json")
    for d in _cap(_json(text)):
        if not isinstance(d, dict):
            raise ReportError("ruff: entry is not an object")
        code = d.get("code")
        loc = d.get("location") or {}
        if code is None:
            code = "syntax-error"  # ruff reports parse errors with a null code
        # Bandit-derived S rules are security rules, which the security row owns.
        cat = {"category": "security"} if re.match(r"^S\d{3}$", str(code)) else {}
        r.diagnostics.append({"file": repo_path(d.get("filename"), roots), "line": _int(loc.get("row")), "rule": str(code), **cat})
    return r


def file_list(text: str, roots=None) -> Report:
    """`prettier --list-different`, `black --check` (after filtering), `ruff format --check`."""
    r = Report("file-list")
    for line in _cap([l for l in text.splitlines() if l.strip()]):
        line = re.sub(r"^(?:Would reformat: |would reformat |\[warn\] )", "", line.strip())
        if line.startswith(("Checking formatting", "Code style issues", "Oh no", "All done", "1 file", "files would")) or re.match(r"^\d+ files? ", line):
            continue
        r.diagnostics.append({"file": repo_path(line, roots), "line": None, "rule": "format"})
    return r


# ---------------------------------------------------------------------------
# Types and compile

MYPY_MISSING = re.compile(r'^(?:Cannot find implementation or library stub for module named|Library stubs not installed for) "([\w.]+)"')


def mypy_json(text: str, roots=None) -> Report:
    """mypy --output json (1.11+): one JSON object per line."""
    r = Report("mypy-json")
    for line in _cap([l for l in text.splitlines() if l.strip()]):
        d = _json(line)
        if not isinstance(d, dict) or "file" not in d:
            raise ReportError("mypy: line is not a diagnostic")
        sev = d.get("severity")
        if sev == "note":
            continue
        path = repo_path(d["file"], roots)
        code = d.get("code") or "error"
        m = MYPY_MISSING.match(str(d.get("message", "")))
        if code in ("import-not-found", "import") and m:
            r.missing_modules.append({"name": m.group(1).split(".")[0], "file": path, "line": _int(d.get("line")), "ecosystem": "pypi"})
            continue
        r.diagnostics.append({"file": path, "line": _int(d.get("line")), "rule": str(code)})
    return r


TSC_LINE = re.compile(r"^(?P<file>[^\s(][^(]*)\((?P<line>\d+),(?P<col>\d+)\): (?P<sev>error|warning) (?P<code>TS\d+): (?P<msg>.*)$")
TSC_GLOBAL = re.compile(r"^(?:error|warning) (TS\d+): ")
TSC_MISSING = re.compile(r"^Cannot find module '([^']+)'")


def tsc_text(text: str, roots=None) -> Report:
    """`tsc --pretty false` output. tsc has no JSON reporter; each line is strict."""
    r = Report("tsc-text")
    for line in _cap([l for l in text.splitlines() if l.strip()]):
        if line.startswith("  "):
            continue  # continuation of the previous message
        m = TSC_LINE.match(line)
        if not m:
            if TSC_GLOBAL.match(line):
                r.env.append("ci-config-error")  # e.g. TS5023 unknown compiler option
                continue
            raise ReportError("tsc: unrecognised line")
        path = repo_path(m.group("file"), roots)
        mm = TSC_MISSING.match(m.group("msg"))
        if m.group("code") == "TS2307" and mm and not mm.group(1).startswith("."):
            name = mm.group(1)
            name = "/".join(name.split("/")[:2]) if name.startswith("@") else name.split("/")[0]
            r.missing_modules.append({"name": name, "file": path, "line": int(m.group("line")), "ecosystem": "npm"})
            continue
        r.diagnostics.append({"file": path, "line": int(m.group("line")), "rule": m.group("code"),
                              "severity": m.group("sev")})
    r.env = sorted(set(r.env))
    return r


# ---------------------------------------------------------------------------
# Tests


def _safe_xml(text: str) -> ET.Element:
    if re.search(r"<!(?:DOCTYPE|ENTITY)", text, re.I):
        raise ReportError("XML with a DOCTYPE or ENTITY is refused")
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        raise ReportError("not valid XML: {}".format(exc))


def junit_xml(text: str, roots=None) -> Report:
    r = Report("junit-xml")
    root = _safe_xml(text)
    if root.tag not in ("testsuites", "testsuite"):
        raise ReportError("junit: root must be testsuites or testsuite")
    cases = root.iter("testcase")
    count = 0
    for case in cases:
        count += 1
        if count > MAX_ITEMS:
            raise ReportError("too many entries")
        name, cls = case.get("name"), case.get("classname") or ""
        if not name:
            raise ReportError("junit: testcase without name")
        file_attr = case.get("file")
        f = repo_path(file_attr, roots) if file_attr else None
        if case.find("failure") is not None:
            outcome = "failed"
        elif case.find("error") is not None:
            outcome = "error"
        elif case.find("skipped") is not None:
            outcome = "skipped"
        else:
            outcome = "passed"
        t = {"id": "{}::{}".format(cls, name) if cls else name, "file": f, "outcome": outcome}
        if f:
            module = f[:-3].replace("/", ".") if f.endswith(".py") else None
            inner = cls[len(module) + 1:] if module and cls.startswith(module + ".") else ""
            t["quarantine_key"] = "{}::{}{}".format(f, inner + "::" if inner else "", name)
        r.tests.append(t)
    if count == 0:
        raise ReportError("junit: no testcases")
    return r


def pytest_json(text: str, roots=None) -> Report:
    """pytest-json-report (`--json-report`)."""
    r = Report("pytest-json")
    data = _json(text)
    if not isinstance(data, dict) or not isinstance(data.get("tests"), list):
        raise ReportError("pytest-json: no tests list")
    for t in _cap(data["tests"]):
        nodeid = t.get("nodeid")
        if not isinstance(nodeid, str) or not nodeid:
            raise ReportError("pytest-json: test without nodeid")
        outcome = {"passed": "passed", "failed": "failed", "error": "error", "skipped": "skipped",
                   "xfailed": "passed", "xpassed": "failed"}.get(t.get("outcome"))
        if outcome is None:
            raise ReportError("pytest-json: unknown outcome")
        f = repo_path(nodeid.split("::")[0], roots)
        r.tests.append({"id": nodeid, "file": f, "outcome": outcome,
                        "quarantine_key": f + nodeid[len(nodeid.split("::")[0]):]})
    for c in data.get("collectors") or []:
        if c.get("outcome") == "failed":
            nodeid = c.get("nodeid") or ""
            f = repo_path(nodeid.split("::")[0], roots) if nodeid else None
            r.tests.append({"id": nodeid or "(collection)", "file": f, "outcome": "error"})
    return r


def jest_json(text: str, roots=None, fmt: str = "jest-json") -> Report:
    """jest --json and vitest --reporter=json (vitest writes the same shape)."""
    r = Report(fmt)
    data = _json(text)
    if not isinstance(data, dict) or not isinstance(data.get("testResults"), list):
        raise ReportError("{}: no testResults".format(fmt))
    snap = data.get("snapshot") or {}
    r.snapshot_mismatch = bool(_int(snap.get("unmatched")) or _int(snap.get("filesUnmatched")))
    for f in _cap(data["testResults"]):
        path = repo_path(f.get("name"), roots)
        asserts = f.get("assertionResults")
        if not isinstance(asserts, list):
            raise ReportError("{}: file without assertionResults".format(fmt))
        if not asserts and f.get("status") == "failed":
            # The file failed to load or run: a suite-level error.
            r.tests.append({"id": path, "file": path, "outcome": "error"})
        for a in _cap(asserts):
            status = a.get("status")
            outcome = {"passed": "passed", "failed": "failed", "pending": "skipped", "skipped": "skipped",
                       "todo": "skipped", "disabled": "skipped"}.get(status)
            if outcome is None:
                raise ReportError("{}: unknown status".format(fmt))
            full = a.get("fullName") or a.get("title")
            r.tests.append({"id": "{} > {}".format(path, full), "file": path, "outcome": outcome,
                            "quarantine_key": "{}::{}".format(path, full)})
    if r.snapshot_mismatch:
        # The JSON doesn't say which test mismatched, so treat every failure as one.
        for t in r.tests:
            if t["outcome"] == "failed":
                t["snapshot"] = True
    return r


def vitest_json(text: str, roots=None) -> Report:
    return jest_json(text, roots, "vitest-json")


# ---------------------------------------------------------------------------
# SARIF


def sarif(text: str, roots=None, expect_tool: Optional[str] = None) -> Report:
    r = Report("sarif")
    data = _json(text)
    if not isinstance(data, dict) or not str(data.get("version", "")).startswith("2.1") or not isinstance(data.get("runs"), list):
        raise ReportError("sarif: not SARIF 2.1")
    for run in _cap(data["runs"]):
        driver = ((run.get("tool") or {}).get("driver") or {})
        name = driver.get("name")
        if expect_tool and str(name).lower() != expect_tool.lower():
            raise ReportError("sarif: tool is {!r}, expected {!r}".format(name, expect_tool))
        rules = {}
        for rule in driver.get("rules") or []:
            if isinstance(rule, dict) and rule.get("id"):
                rules[rule["id"]] = rule
        for res in _cap(run.get("results") or []):
            level = res.get("level") or ((rules.get(res.get("ruleId")) or {}).get("defaultConfiguration") or {}).get("level") or "warning"
            if level not in ("error", "warning", "note", "none"):
                raise ReportError("sarif: bad level")
            if level in ("note", "none"):
                continue
            locs = res.get("locations") or []
            if not locs:
                raise ReportError("sarif: result without a location")
            phys = (locs[0] or {}).get("physicalLocation") or {}
            uri = (phys.get("artifactLocation") or {}).get("uri")
            line = _int((phys.get("region") or {}).get("startLine"))
            rule_id = res.get("ruleId") or (res.get("rule") or {}).get("id")
            if not rule_id:
                raise ReportError("sarif: result without ruleId")
            rule = rules.get(rule_id) or {}
            props = rule.get("properties") or {}
            tags = [str(t).lower() for t in props.get("tags") or []]
            security = ("security" in tags or "security-severity" in props
                        or (str(name).lower() == "ruff" and re.match(r"^S\d{3}$", str(rule_id)) is not None))
            r.diagnostics.append({"file": repo_path(uri, roots), "line": line, "rule": str(rule_id),
                                  "severity": "error" if level == "error" else "warning",
                                  **({"category": "security"} if security else {})})
    return r


# ---------------------------------------------------------------------------
# Package managers

NPM_CODES = {
    "ERESOLVE": ("error_codes", "ERESOLVE"),
    "ETARGET": ("error_codes", "dependency-resolution"),
    "E401": ("env", "registry-auth-failed"),
    "E403": ("env", "registry-auth-failed"),
    "ENEEDAUTH": ("env", "registry-auth-failed"),
    "EAUTHUNKNOWN": ("env", "registry-auth-failed"),
    "E429": ("infra", "rate-limit"),
    "ECONNRESET": ("infra", "network-error"),
    "ETIMEDOUT": ("infra", "network-error"),
    "ENOTFOUND": ("infra", "network-error"),
    "EAI_AGAIN": ("infra", "network-error"),
    "ECONNREFUSED": ("infra", "network-error"),
    "EBADENGINE": ("env", "tool-version"),
    "ENOTSUP": ("env", "tool-version"),
}


def _add(r: Report, where: str, code: str) -> None:
    lst = getattr(r, where)
    if code not in lst:
        lst.append(code)


def npm_json(text: str, roots=None) -> Report:
    """`npm ci --json` / `npm install --json` error object (npm 7+)."""
    r = Report("npm-json")
    data = _json(text)
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict) or not isinstance(err.get("code"), str):
        raise ReportError("npm-json: no error.code")
    hit = NPM_CODES.get(err["code"])
    if hit:
        _add(r, *hit)
    else:
        _add(r, "error_codes", "npm:" + err["code"][:40])  # recorded, never routed
    return r


PIP_CODES = {
    "ResolutionImpossible": ("error_codes", "ResolutionImpossible"),
    "no-matching-distribution": ("error_codes", "dependency-resolution"),
    "auth-failed": ("env", "registry-auth-failed"),
    "network-error": ("infra", "network-error"),
    "rate-limit": ("infra", "rate-limit"),
    "python-version": ("env", "tool-version"),
}


def pip_result(text: str, roots=None) -> Report:
    """The JSON written by templates/pip_result.py. pip itself has no JSON error output."""
    r = Report("pip-result")
    data = _json(text)
    if not isinstance(data, dict) or data.get("schema") != "pip-result/1" or not isinstance(data.get("codes"), list):
        raise ReportError("pip-result: wrong schema")
    if not isinstance(data.get("returncode"), int) or data["returncode"] == 0:
        raise ReportError("pip-result: pip did not fail")
    for c in _cap(data["codes"]):
        hit = PIP_CODES.get(c)
        _add(r, *(hit or ("error_codes", "pip:" + str(c)[:40])))
    return r


PARSERS: Dict[str, Callable[..., Report]] = {
    "eslint-json": eslint_json, "ruff-json": ruff_json, "file-list": file_list,
    "mypy-json": mypy_json, "tsc-text": tsc_text,
    "junit-xml": junit_xml, "pytest-json": pytest_json, "jest-json": jest_json, "vitest-json": vitest_json,
    "sarif": sarif, "npm-json": npm_json, "pip-result": pip_result,
}

# Which job kinds may carry each format. A report in any other kind's job is
# ignored: a PR cannot turn a test job into a lint job by writing a lint report.
FORMAT_KINDS = {
    "eslint-json": {"lint"}, "ruff-json": {"lint"}, "file-list": {"format"},
    "mypy-json": {"typecheck"}, "tsc-text": {"typecheck", "compile", "build"},
    "junit-xml": {"unit-test", "integration-test", "e2e-test"},
    "pytest-json": {"unit-test", "integration-test", "e2e-test"},
    "jest-json": {"unit-test", "integration-test", "e2e-test"},
    "vitest-json": {"unit-test", "integration-test", "e2e-test"},
    "sarif": {"static-analysis", "security-scan", "lint"},
    "npm-json": {"dependency-install", "build"}, "pip-result": {"dependency-install", "build"},
}

# Exit codes that mean "the tool ran and found problems". Any other non-zero
# code means the tool itself broke: a configuration problem for a person.
FINDINGS_EXIT = {
    "eslint-json": {1}, "ruff-json": {1}, "file-list": {1}, "mypy-json": {1}, "tsc-text": {1, 2},
    "junit-xml": None, "pytest-json": {1, 2}, "jest-json": {1}, "vitest-json": {1},
    "sarif": None, "npm-json": None, "pip-result": None,
}
TOOL_BROKE_EXIT = {"eslint-json": {2}, "ruff-json": {2}, "mypy-json": {2}, "pytest-json": {3, 4, 5}}


def parse(fmt: str, text: str, roots=None, **kw) -> Report:
    if fmt not in PARSERS:
        raise ReportError("unknown format " + fmt)
    return PARSERS[fmt](text, roots, **kw) if kw else PARSERS[fmt](text, roots)
