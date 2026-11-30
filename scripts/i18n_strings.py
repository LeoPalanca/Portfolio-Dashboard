#!/usr/bin/env python3
"""List the English text the dashboard shows, for the translation catalogs.

The page is translated in the browser (``static/i18n.js``) from catalogs keyed by
the English text exactly as it appears in a text node or attribute, with
whitespace collapsed. This finds that text:

* templates: text nodes and ``title``/``aria-label``/``placeholder``/``alt``;
* scripts: string and template literals, split at HTML tags; a run with
  ``${...}`` inside becomes a pattern with ``{0}``, ``{1}``... placeholders;
* the server: messages returned to the page (``jsonify`` errors, ``"message"``
  fields, update refusals), with f-string fields as placeholders.

Run ``python scripts/i18n_strings.py --missing it`` to list text a catalog
lacks; the test suite fails on the same list.
"""

from __future__ import annotations

import argparse
import json
import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ("templates/index.html", "templates/ibkr.html")
SCRIPTS = ("static/app.js", "static/ibkr.js", "static/personal-ledger.js")
SERVER = ("app.py", "src/portfolio_dashboard/self_update.py", "src/portfolio_dashboard/ibkr_monitor.py")
ATTRIBUTES = ("title", "aria-label", "placeholder", "alt")
MARK = "\x00"
TAG = re.compile(r"<[^<>]*>")
ATTRIBUTE_VALUE = re.compile(r'\b(?:title|aria-label|placeholder|alt)="([^"]*)"')
WORD = re.compile(r"[A-Za-z]{2,}")
# Text that is code rather than words: selectors, CSS, identifiers, paths, URLs.
CODE = re.compile(
    r"^[#.\[:](?=[\w-])|=>|\bvar\(--|[{};]\s*$|^[\w.-]+\.(?:js|css|json|csv|png|svg|html|py|toml)$|https?://|^[a-z]+(?:[-_][a-z0-9]+)+$"
    r"|^[a-z][a-zA-Z0-9]*$|^[A-Z0-9_]+$|^[a-z-]+:\s|^\w+\(|^--|\bdocument\.\w|\bwindow\.\w|\$\(|\)\s*[;{]"
)


def normalize(text: str) -> str:
    return " ".join(text.split())


def is_text(run: str) -> bool:
    slots = MARK in run or bool(re.search(r"\{\d+\}", run))
    # Placeholders read as "N" for the checks, so "{0}/{1} open shown" is not a path
    # and "{0} to {1}" is not a word that looks like a key.
    shape = normalize(re.sub(r"\{\d+\}", "N", run.replace(MARK, "N")))
    words = normalize(re.sub(r"\{\d+\}", " ", run.replace(MARK, " ")))
    if shape.startswith("/") or re.search(r'[\w-]+="', shape) or (" " not in shape and re.fullmatch(r"[\w.?&=-]*[-_][\w.?&=-]*", shape)):
        return False  # paths, HTML attributes, generated ids such as stats-{0}-sharpe
    return bool(WORD.search(words)) and not CODE.search(shape if slots else words)


class TemplateText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: set[str] = set()
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.skip += 1
        for name, value in attrs:
            if name in ATTRIBUTES and value and "{{" not in value and is_text(value):
                self.found.add(normalize(value))

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.skip = max(0, self.skip - 1)

    def handle_data(self, data: str) -> None:
        text = normalize(data)
        if not self.skip and text and "{{" not in text and "{%" not in text and is_text(text):
            self.found.add(text)


def template_strings(path: Path) -> set[str]:
    parser = TemplateText()
    parser.feed(path.read_text(encoding="utf-8"))
    return parser.found


