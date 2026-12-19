#!/usr/bin/env python3
"""Inventory check for the third-party material this site loads.

The site has no build step and no package manager. Its third-party code is
whatever the pages load from other hosts: scripts from npm CDNs and fonts
from Google Fonts. This script keeps a written inventory of that material in
step with the pages, so that a license scan of the inventory is a license
scan of the site.

``check`` reads every tracked file of the site and finds every address of
another host that appears anywhere in a page, script or stylesheet. It does
not try to recognise each way a browser can be told to load something.
Instead, every such address has to be accounted for:

- a plain hyperlink (an ``a`` element and the like) loads nothing and passes;
- a ``script`` or ``link`` element may load a file of an npm package that
  ``package.json`` and ``package-lock.json`` pin at that exact version, with
  an ``integrity`` value that matches the file in the pinned package, so a
  browser runs only the files of the packages whose licenses were scanned;
- a Google Fonts address may name families listed in ``third-party.toml``;
- anything else fails, unless ``third-party.toml`` acknowledges that address
  with a reason.

It also fails when the inventory lists something no page loads, when a
tracked file carries a license or copyright notice and is not listed as
third-party material, when a font file is tracked and not listed, and when a
tracked file is of a type it does not know how to read.

``collect`` writes the fonts and the listed third-party files in the format
the dependency license scanner reads, so their licenses are checked against
the same allow list as the npm packages.

What it cannot see: an address a script assembles while the page runs, and
third-party text, code or images copied into the site's own files without a
notice. It reads addresses and notices written out in the files.

Standard library only. Python 3.11 or later.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import platform
import re
import subprocess
import sys
import tomllib
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable, NamedTuple
from urllib.parse import parse_qsl, unquote, urlsplit

# How each kind of tracked file is read. A file of any other kind fails the
# check until it is added here or acknowledged in third-party.toml.
PAGE_SUFFIXES = (".html", ".htm", ".xhtml", ".svg", ".xml", ".md", ".markdown")
SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs")
STYLE_SUFFIXES = (".css",)
FONT_SUFFIXES = (".woff", ".woff2", ".ttf", ".otf", ".eot")
# Data and images: nothing a browser executes, and no addresses it follows.
DATA_SUFFIXES = (
    ".json", ".webmanifest", ".txt", ".csv",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico", ".pdf",
)
DATA_NAMES = ("CNAME", "LICENSE")

# A link element with one of these relations points at another page or only
# opens a connection; it loads nothing into this one.
_NAVIGATION_RELS = frozenset({
    "alternate", "author", "bookmark", "canonical", "dns-prefetch", "external",
    "help", "license", "me", "next", "nofollow", "noopener", "noreferrer",
    "preconnect", "prev", "search", "tag",
})

# The link relations for which a browser checks an integrity attribute.
_INTEGRITY_RELS = frozenset({"stylesheet", "preload", "modulepreload"})

# Attributes that only point at another page.
_HYPERLINK_ATTRS = {"a": ("href",), "area": ("href",), "form": ("action",)}

# Attributes that load a resource, by element.
_LOADING_ATTRS: dict[str, tuple[str, ...]] = {
    "script": ("src", "href", "xlink:href"),
    "img": ("src", "srcset"),
    "source": ("src", "srcset"),
    "video": ("src", "poster"),
    "audio": ("src",),
    "track": ("src",),
    "iframe": ("src",),
    "frame": ("src",),
    "embed": ("src",),
    "object": ("data",),
    "input": ("src",),
    "image": ("href", "xlink:href"),
    "use": ("href", "xlink:href"),
    "feimage": ("href", "xlink:href"),
}

_EXACT_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]+)?$")

# An address of another host, wherever it is written. Backslashes are turned
# into slashes before these run, as a browser does.
_SCHEME_ADDRESS_RE = re.compile(r"(?i)\b(https?:/*[^\s\"'`<>)]+)")
_RELATIVE_ADDRESS_RE = re.compile(r"[\"'`(=,]\s*(/{2,}[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+[^\s\"'`<>)]*)")
# A markdown link whose text holds no image and no other link.
_MARKDOWN_LINK_RE = re.compile(r"(?<![!\]])\[[^\[\]\n]*\]\(\s*<?((?:https?:)?//[^\s)>]+)")
_CONTROL_RE = re.compile(r"[\x00-\x20]+")
# Escapes a script or a stylesheet may use to spell a character. In each, the
# last alternative is "a backslash before any other character", which both
# languages read as that character.
_JS_ESCAPE_RE = re.compile(
    r"\\u\{([0-9a-fA-F]{1,6})\}|\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})|\\([0-7]{1,3})"
    r"|\\(\r?\n|[tnrfvb])|\\(.)", re.DOTALL)
_CSS_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\r\n\f]?|\\(\r?\n)|\\(.)", re.DOTALL)

# Identifiers that look like addresses and are never fetched.
_NAMESPACE_PREFIX = "http://www.w3.org/"

# A comment that marks a file as someone's licensed work.
_BANNER_RE = re.compile(
    r"/\*!|@license\b|@preserve\b|\bSPDX-License-Identifier\b"
    r"|\bcopyright\s*(?:\(c\)|©|&copy;|\d{4})|\(c\)\s*\d{4}|©\s*\d{4}"
    r"|\blicen[cs]ed\s+under\b|\breleased\s+under\b|\blicen[cs]e\s*:"
    r"|\b(?:MIT|BSD|Apache|ISC|GPL|LGPL|MPL|OFL|CC[- ]BY)[\w .-]{0,12}\s+licen[cs]e\b",
    re.IGNORECASE,
)


class Reference(NamedTuple):
    """One address of another host that a file contains."""

    url: str
    path: str
    line: int
    # Set for a script or link element where a browser enforces integrity:
    # the attribute's value ("" when the element has none) and whether the
    # element has a crossorigin attribute. None for an address found anywhere
    # else, where a browser checks nothing.
    integrity: str | None = None
    crossorigin: bool = False
    # True when an element's attribute loads the address (a script, a link,
    # an image, a frame), as opposed to the address appearing in code or text.
    element: bool = False

    @property
    def where(self) -> str:
        return f"{self.path}:{self.line}"


# ---------------------------------------------------------------------------
# Reading addresses the way a browser does
# ---------------------------------------------------------------------------


def normalize_address(value: str) -> str | None:
    """Return the address as ``scheme://rest`` if it names another host.

    A browser drops tabs and line breaks inside an address, reads a backslash
    as a slash, ignores the case of the scheme, and treats ``https:host`` and
    ``https:/host`` like ``https://host``. Returns None for an address on
    this site (a path) or of another kind (``data:``, ``mailto:``).
    """
    cleaned = _CONTROL_RE.sub("", value).replace("\\", "/")
    match = re.match(r"(?i)(https?):/*(.*)", cleaned)
    if match:
        return f"{match.group(1).lower()}://{match.group(2)}"
    if cleaned.startswith("//"):
        return "https://" + cleaned.lstrip("/")
    return None


def is_external(value: str) -> bool:
    return normalize_address(value) is not None


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


# The start of an address with tabs or line breaks inside it (possible in a
# template literal). A browser drops them, so "https:<line break>//host" is
# an address.
_SPLIT_ADDRESS_RE = re.compile(
    r"(?i)h[\t\r\n]*t[\t\r\n]*t[\t\r\n]*p[\t\r\n]*s?[\t\r\n]*:[\t\r\n]*/[\t\r\n]*/|/[\t\r\n]+/")


def _rejoin(match: re.Match[str]) -> str:
    """The match without its tabs and line breaks, padded to the same length."""
    joined = re.sub(r"[\t\r\n]", "", match.group(0))
    return " " * (len(match.group(0)) - len(joined)) + joined


def _occurrences(text: str) -> list[tuple[str, int]]:
    """``(address, offset)`` for every address of another host written in ``text``."""
    flattened = _SPLIT_ADDRESS_RE.sub(_rejoin, text.replace("\\", "/"))
    found: list[tuple[str, int]] = []
    taken: list[tuple[int, int]] = []
    for pattern in (_SCHEME_ADDRESS_RE, _RELATIVE_ADDRESS_RE):
        for match in pattern.finditer(flattened):
            start, end = match.span(1)
            if any(a <= start < b for a, b in taken):
                continue
            taken.append((start, end))
            raw = match.group(1).rstrip(".,;:!?")
            if normalize_address(raw):
                found.append((raw, start))
    return sorted(found, key=lambda item: item[1])


def _character(code: str, base: int = 16) -> str:
    point = int(code, base)
    return chr(point) if point < 0x110000 and not 0xD800 <= point <= 0xDFFF else ""


def decode_script_escapes(text: str) -> str:
    """``text`` as a script's string literals spell it: ``"\\u0068ttps:"`` is ``https:``.

    An escaped tab or line break is dropped: a browser drops them from an
    address.
    """
    def decode(match: re.Match[str]) -> str:
        code = match.group(1) or match.group(2) or match.group(3)
        if code:
            return _character(code)
        if match.group(4):
            return _character(match.group(4), 8)
        return match.group(6) or ""  # group 5: a line continuation or a control character
    return _JS_ESCAPE_RE.sub(decode, text)


def decode_style_escapes(text: str) -> str:
    """``text`` as a stylesheet spells it: ``\\68 ttps:`` is ``https:``."""
    def decode(match: re.Match[str]) -> str:
        if match.group(1):
            return _character(match.group(1))
        return match.group(3) or ""
    return _CSS_ESCAPE_RE.sub(decode, text)


def _hidden_occurrences(text: str, variants: Iterable[str], key=None) -> list[tuple[str, int]]:
    """Addresses that appear only once escapes or entities are decoded.

    Each variant is ``text`` decoded one way. Whatever a variant contains
    beyond what ``text`` itself contains was written in a disguised form.
    The offset is the place in the variant, which is near the place in the
    file when the variant keeps its line breaks and the last line otherwise.
    """
    key = key or normalize_address
    found: list[tuple[str, int]] = []
    for variant in variants:
        if variant == text:
            continue
        plain = Counter(key(raw) for raw, _ in _occurrences(text))
        for raw, offset in _occurrences(variant):
            if plain[key(raw)] > 0:
                plain[key(raw)] -= 1
            else:
                found.append((raw, min(offset, max(len(text) - 1, 0))))
    return found


def mentions(text: str, path: str, first_line: int = 1) -> list[Reference]:
    """Every address of another host written anywhere in a script or stylesheet."""
    found = _occurrences(text) + _hidden_occurrences(
        text, [decode_script_escapes(text), decode_style_escapes(text)])
    return sorted(
        {Reference(raw, path, first_line + _line_of(text, offset) - 1) for raw, offset in found},
        key=lambda r: (r.line, r.url))


def _page_key(raw: str) -> str:
    """How an address in a page is compared: entities decoded, then normalized."""
    decoded = html.unescape(raw)
    return normalize_address(decoded) or decoded


def _srcset_urls(value: str) -> list[str]:
    return [part.split()[0] for part in value.split(",") if part.split()]


class _PageParser(HTMLParser):
    """Sorts the addresses in an HTML or SVG document by what they do."""

    def __init__(self, path: str):
        super().__init__(convert_charrefs=True)
        self.path = path
        self.loads: list[Reference] = []      # element attributes that load something
        self.other: list[Reference] = []      # addresses in code, styles and other attributes
        self.hyperlinks: list[str] = []       # addresses that only point somewhere
        self.notices: list[str] = []          # inline code and comments, for the banner check
        self.problems: list[str] = []
        # Where each start tag sits in the text, and the addresses read from it.
        self.spans: list[tuple[int, int, Counter[str]]] = []
        self._tag_addresses: Counter[str] = Counter()
        self._inside: str | None = None
        self._buffer: list[str] = []
        self._svg_depth = 0
        self._line_starts = [0]

    def feed(self, data: str) -> None:
        position = 0
        while (position := data.find("\n", position) + 1) > 0:
            self._line_starts.append(position)
        super().feed(data)

    def _line(self) -> int:
        return self.getpos()[0]

    def _read(self, url: str) -> None:
        """Note an address this start tag's attributes were read to contain."""
        self._tag_addresses[_page_key(url)] += 1

    def _link(self, url: str) -> None:
        self._read(url)
        self.hyperlinks.append(url)

    def _load(self, url: str, values: dict[str, str] | None) -> None:
        integrity = None if values is None else values.get("integrity", "").strip()
        self._read(url)
        self.loads.append(Reference(
            url.strip(), self.path, self._line(), integrity,
            values is not None and "crossorigin" in values, True))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        line, column = self.getpos()
        start = self._line_starts[line - 1] + column
        self._tag_addresses = Counter()
        self.spans.append((start, start + len(self.get_starttag_text() or ""), self._tag_addresses))
        # A browser uses the first occurrence of a repeated attribute.
        values: dict[str, str] = {}
        for name, value in attrs:
            values.setdefault(name.lower(), value or "")
        if tag == "svg":
            self._svg_depth += 1
        if tag == "base" and values.get("href"):
            self.problems.append(
                f"{self.path}:{self._line()}: a base element changes where every relative "
                "address on the page loads from; the check cannot follow that")

        handled: set[str] = set()
        if tag == "link" and "href" in values:
            handled.add("href")
            rels = set(values.get("rel", "").lower().split())
            if is_external(values["href"]):
                if rels and rels <= _NAVIGATION_RELS:
                    self._link(values["href"])
                else:
                    # A browser checks integrity for these relations only.
                    checked = bool(rels) and rels <= _INTEGRITY_RELS
                    self._load(values["href"], values if checked else None)
        for name in _HYPERLINK_ATTRS.get(tag, ()):
            if name in values:
                handled.add(name)
                if is_external(values[name]):
                    self._link(values[name])
        for name in _LOADING_ATTRS.get(tag, ()):
            if name not in values:
                continue
            handled.add(name)
            # A browser checks integrity for an HTML script's src, nothing else here.
            checked = tag == "script" and name == "src" and not self._svg_depth
            for url in (_srcset_urls(values[name]) if name == "srcset" else [values[name]]):
                if is_external(url):
                    self._load(url, values if checked else None)

        # Every other attribute: an event handler, a style, an srcset on a
        # link, a data attribute a script reads. Any address in it counts.
        for name, value in values.items():
            if name in handled or name in ("integrity", "crossorigin"):
                continue
            if name == "xmlns" or name.startswith("xmlns:"):
                self._link(value)  # a namespace name, never fetched
                continue
            found = ([Reference(value.strip(), self.path, self._line())] if is_external(value)
                     else mentions(value, self.path, self._line()))
            for reference in found:
                self._read(reference.url)
            self.other += found

        if tag in ("script", "style"):
            self._inside = tag
            self._buffer = []

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag in ("script", "style"):
            self._inside = None
            # HTML has no self-closed script or style: a browser reads what
            # follows as code, and this parser reads it as markup.
            self.problems.append(
                f"{self.path}:{self._line()}: a self-closed {tag} element; write it with a "
                "closing tag")
        if tag == "svg" and self._svg_depth:
            self._svg_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._inside:
            self._buffer.append(data)

    def handle_comment(self, data: str) -> None:
        self.notices.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "svg" and self._svg_depth:
            self._svg_depth -= 1
        if tag == self._inside:
            body = "".join(self._buffer)
            self.notices.append(body)
            if tag == "script" and "<!--" in body and "<script" in body.lower():
                # A browser can then read past the closing tag this parser
                # stopped at.
                self.problems.append(
                    f"{self.path}:{self._line()}: a script that contains both '<!--' and "
                    "'<script'; the check cannot tell where a browser ends it")
            self._inside = None
            self._buffer = []


