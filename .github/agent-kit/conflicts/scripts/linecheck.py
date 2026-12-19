"""P3.7 trivial-conflict checks on the resolved lines:

  1. At least one test executes each resolved line (statement-level, like the changed-line
     coverage gate in gates/test-quality). Python is traced here with sys.settrace; JavaScript
     and TypeScript run by Node use Node's built-in V8 coverage; other languages need
     `policy.coverage_command`, and without one the conflict goes to a human.
  2. Every one-token mutant of each resolved line is noticed by a test. A surviving mutant
     sends the conflict to a human.

The tests run in a scratch copy of the resolved tree, so the caller's checkout is never changed.
"""
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse

from common import ToolError

MAX_MUTANTS_PER_LINE = 3
TRACE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_trace")
COPY_IGNORE = shutil.ignore_patterns(".git", "node_modules", ".venv", "__pycache__")


def run_tests(command, cwd, env=None, timeout=900):
    full = dict(os.environ)
    full["PATH"] = os.path.dirname(sys.executable) + os.pathsep + full.get("PATH", "")
    full["PYTHONDONTWRITEBYTECODE"] = "1"  # stale .pyc must never mask a mutant
    if env:
        full.update(env)
    try:
        done = subprocess.run(command, shell=True, cwd=cwd, env=full, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "timed out"
    return done.returncode, done.stdout[-2000:]


# Executed lines --------------------------------------------------------------------

def statement_span(source, line):
    """Lines that count as `line` having run: the innermost simple statement holding it,
    or a compound statement's header."""
    tree = ast.parse(source)
    best = None
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt):
            continue
        end = getattr(node, "end_lineno", node.lineno)
        body = getattr(node, "body", None)
        if isinstance(body, list) and body:
            end = body[0].lineno - 1
        if node.lineno <= line <= end:
            if best is None or (node.lineno >= best[0] and end <= best[1]):
                best = (node.lineno, end)
    return set(range(best[0], best[1] + 1)) if best else {line}