def js_literals(source: str) -> list[list[str | None]]:
    """Each literal as parts: text, and None where a ``${...}`` sits. Nested templates come out on their own."""

    found: list[list[str | None]] = []
    i, n = 0, len(source)

    def template(start: int) -> int:
        parts: list[str | None] = []
        buffer: list[str] = []
        j = start
        while j < n:
            char = source[j]
            if char == "\\":
                buffer.append(source[j + 1] if j + 1 < n else "")
                j += 2
                continue
            if char == "`":
                parts.append("".join(buffer))
                found.append(parts)
                return j + 1
            if source.startswith("${", j):
                parts.append("".join(buffer))
                buffer = []
                parts.append(None)
                j = expression(j + 2)
                continue
            buffer.append(char)
            j += 1
        return j

    def expression(start: int) -> int:
        depth, j = 1, start
        while j < n and depth:
            char = source[j]
            if char in "'\"":
                j = quoted(j)
                continue
            if char == "`":
                j = template(j + 1)
                continue
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
            j += 1
        return j

    def quoted(start: int) -> int:
        quote, j, buffer = source[start], start + 1, []
        while j < n and source[j] != quote and source[j] != "\n":
            if source[j] == "\\":
                buffer.append(source[j + 1] if j + 1 < n else "")
                j += 2
                continue
            buffer.append(source[j])
            j += 1
        found.append(["".join(buffer)])
        return j + 1

    def regex_allowed(at: int) -> bool:
        """A "/" starts a regular expression after an operator or keyword, not after a value."""
        j = at - 1
        while j >= 0 and source[j] in " \t\r\n":
            j -= 1
        if j < 0 or source[j] in "(,=:[!&|?{};+-*%<>~^":
            return True
        word = re.search(r"[A-Za-z_$][\w$]*$", source[max(0, j - 10): j + 1])
        return bool(word) and word.group(0) in {"return", "typeof", "case", "in", "of"}

    def regex(start: int) -> int:
        j, in_class = start + 1, False
        while j < n and source[j] != "\n" and (in_class or source[j] != "/"):
            if source[j] == "\\":
                j += 1
            elif source[j] == "[":
                in_class = True
            elif source[j] == "]":
                in_class = False
            j += 1
        return j + 1

    while i < n:
        if source.startswith("//", i) and (i == 0 or source[i - 1] != ":"):
            end = source.find("\n", i)
            i = n if end < 0 else end
            continue
        if source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        char = source[i]
        if char in "'\"":
            i = quoted(i)
            continue
        if char == "`":
            i = template(i + 1)
            continue
        if char == "/" and regex_allowed(i):
            i = regex(i)
            continue
        i += 1
    return found


def runs(parts: list[str | None]) -> tuple[set[str], set[str]]:
    """Exact strings and patterns from one literal, split where HTML tags are."""

    joined = "".join(MARK if part is None else part for part in parts)
    strings: set[str] = set()
    patterns: set[str] = set()
    for value in ATTRIBUTE_VALUE.findall(joined):
        add_run(value, strings, patterns)
    for run in TAG.split(joined):
        add_run(run, strings, patterns)
    return strings, patterns


def add_run(run: str, strings: set[str], patterns: set[str]) -> None:
    if not is_text(run):
        return
    if MARK in run:
        counter = iter(range(100))
        pattern = normalize(re.sub(MARK, lambda _match: f"{{{next(counter)}}}", run))
        if re.sub(r"\{\d+\}", "", pattern).strip(" ·,.:;()/-—–"):
            patterns.add(pattern)
    else:
        strings.add(normalize(run))


PY_MESSAGE = re.compile(
    r'(?:"(?:error|message|note|detail|reason)":\s*|UpdateError\(|ValueError\()(f?)("(?:[^"\\]|\\.)+"|\'(?:[^\'\\]|\\.)+\')'
)


def server_strings(path: Path) -> tuple[set[str], set[str]]:
    strings: set[str] = set()
    patterns: set[str] = set()
    for prefix, literal in PY_MESSAGE.findall(path.read_text(encoding="utf-8")):
        text = literal[1:-1]
        if prefix:
            counter = iter(range(100))
            text = re.sub(r"\{[^{}]+\}", lambda _match, counter=counter: f"{{{next(counter)}}}", text)
            if re.search(r"\{\d+\}", text):
                if is_text(text):
                    patterns.add(normalize(text))
                continue
        if is_text(text):
            strings.add(normalize(text))
    return strings, patterns


def collect(root: Path = ROOT) -> dict[str, list[str]]:
    strings: set[str] = set()
    patterns: set[str] = set()
    for name in TEMPLATES:
        strings |= template_strings(root / name)
    for name in SCRIPTS:
        for parts in js_literals((root / name).read_text(encoding="utf-8")):
            found, shaped = runs(parts)
            strings |= found
            patterns |= shaped
    for name in SERVER:
        found, shaped = server_strings(root / name)
        strings |= found
        patterns |= shaped
    return {"strings": sorted(strings), "patterns": sorted(patterns)}


def catalog(language: str, root: Path = ROOT) -> dict:
    text = (root / "static" / "i18n" / f"{language}.js").read_text(encoding="utf-8")
    return json.loads(text[text.index("= {") + 2: text.rindex("}") + 1])


def missing(language: str, root: Path = ROOT) -> dict[str, list[str]]:
    """English text the catalog neither translates nor lists as kept in English."""

    found = collect(root)
    entries = catalog(language, root)
    known = set(entries.get("strings", {})) | set(entries.get("keep", []))
    shapes = {english for english, _translation in entries.get("patterns", [])} | set(entries.get("keep_patterns", []))
    return {
        "strings": [text for text in found["strings"] if text not in known],
        "patterns": [text for text in found["patterns"] if text not in shapes],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--missing", metavar="LANGUAGE", help="list text the LANGUAGE catalog lacks")
    arguments = parser.parse_args()
    result = missing(arguments.missing) if arguments.missing else collect()
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