def page_references(text: str, path: str) -> tuple[list[Reference], list[str], list[str]]:
    """Addresses of an HTML or SVG document that need accounting for.

    Returns ``(references, notices, problems)``. The parser reads the
    attributes of every element: hyperlinks are dropped, element loads keep
    their integrity details, and an address in any other attribute counts.
    Everything outside the start tags (code, styles, comments, text) is not
    left to the parser: every address written there counts, as does one that
    appears anywhere in the file only after entities or escapes are decoded.
    An address the parser read differently from a browser, or did not read
    at all, is therefore still counted.
    """
    parser = _PageParser(path)
    parser.feed(text)
    parser.close()

    markdown_links: list[tuple[int, int]] = []
    if path.lower().endswith((".md", ".markdown")):
        markdown_links = [match.span(1) for match in _MARKDOWN_LINK_RE.finditer(text)]

    # An address written inside a start tag is accounted for only if the
    # parser read that same address from that same tag. Anything else in the
    # file counts as it stands.
    unaccounted: list[tuple[str, int]] = []
    for raw, offset in _occurrences(text):
        tag = next((span for span in parser.spans if span[0] <= offset < span[1]), None)
        if tag is not None and tag[2][_page_key(raw)] > 0:
            tag[2][_page_key(raw)] -= 1
        elif not any(start <= offset < end for start, end in markdown_links):
            unaccounted.append((raw, offset))

    unescaped = html.unescape(text)
    hidden = _hidden_occurrences(text, [
        unescaped,
        decode_script_escapes(text), decode_style_escapes(text),
        decode_script_escapes(unescaped), decode_style_escapes(unescaped),
    ], key=_page_key)
    references = parser.loads + parser.other + [
        Reference(raw, path, _line_of(text, offset)) for raw, offset in unaccounted + hidden
    ]
    return (sorted(set(references), key=lambda r: (r.line, r.url)), parser.notices,
            parser.problems)


