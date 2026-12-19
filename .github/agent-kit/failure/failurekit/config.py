"""Loads failure/config JSON. Read from the base branch, never from the PR."""
from __future__ import annotations

import copy
import json
import os
import re
from typing import Any, Dict, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE = os.path.join(os.path.dirname(HERE), "config", "failure-config.example.json")

KINDS = frozenset({
    "lint", "format", "static-analysis", "typecheck", "compile", "build", "unit-test",
    "integration-test", "e2e-test", "test-quality", "security-scan", "dependency-install", "gate",
})
# Only kinds a tool name identifies unambiguously. A test runner can run unit or
# integration tests, so test kinds must come from the job_kinds map.
TOOL_KINDS = {
    "eslint": "lint", "ruff": "lint", "flake8": "lint", "golangci-lint": "lint",
    "prettier": "format", "black": "format",
    "mypy": "typecheck", "pyright": "typecheck", "tsc": "typecheck",
}


class ConfigError(ValueError):
    pass


def load(path: Optional[str] = None, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    with open(path or EXAMPLE, encoding="utf-8") as fh:
        cfg = json.load(fh)
    if overrides:
        cfg = merge(cfg, overrides)
    validate(cfg)
    return cfg


def merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def validate(cfg: Dict[str, Any]) -> None:
    if cfg.get("version") != 1:
        raise ConfigError("config version must be 1")
    for name, kind in cfg.get("job_kinds", {}).items():
        if not name.startswith("_") and kind not in KINDS | {"multi"}:
            raise ConfigError("unknown job kind {!r} for job {!r}".format(kind, name))
    for pattern, kind in (cfg.get("step_kinds") or {}).items():
        # A gate is identified by its job or check name, never by a step name.
        if not pattern.startswith("_") and (kind not in KINDS or kind == "gate"):
            raise ConfigError("step kind {!r} for {!r} is not allowed".format(kind, pattern))
    fl = cfg.get("fix_loop", {})
    from .classifier import FIX_LOOP_TYPES  # avoid a cycle at import time
    extra = set(fl.get("allowlist", [])) - FIX_LOOP_TYPES
    if extra:
        raise ConfigError("allowlist may only name fix-loop rows of the routing table: " + ", ".join(sorted(extra)))
    for key in ("pr_attempt_cap", "per_failure_attempt_cap"):
        if not isinstance(fl.get(key), int) or fl[key] < 0:
            raise ConfigError("fix_loop.{} must be a non-negative integer".format(key))
    # The plan's caps are maxima: a config may lower them, never raise them.
    if fl["pr_attempt_cap"] > 3 or fl["per_failure_attempt_cap"] > 2:
        raise ConfigError("attempt caps may not exceed the plan's 3 per PR and 2 per failure")
    if not isinstance(fl.get("claims_command"), list) or not fl["claims_command"]:
        raise ConfigError("fix_loop.claims_command must be a non-empty argv list")
    if not cfg.get("protected_paths"):
        raise ConfigError("protected_paths must not be empty")


def job_kind(cfg: Dict[str, Any], job_name: str, tool: Optional[str], step_name: Optional[str] = None) -> str:
    """Kind from config, by job name; for a job mapped to "multi" or not mapped,
    by the failing step's name (`step_kinds`, glob patterns); then by tool."""
    import fnmatch
    kind = cfg.get("job_kinds", {}).get(job_name)
    if kind and kind != "multi":
        return kind
    for pattern, step_kind in (cfg.get("step_kinds") or {}).items():
        if not pattern.startswith("_") and step_name and fnmatch.fnmatchcase(step_name, pattern):
            return step_kind
    return TOOL_KINDS.get(tool or "", "unknown")


_RULE_LINE = re.compile(r"^\s{2}([a-z0-9-]+):\s*\{([^}]*)\}")


def tamper_test_edit_rules_blocking(rules_yml_text: str) -> bool:
    """True only if every P2.2 test-and-fixture-edits rule is in block mode.

    Reads the one-line-per-rule format of gates/tamper/rules.yml without a YAML
    library. Any rule it cannot read counts as not blocking.
    """
    found = 0
    for line in rules_yml_text.splitlines():
        m = _RULE_LINE.match(line)
        if not m:
            continue
        fields = dict(
            (k.strip(), v.strip()) for k, v in (part.split(":", 1) for part in m.group(2).split(",") if ":" in part)
        )
        if fields.get("category") != "test-and-fixture-edits":
            continue
        found += 1
        if fields.get("mode") != "block":
            return False
    return found > 0


def unit_tests_fixable(cfg: Dict[str, Any], rules_yml_text: Optional[str] = None) -> bool:
    """The config flag must say yes, and if the rules file is given it must agree."""
    if cfg.get("fix_loop", {}).get("unit_tests_fixable_p22_test_edit_rules_blocking") is not True:
        return False
    if rules_yml_text is not None and not tamper_test_edit_rules_blocking(rules_yml_text):
        return False
    return True