def executed_python(root, command, targets):
    """targets: {relpath: [lines]}. Returns {relpath: {line: bool}}."""
    out_dir = tempfile.mkdtemp(prefix="conflicts-trace-")
    try:
        abs_targets = {os.path.realpath(os.path.join(root, p)): p for p in targets}
        env = {"PYTHONPATH": TRACE_DIR + os.pathsep + root + (
                   os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
               "CONFLICTS_TRACE_TARGETS": json.dumps(sorted(abs_targets)),
               "CONFLICTS_TRACE_OUT": out_dir}
        code, tail = run_tests(command, root, env)
        if code != 0:
            raise ToolError("tests fail on the resolved tree before any mutation: %s" % tail[-400:])
        seen = {}
        for name in os.listdir(out_dir):
            with open(os.path.join(out_dir, name), encoding="utf-8") as handle:
                for path, lines in json.load(handle).items():
                    seen.setdefault(os.path.realpath(path), set()).update(lines)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
    result = {}
    for abs_path, rel in abs_targets.items():
        with open(abs_path, encoding="utf-8") as handle:
            source = handle.read()
        ran = seen.get(abs_path, set())
        result[rel] = {line: bool(statement_span(source, line) & ran) for line in targets[rel]}
    return result


NODE_EXT = (".js", ".cjs", ".mjs", ".ts", ".cts", ".mts")


def _line_offsets(source):
    """For each 1-based line, the offset of its first non-blank character (or line start)."""
    offsets, pos = {}, 0
    for number, line in enumerate(source.split("\n"), 1):
        stripped = len(line) - len(line.lstrip())
        offsets[number] = pos + (stripped if stripped < len(line) else 0)
        pos += len(line) + 1
    return offsets


def executed_node(root, command, targets):
    """Node's built-in V8 block coverage (NODE_V8_COVERAGE). Works for .js and for .ts run by
    Node's own type stripping, which keeps offsets. A file Node never loaded counts as not run.
    A line runs if the innermost covered range holding its first character has a count above 0."""
    out_dir = tempfile.mkdtemp(prefix="conflicts-v8-")
    try:
        code, tail = run_tests(command, root, {"NODE_V8_COVERAGE": out_dir})
        if code is None or code != 0:
            raise ToolError("tests fail on the resolved tree before any mutation: %s" % (tail or "")[-400:])
        wanted = {os.path.realpath(os.path.join(root, p)): p for p in targets}
        per_file = {rel: [] for rel in targets}  # one list of ranges per process that loaded it
        for name in os.listdir(out_dir):
            if not name.endswith(".json"):
                continue
            with open(os.path.join(out_dir, name), encoding="utf-8") as handle:
                data = json.load(handle)
            for script in data.get("result", []):
                url = script.get("url", "")
                if not url.startswith("file://"):
                    continue
                path = os.path.realpath(urllib.parse.unquote(url[len("file://"):]))
                if path in wanted:
                    ranges = [r for f in script.get("functions", []) for r in f.get("ranges", [])]
                    per_file[wanted[path]].append(ranges)
    except ValueError as error:
        raise ToolError("V8 coverage output is not JSON: %s" % error)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
    result = {}
    for rel, lines in targets.items():
        with open(os.path.join(root, rel), encoding="utf-8") as handle:
            offsets = _line_offsets(handle.read())
        result[rel] = {}
        for line in lines:
            offset, ran = offsets[line], False
            for ranges in per_file[rel]:
                holding = [r for r in ranges if r["startOffset"] <= offset < r["endOffset"]]
                if holding:
                    inner = min(holding, key=lambda r: r["endOffset"] - r["startOffset"])
                    ran = ran or inner["count"] > 0
            result[rel][line] = ran
    return result


def executed_external(root, command, coverage_command, targets):
    """coverage_command must write JSON {relpath: [executed lines]} to the path in
    $CONFLICTS_COVERAGE_OUT after running the tests."""
    fd, out = tempfile.mkstemp(prefix="conflicts-cov-", suffix=".json")
    os.close(fd)
    try:
        code, tail = run_tests(coverage_command, root, {"CONFLICTS_COVERAGE_OUT": out})
        if code != 0:
            raise ToolError("coverage command failed: %s" % tail[-400:])
        with open(out, encoding="utf-8") as handle:
            data = json.load(handle)
    except ValueError as error:
        raise ToolError("coverage output is not JSON: %s" % error)
    finally:
        os.unlink(out)
    return {rel: {line: line in set(data.get(rel, [])) for line in lines} for rel, lines in targets.items()}


# Mutants ---------------------------------------------------------------------------

_SWAPS = [(r"==", "!="), (r"!=", "=="), (r"<=", ">"), (r">=", "<"), (r"(?<![<>=-])<(?![<=])", ">="),
          (r"(?<![<>=-])>(?![>=])", "<="), (r"\bTrue\b", "False"), (r"\bFalse\b", "True"),
          (r"\btrue\b", "false"), (r"\bfalse\b", "true"), (r"\band\b", "or"), (r"\bor\b", "and"),
          (r"(?<![+\-*/=<>!])\+(?![+=])", "-"), (r"(?<![+\-*/=<>!e])-(?![-=>])", "+")]
_STRING = re.compile(r"""(["'])((?:\\.|(?!\1).)*)\1""")
_NUMBER = re.compile(r"(?<![\w.])(\d+)(?![\w.])")
_IMPORT_NAME = re.compile(r"^(\s*(?:from\s+[\w.]+\s+import\s+|import\s+))([A-Za-z_]\w*)")


def _code_spans(line):
    """Index ranges outside string literals and comments."""
    spans, last = [], 0
    for match in _STRING.finditer(line):
        spans.append((last, match.start()))
        last = match.end()
    tail = line[last:]
    hash_at = tail.find("#")
    spans.append((last, last + hash_at if hash_at >= 0 else len(line)))
    return spans


def mutants_for_line(line):
    found = []
    match = _IMPORT_NAME.match(line)
    if match:
        found.append(("import %s -> %s_mutant" % (match.group(2), match.group(2)),
                      line[:match.end(1)] + match.group(2) + "_mutant" + line[match.end(2):]))
    spans = _code_spans(line)
    for pattern, replacement in _SWAPS:
        for lo, hi in spans:
            hit = re.compile(pattern).search(line, lo, hi)
            if hit:
                found.append(("%s -> %s" % (hit.group(0), replacement),
                              line[:hit.start()] + replacement + line[hit.end():]))
                break
    for lo, hi in spans:
        hit = _NUMBER.search(line, lo, hi)
        if hit:
            found.append(("%s -> %d" % (hit.group(1), int(hit.group(1)) + 1),
                          line[:hit.start()] + str(int(hit.group(1)) + 1) + line[hit.end():]))
            break
    if not match:
        hit = _STRING.search(line)
        if hit:
            found.append(("string %s changed" % hit.group(0)[:30],
                          line[:hit.end() - 1] + "_mutant" + line[hit.end() - 1:]))
    unique, seen = [], set()
    for desc, text in found:
        if text != line and text not in seen:
            seen.add(text)
            unique.append((desc, text))
    return unique[:MAX_MUTANTS_PER_LINE]


def _valid(path, text):
    if path.endswith(NODE_EXT) and shutil.which("node"):
        fd, tmp = tempfile.mkstemp(suffix=os.path.splitext(path)[1])
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            done = subprocess.run(["node", "--check", tmp], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            return done.returncode == 0
        finally:
            os.unlink(tmp)
    if not path.endswith(".py"):
        return True  # no parser here for other languages; a syntax error counts as killed
    try:
        compile(text, path, "exec")
        return True
    except SyntaxError:
        return False


def verify_lines(tree_dir, cfg, targets):
    """targets: {relpath: [line numbers]} in the resolved tree. Returns a result dict; ok is
    True only if every line ran under a test and every valid mutant was killed."""
    command = cfg["policy"]["test_command"]
    work = tempfile.mkdtemp(prefix="conflicts-verify-")
    root = os.path.join(work, "tree")
    try:
        shutil.copytree(tree_dir, root, ignore=COPY_IGNORE, symlinks=True)
        py = {p: l for p, l in targets.items() if p.endswith(".py")}
        node = {p: l for p, l in targets.items() if p.endswith(NODE_EXT)} \
            if cfg["policy"].get("node_coverage", True) and shutil.which("node") else {}
        other = {p: l for p, l in targets.items() if not p.endswith(".py") and p not in node}
        executed = executed_python(root, command, py) if py else {}
        if node:
            executed.update(executed_node(root, command, node))
        if other:
            coverage_command = cfg["policy"].get("coverage_command")
            if not coverage_command:
                for rel, lines in other.items():
                    executed[rel] = {line: None for line in lines}
            else:
                executed.update(executed_external(root, command, coverage_command, other))
        lines_out, ok = [], True
        for rel, lines in sorted(targets.items()):
            path = os.path.join(root, rel)
            with open(path, encoding="utf-8") as handle:
                original = handle.read()
            file_lines = original.split("\n")
            for number in lines:
                text = file_lines[number - 1]
                item = {"path": rel, "line": number, "text": text, "executed": executed[rel][number],
                        "mutants": []}
                for desc, mutated in mutants_for_line(text):
                    new_lines = list(file_lines)
                    new_lines[number - 1] = mutated
                    new_text = "\n".join(new_lines)
                    if not _valid(rel, new_text):
                        continue
                    with open(path, "w", encoding="utf-8") as handle:
                        handle.write(new_text)
                    try:
                        code, _tail = run_tests(command, root)
                    finally:
                        with open(path, "w", encoding="utf-8") as handle:
                            handle.write(original)
                    item["mutants"].append({"change": desc, "killed": code != 0})
                if item["executed"] is None:
                    item["problem"] = "no coverage for this language; set policy.coverage_command"
                elif not item["executed"]:
                    item["problem"] = "no test executes this line"
                elif not item["mutants"]:
                    item["problem"] = "no valid one-token mutant; cannot show a test checks it"
                elif not all(m["killed"] for m in item["mutants"]):
                    item["problem"] = "a one-token change here passes every test"
                if "problem" in item:
                    ok = False
                lines_out.append(item)
        return {"ok": ok, "lines": lines_out, "route": "agent-may-resolve" if ok else "human"}
    finally:
        shutil.rmtree(work, ignore_errors=True)