def tracked_files(root: Path) -> list[str]:
    """Repository-relative paths of the files that make up the site."""
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            check=True, capture_output=True,
        ).stdout.decode("utf-8")
        paths = [p for p in out.split("\0") if p]
    except (OSError, subprocess.CalledProcessError):
        paths = [
            p.relative_to(root).as_posix() for p in root.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(root).parts
        ]
    # Files under a dot directory (.github and the like) are not served.
    return sorted(
        p for p in paths
        if not any(part.startswith(".") for part in Path(p).parts)
    )


class SiteScan(NamedTuple):
    references: list[Reference]
    noticed: list[str]       # files that carry a license or copyright notice
    fonts: list[str]         # font files kept in the repository
    unread: list[str]        # files of a kind the check does not know
    problems: list[str]


def scan_site(root: Path, paths: Iterable[str] | None = None) -> SiteScan:
    """Read every file of the site."""
    scan = SiteScan([], [], [], [], [])
    for path in (tracked_files(root) if paths is None else sorted(paths)):
        suffix = Path(path).suffix.lower()
        if suffix in FONT_SUFFIXES:
            scan.fonts.append(path)
            continue
        if suffix in DATA_SUFFIXES or Path(path).name in DATA_NAMES:
            continue
        if suffix not in PAGE_SUFFIXES + SCRIPT_SUFFIXES + STYLE_SUFFIXES:
            scan.unread.append(path)
            continue
        try:
            text = (root / path).read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            scan.problems.append(f"{path}: is not UTF-8 text, so it cannot be read")
            continue
        if suffix in PAGE_SUFFIXES:
            references, notices, problems = page_references(text, path)
            scan.references.extend(references)
            scan.problems.extend(problems)
            if any(_BANNER_RE.search(notice) for notice in notices):
                scan.noticed.append(path)
        else:
            scan.references.extend(mentions(text, path))
            if _BANNER_RE.search(text):
                scan.noticed.append(path)
    return scan


