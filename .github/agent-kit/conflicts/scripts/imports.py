"""Which lines of a source file are import statements. Line numbers are 1-based.

Covers Python (including parenthesised multi-line imports), JavaScript and TypeScript
(import / require), Go (single and block imports), Java, Kotlin, Scala, C#, Rust and C/C++.
Other languages have no import lines, so nothing there counts as import-only.
"""
import re

_EXT = {
    ".py": "py", ".pyi": "py",
    ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js", ".ts": "js", ".tsx": "js",
    ".go": "go", ".java": "java", ".kt": "java", ".kts": "java", ".scala": "java",
    ".cs": "cs", ".rs": "rs", ".c": "c", ".h": "c", ".cc": "c", ".cpp": "c", ".hpp": "c",
}

_PY = re.compile(r"^\s*(import\s+[\w.]|from\s+[\w.]+\s+import\b)")
_JS = re.compile(r"""^\s*(import\b.*\bfrom\s+['"]|import\s+['"]|(const|let|var)\s+[\w{}\s,:]+=\s*require\(['"][^'"]+['"]\)\s*;?\s*$|export\s+(\*|\{[^}]*\})\s+from\s+['"])""")
_JAVA = re.compile(r"^\s*import\s+(static\s+)?[\w.*]+\s*;?\s*$")
_CS = re.compile(r"^\s*using\s+(static\s+)?[\w.=\s]+;\s*$")
_RS = re.compile(r"^\s*(pub\s+)?use\s+[\w:{}*,\s]+;\s*$")
_C = re.compile(r"^\s*#\s*include\s*[<\"]")


def language(path):
    for ext, lang in _EXT.items():
        if path.endswith(ext):
            return lang
    return None


def import_lines(path, text):
    lang = language(path)
    found = set()
    if lang is None or text is None:
        return found
    lines = text.split("\n")
    open_block = False
    for number, line in enumerate(lines, 1):
        if lang == "py":
            if open_block:
                found.add(number)
                if ")" in line:
                    open_block = False
            elif _PY.match(line):
                found.add(number)
                if "(" in line and ")" not in line:
                    open_block = True
                elif line.rstrip().endswith("\\"):
                    open_block = True  # continued with a backslash; ends at the next line
        elif lang == "go":
            if open_block:
                found.add(number)
                if line.strip() == ")":
                    open_block = False
            elif re.match(r"^\s*import\s*\($", line):
                found.add(number)
                open_block = True
            elif re.match(r'^\s*import\s+(\w+\s+)?"', line):
                found.add(number)
        elif lang == "js":
            if open_block:
                found.add(number)
                if re.search(r"""\bfrom\s+['"]""", line):
                    open_block = False
            elif _JS.match(line):
                found.add(number)
            elif re.match(r"^\s*(import|export)\s*(type\s*)?\{[^}]*$", line):
                found.add(number)
                open_block = True
        elif lang == "java" and _JAVA.match(line):
            found.add(number)
        elif lang == "cs" and _CS.match(line):
            found.add(number)
        elif lang == "rs" and _RS.match(line):
            found.add(number)
        elif lang == "c" and _C.match(line):
            found.add(number)
    return found


def is_import_text(path, line):
    """For a lone line with no file context (conflict regions)."""
    lang = language(path)
    if lang is None:
        return False
    return number_free_match(lang, line)


def number_free_match(lang, line):
    if lang == "py":
        return bool(_PY.match(line))
    if lang == "js":
        return bool(_JS.match(line))
    if lang == "go":
        return bool(re.match(r'^\s*(import\s+)?(\w+\s+)?"[^"]+"\s*$', line))
    return bool({"java": _JAVA, "cs": _CS, "rs": _RS, "c": _C}[lang].match(line))
