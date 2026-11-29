"""Every function the page scripts call by bare name is defined somewhere.

A call to a function that no longer exists only fails when its handler runs: the
broker filter once set its new state and then threw, so the chip looked dead and
every later click returned early. This scans the code (strings, template text,
regular expressions and comments removed) for ``name(`` calls and checks each name
is declared in the file, is a parameter, or is a browser global.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parent / "static"

KEYWORDS = frozenset(
    [
        "if",
        "for",
        "while",
        "switch",
        "catch",
        "return",
        "function",
        "typeof",
        "new",
        "await",
        "async",
        "super",
        "import",
        "in",
        "of",
        "do",
        "else",
        "with",
        "void",
        "delete",
        "throw",
        "yield",
    ]
)
BROWSER_GLOBALS = frozenset(
    [
        "Number",
        "String",
        "Boolean",
        "Array",
        "Object",
        "Math",
        "Date",
        "JSON",
        "Promise",
        "Set",
        "Map",
        "WeakMap",
        "WeakSet",
        "Symbol",
        "RegExp",
        "Error",
        "TypeError",
        "DOMException",
        "URLSearchParams",
        "URL",
        "Intl",
        "parseFloat",
        "parseInt",
        "isNaN",
        "isFinite",
        "encodeURIComponent",
        "decodeURIComponent",
        "fetch",
        "setTimeout",
        "clearTimeout",
        "setInterval",
        "clearInterval",
        "requestAnimationFrame",
        "cancelAnimationFrame",
        "alert",
        "confirm",
        "AbortController",
        "FormData",
        "Blob",
        "Event",
        "CustomEvent",
        "ResizeObserver",
        "IntersectionObserver",
        "MutationObserver",
        "getComputedStyle",
        "matchMedia",
        "structuredClone",
        "queueMicrotask",
        "atob",
        "btoa",
        "BigInt",
        "Headers",
        "Response",
        "Request",
        "FileReader",
        "Image",
        "Reflect",
        "Proxy",
        "Float64Array",
        "Uint8Array",
        "TextEncoder",
        "TextDecoder",
    ]
)
# A "/" after one of these starts a regular expression, not a division.
REGEX_AFTER = set("(,=:[!&|?{};+-*%<>~^") | {""}


def code_only(source: str) -> str:
    """The source with comments, string and regex literals, and template text blanked out."""

    out: list[str] = []
    i, n = 0, len(source)
    braces: list[int] = []  # brace depth at each open ${ ... } inside a template literal
    depth = 0

    def last_significant() -> str:
        for chunk in reversed(out):
            stripped = chunk.rstrip()
            if stripped:
                return stripped[-1]
        return ""

    def previous_word() -> str:
        match = re.search(r"([A-Za-z_$][\w$]*)\s*$", "".join(out[-8:]))
        return match.group(1) if match else ""

    def skip_template(start: int) -> int:
        """From inside a template literal, skip text up to its end or the next ``${``."""
        j = start
        while j < n:
            if source[j] == "\\":
                j += 2
                continue
            if source[j] == "`":
                return j + 1
            if source.startswith("${", j):
                return j
            j += 1
        return j

    while i < n:
        ch = source[i]
        if source.startswith("//", i):
            i = source.find("\n", i)
            i = n if i < 0 else i
            continue
        if source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = n if end < 0 else end + 2
            out.append(" ")
            continue
        if ch in "'\"":
            j = i + 1
            while j < n and source[j] != ch:
                j += 2 if source[j] == "\\" else 1
            out.append('""')
            i = j + 1
            continue
        if ch == "`":
            i = skip_template(i + 1)
            out.append('""')
            if source.startswith("${", i):
                braces.append(depth)
                depth += 1
                out.append("(")
                i += 2
            continue
        if ch == "/" and (last_significant() in REGEX_AFTER or previous_word() in {"return", "typeof", "case"}):
            j, in_class = i + 1, False
            while j < n and (in_class or source[j] != "/"):
                if source[j] == "\\":
                    j += 1
                elif source[j] == "[":
                    in_class = True
                elif source[j] == "]":
                    in_class = False
                j += 1
            j += 1
            while j < n and source[j].isalpha():
                j += 1
            out.append('""')
            i = j
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if braces and depth == braces[-1]:
                # The end of a ${ ... } expression: back inside the template literal.
                braces.pop()
                out.append(")")
                i = skip_template(i + 1)
                if source.startswith("${", i):
                    braces.append(depth)
                    depth += 1
                    out.append("(")
                    i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def undefined_calls(source: str) -> list[str]:
    code = code_only(source)
    called = set(re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*\(", code))
    defined = set(re.findall(r"\bfunction\s*\*?\s*([\w$]+)", code))
    defined |= set(re.findall(r"\b(?:const|let|var|class)\s+([\w$]+)", code))
    # ``let a, b = 1, c;``
    for names in re.findall(r"\b(?:let|var)\s+([^;\n]*)", code):
        defined |= set(re.findall(r"(?:^|,)\s*([A-Za-z_$][\w$]*)", names))
    # ``window.name = ...`` makes a global that bare calls reach.
    defined |= set(re.findall(r"\bwindow\.([\w$]+)\s*=(?!=)", code))
    for names in re.findall(r"\b(?:const|let|var)\s*[\[{]([^=]*)[\]}]\s*=", code):
        defined |= set(re.findall(r"[A-Za-z_$][\w$]*", names))
    for params in re.findall(r"\bfunction\s*[\w$]*\s*\(([^)]*)\)", code) + re.findall(r"\(([^()]*)\)\s*=>", code):
        defined |= set(re.findall(r"[A-Za-z_$][\w$]*", params))
    defined |= set(re.findall(r"([\w$]+)\s*=>", code))
    defined |= set(re.findall(r"\bcatch\s*\(\s*([\w$]+)", code))
    # Object-literal and class methods, ``name(args) {``, and their parameters.
    for name, params in re.findall(r"(?<![\w$.])([\w$]+)\s*\(([^()]*)\)\s*\{", code):
        defined |= {name, *re.findall(r"[A-Za-z_$][\w$]*", params)}
    return sorted(called - defined - KEYWORDS - BROWSER_GLOBALS)


class FrontendCallsTest(unittest.TestCase):
    def test_every_called_function_is_defined(self) -> None:
        scripts = sorted(STATIC.glob("*.js"))
        self.assertIn("app.js", {path.name for path in scripts})
        for path in scripts:
            with self.subTest(script=path.name):
                self.assertEqual(undefined_calls(path.read_text(encoding="utf-8")), [])

    def test_a_missing_function_is_reported(self) -> None:
        sample = """
        window.openSheet = function(id) { return id; };
        function shown(x) { openSheet(x); return `${x}: ${format(x)}`; }
        button.addEventListener("click", () => { state = pickDefault(); shown("Return (net)"); });
        const pattern = /total(\\d+)/g;
        """
        self.assertEqual(undefined_calls(sample), ["format", "pickDefault"])


if __name__ == "__main__":
    unittest.main()