# ---------------------------------------------------------------------------
# Matching references to the inventory
# ---------------------------------------------------------------------------


class Resolved(NamedTuple):
    kind: str  # "npm", "font" or "unknown"
    name: str
    version: str | None
    problem: str | None
    file: str = ""  # for npm: the file inside the package, "" when none is named


def _split_npm_spec(path: str) -> tuple[str, str | None, str]:
    """``/react@18.3.1/umd/x.js`` -> ("react", "18.3.1", "umd/x.js"); scoped names kept."""
    parts = [p for p in path.split("/") if p]
    if not parts:
        return "", None, ""
    spec, rest = parts[0], parts[1:]
    if spec.startswith("@") and len(parts) > 1:
        spec, rest = f"{parts[0]}/{parts[1]}", parts[2:]
    name, at, version = spec.rpartition("@")
    if not at or not name:
        return spec, None, "/".join(rest)
    return name, version, "/".join(rest)


def resolve_reference(url: str) -> list[Resolved]:
    """What an external address is: npm packages, font families, or unknown."""
    normalized = normalize_address(url)
    if normalized is None:
        return [Resolved("unknown", url, None, None)]
    parts = urlsplit(normalized)
    # An address with a user name or a port is not one of the plain forms
    # below, whatever host name appears in it.
    if "@" in parts.netloc or ":" in parts.netloc:
        return [Resolved("unknown", url, None, None)]
    host = parts.netloc.lower()
    path = unquote(parts.path)

    npm_path = None
    if host == "unpkg.com":
        npm_path = path
    elif host == "cdn.jsdelivr.net" and path.startswith("/npm/"):
        npm_path = path[len("/npm"):]
    if npm_path is not None:
        name, version, file = _split_npm_spec(npm_path)
        if not name:
            return [Resolved("unknown", url, None, "no package name in the address")]
        if version is None or not _EXACT_VERSION_RE.match(version):
            return [Resolved("npm", name, version,
                             "the address does not name an exact version")]
        if parts.query:
            # A query can make the CDN serve something other than the file.
            return [Resolved("npm", name, version, "the address carries a query string")]
        if not file or any(part in (".", "..") for part in file.split("/")):
            return [Resolved("npm", name, version,
                             "the address does not name a file inside the package")]
        return [Resolved("npm", name, version, None, file)]

    if host == "fonts.googleapis.com" and path in ("/css", "/css2"):
        families = []
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            if key != "family":
                continue
            # The older /css form joins families with "|".
            for item in value.split("|"):
                family = item.split(":")[0].strip()
                if family:
                    families.append(family)
        if not families:
            return [Resolved("unknown", url, None, "no font family in the address")]
        return [Resolved("font", family, None, None) for family in families]

    return [Resolved("unknown", url, None, None)]


class Inventory:
    def __init__(self, dependencies: dict[str, str], locked: dict[str, str],
                 fonts: list[dict[str, Any]], vendored: list[dict[str, Any]],
                 acknowledged: list[dict[str, Any]] | None = None):
        self.dependencies = dependencies
        self.locked = locked
        self.fonts = fonts
        self.vendored = vendored
        self.acknowledged = acknowledged or []

    @classmethod
    def load(cls, directory: Path) -> "Inventory":
        manifest = json.loads((directory / "package.json").read_text(encoding="utf-8"))
        lock_path = directory / "package-lock.json"
        locked: dict[str, str] = {}
        if lock_path.is_file():
            lock = json.loads(lock_path.read_text(encoding="utf-8"))
            for key, entry in (lock.get("packages") or {}).items():
                prefix = "node_modules/"
                # Top-level installs only: the packages the manifest names.
                if key.startswith(prefix) and "node_modules/" not in key[len(prefix):]:
                    locked[key[len(prefix):]] = entry.get("version", "")
        other = tomllib.loads((directory / "third-party.toml").read_text(encoding="utf-8"))
        return cls(
            dict(manifest.get("dependencies") or {}),
            locked,
            list(other.get("fonts") or []),
            list(other.get("vendored") or []),
            list(other.get("acknowledged") or []),
        )

    def validate(self) -> list[str]:
        problems = []
        for name, version in sorted(self.dependencies.items()):
            if not _EXACT_VERSION_RE.match(version):
                problems.append(f"package.json: {name} is not pinned to an exact version ({version!r})")
            elif self.locked.get(name) != version:
                problems.append(
                    f"package-lock.json: {name} is locked at "
                    f"{self.locked.get(name) or 'no version'}, package.json says {version}"
                )
        for index, font in enumerate(self.fonts):
            missing = {"family", "license", "source", "read"} - set(font)
            if missing:
                problems.append(f"third-party.toml: font entry {index + 1} lacks {sorted(missing)}")
        for index, item in enumerate(self.vendored):
            missing = {"path", "name", "version", "license", "source", "read"} - set(item)
            if missing:
                problems.append(f"third-party.toml: vendored entry {index + 1} lacks {sorted(missing)}")
        for index, item in enumerate(self.acknowledged):
            if not str(item.get("reason", "")).strip() or len({"address", "path"} & set(item)) != 1:
                problems.append(
                    f"third-party.toml: acknowledged entry {index + 1} needs a reason and "
                    "exactly one of 'address' or 'path'")
        return problems


_HASHES = {"sha256": hashlib.sha256, "sha384": hashlib.sha384, "sha512": hashlib.sha512}


def integrity_problem(reference: Reference, resolved: Resolved,
                      installed: Path | None) -> str | None:
    """Why a browser would not be held to the scanned package's file, or None.

    A script or link element with an ``integrity`` attribute makes the
    browser refuse any file whose hash differs. Checking that attribute
    against the file in the installed package ties what a visitor's browser
    runs to the package whose license was scanned.
    """
    label = f"{resolved.name}@{resolved.version}"
    if reference.integrity is None:
        return (f"{label} appears in code or in an element that cannot carry an "
                "integrity attribute: load it with a script or link element")
    tokens = reference.integrity.split()
    if not tokens:
        return f"{label} is loaded without an integrity attribute"
    if not reference.crossorigin:
        return (f"{label} has an integrity attribute and no crossorigin attribute: "
                "a browser refuses a file from another host that way")
    if installed is None:
        return None
    target = installed / "node_modules" / resolved.name / resolved.file
    if not target.is_file():
        return f"{label} does not contain the file {resolved.file}"
    content = target.read_bytes()
    for token in tokens:
        algorithm, _, expected = token.partition("-")
        if algorithm not in _HASHES:
            return f"{label}: unsupported integrity value {token!r}"
        actual = base64.b64encode(_HASHES[algorithm](content).digest()).decode("ascii")
        if expected.split("?")[0] != actual:
            return (f"{label}: the integrity attribute does not match {resolved.file} "
                    f"in the package (expected {algorithm}-{actual})")
    return None


def check(root: Path, inventory: Inventory, paths: Iterable[str] | None = None,
          installed: Path | None = None) -> tuple[list[str], list[str]]:
    """Compare the site with the inventory. Returns (problems, summary lines).

    ``installed`` is the directory the lock was installed into. With it, the
    integrity attributes are checked against the installed files; without
    it, only their presence is.
    """
    problems = inventory.validate()
    scan = scan_site(root, paths)
    problems += scan.problems

    font_names = {str(f.get("family", "")).lower() for f in inventory.fonts}
    known_addresses = {
        normalize_address(str(item["address"])) or str(item["address"])
        for item in inventory.acknowledged if "address" in item
    }
    known_paths = {str(item["path"]) for item in inventory.acknowledged if "path" in item}
    used_packages: set[str] = set()
    used_fonts: set[str] = set()
    used_acknowledged: set[str] = set()
    summary: list[str] = []

    for reference in scan.references:
        normalized = normalize_address(reference.url) or reference.url
        for resolved in resolve_reference(reference.url):
            if resolved.kind == "npm":
                label = f"{resolved.name}@{resolved.version}" if resolved.version else resolved.name
                if resolved.problem:
                    problems.append(f"{reference.where}: {resolved.problem}: {reference.url}")
                    continue
                pinned = inventory.dependencies.get(resolved.name)
                if pinned is None:
                    problems.append(
                        f"{reference.where}: {label} is loaded but is not in package.json")
                elif pinned != resolved.version:
                    problems.append(
                        f"{reference.where}: {label} is loaded, package.json pins {pinned}")
                else:
                    used_packages.add(resolved.name)
                    failure = integrity_problem(reference, resolved, installed)
                    if failure:
                        problems.append(f"{reference.where}: {failure}")
                    else:
                        verified = "integrity verified" if installed else "integrity present"
                        summary.append(
                            f"{reference.where}: npm package {label}, {resolved.file} ({verified})")
            elif resolved.kind == "font":
                if resolved.name.lower() not in font_names:
                    problems.append(
                        f"{reference.where}: font {resolved.name!r} is loaded but is not "
                        "in third-party.toml")
                else:
                    used_fonts.add(resolved.name.lower())
                    summary.append(f"{reference.where}: font {resolved.name}")
            elif not reference.element and normalized.startswith(_NAMESPACE_PREFIX):
                continue  # a namespace name in a stylesheet or script, never fetched
            elif not reference.element and normalized in known_addresses:
                used_acknowledged.add(normalized)
                summary.append(f"{reference.where}: acknowledged address {reference.url}")
            else:
                reason = f" ({resolved.problem})" if resolved.problem else ""
                problems.append(
                    f"{reference.where}: address of another host is not in the inventory"
                    f"{reason}: {reference.url}")

    for name in sorted(set(inventory.dependencies) - used_packages):
        problems.append(f"package.json lists {name}, which no page loads")
    for font in inventory.fonts:
        if str(font.get("family", "")).lower() not in used_fonts:
            problems.append(f"third-party.toml lists font {font.get('family')!r}, which no page loads")

    listed = {str(item.get("path")) for item in inventory.vendored}
    for path in scan.noticed:
        if path in listed:
            continue
        if path in known_paths:
            used_acknowledged.add(path)
        else:
            problems.append(
                f"{path}: carries a license or copyright notice and is not listed under "
                "[[vendored]] in third-party.toml")
    for path in scan.fonts:
        if path not in listed:
            problems.append(f"{path}: a font file that is not listed under [[vendored]] in third-party.toml")
    for path in scan.unread:
        if path in listed:
            continue
        if path in known_paths:
            used_acknowledged.add(path)
        else:
            problems.append(f"{path}: a kind of file the check does not know how to read")
    tracked = set(tracked_files(root)) if paths is None else set(paths)
    for path in sorted(listed - tracked):
        problems.append(f"third-party.toml lists {path}, which is not a file of the site")
    for item in inventory.acknowledged:
        if "address" in item:
            key = normalize_address(str(item["address"])) or str(item["address"])
        else:
            key = str(item.get("path"))
        if key not in used_acknowledged:
            problems.append(
                f"third-party.toml acknowledges {item.get('address') or item.get('path')}, "
                "which the check does not flag")

    # One line per distinct item, in a stable order.
    return sorted(set(problems)), sorted(set(summary))


# ---------------------------------------------------------------------------
# Output for the license scanner
# ---------------------------------------------------------------------------


def collection(inventory: Inventory, scope: str, title: str) -> dict[str, Any]:
    """The fonts and vendored files, in the license scanner's input format."""
    packages = []
    for font in inventory.fonts:
        packages.append({
            "name": font["family"],
            "version": str(font.get("version", "unversioned")),
            "license_expression": font["license"],
        })
    for item in inventory.vendored:
        packages.append({
            "name": item["name"],
            "version": str(item["version"]),
            "license_expression": item["license"],
        })
    for package in packages:
        package.update({
            "license": None, "classifiers": [], "license_files": [],
            "binaries": [], "vendored_libraries": [],
        })
    return {
        "scope": scope,
        "title": title,
        "ecosystem": "site",
        "lock": None,
        "exclude_lock": None,
        # A site may load no fonts and keep no third-party files.
        "allow_empty": True,
        "platform": platform.system(),
        "python": platform.python_version(),
        "packages": sorted(packages, key=lambda p: (p["name"].lower(), p["version"])),
    }


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def cmd_check(args: argparse.Namespace) -> int:
    inventory = Inventory.load(Path(args.inventory))
    installed = Path(args.installed) if args.installed else None
    if installed is None and args.require_installed:
        print("::error::--installed was not given, so integrity values cannot be compared "
              "with the package files")
        return 1
    if installed is not None and not (installed / "node_modules").is_dir():
        print(f"::error::{installed} has no node_modules directory")
        return 1
    problems, summary = check(Path(args.root), inventory, installed=installed)
    if installed is None:
        print("note: no --installed directory given; integrity values were not compared "
              "with the package files")
    print(f"{len(summary)} addresses of other hosts matched the inventory:")
    for line in summary:
        print(f"  {line}")
    for problem in problems:
        print(f"::error::{problem}")
    if problems:
        print(f"{len(problems)} problems: the pages and the inventory disagree.", file=sys.stderr)
    return 1 if problems else 0


def cmd_collect(args: argparse.Namespace) -> int:
    inventory = Inventory.load(Path(args.inventory))
    payload = collection(inventory, args.scope, args.title)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{args.scope}: {len(payload['packages'])} entries -> {out}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Third-party inventory check for the site.")
    sub = parser.add_subparsers(dest="command", required=True)

    here = str(Path(__file__).resolve().parent)
    check_cmd = sub.add_parser("check", help="compare the pages with the inventory")
    check_cmd.add_argument("--root", default=".", help="repository root")
    check_cmd.add_argument("--inventory", default=here,
                           help="directory with package.json, package-lock.json and third-party.toml")
    check_cmd.add_argument("--installed",
                           help="directory the lock was installed into (contains node_modules); "
                                "integrity attributes are checked against its files")
    check_cmd.add_argument("--require-installed", action="store_true",
                           help="fail when --installed is not given")
    check_cmd.set_defaults(func=cmd_check)

    collect = sub.add_parser("collect", help="write the fonts and vendored files for the license scanner")
    collect.add_argument("--inventory", default=here)
    collect.add_argument("--scope", required=True)
    collect.add_argument("--title", required=True)
    collect.add_argument("--out", required=True)
    collect.set_defaults(func=cmd_collect)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
