#!/usr/bin/env python3
"""Inventory check for the third-party material this site loads.

The site has no build step and no package manager. Its third-party code is
whatever the pages load from other hosts: scripts from npm CDNs and fonts
from Google Fonts. This script keeps a written inventory of that material in
step with the pages, so that a license scan of the inventory is a license
scan of the site.

``check`` reads every tracked HTML, JavaScript and CSS file, finds each
resource loaded from another host, and fails when

- a resource is not in the inventory (``package.json`` for npm packages,
  ``third-party.toml`` for fonts and for third-party files kept in the repo),
- an npm CDN address does not name an exact version, or names a version other
  than the one pinned in ``package.json`` and ``package-lock.json``,
- an npm CDN file is loaded without an ``integrity`` attribute, or with one
  that does not match the file in the pinned package (so a browser runs only
  the files of the packages whose licenses were scanned),
- the inventory lists something no page loads,
- a tracked code file carries a license or copyright banner and is not listed
  as third-party material.

``collect`` writes the fonts and the listed third-party files in the format
the dependency license scanner reads, so their licenses are checked against
the same allow list as the npm packages.

What it cannot see: an address assembled while the page runs. It reads
addresses written out in the files.

Standard library only. Python 3.11 or later.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import platform
import re
import subprocess
import sys
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable, NamedTuple
from urllib.parse import parse_qsl, unquote, urlsplit

HTML_SUFFIXES = (".html", ".htm")
SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs")
STYLE_SUFFIXES = (".css",)
SCANNED_SUFFIXES = HTML_SUFFIXES + SCRIPT_SUFFIXES + STYLE_SUFFIXES + (".svg",)

# A link element with one of these relations points at another page or only
# opens a connection; it loads nothing into this one.
_NAVIGATION_RELS = frozenset({
    "alternate", "author", "bookmark", "canonical", "dns-prefetch", "external",
    "help", "license", "me", "next", "nofollow", "noopener", "noreferrer",
    "preconnect", "prev", "search", "tag",
})

# Attributes that load a resource, by element. ``a`` and ``area`` are links
# to other pages and are deliberately absent.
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

# File types that are code, styles or fonts. An address ending in one of
# these, written as a string in a script, is treated as something the script
# loads.
_LOADABLE_SUFFIXES = (
    ".js", ".mjs", ".cjs", ".css", ".wasm",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
)

_EXTERNAL_RE = re.compile(r"^(?:https?:)?//", re.IGNORECASE)
_EXACT_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]+)?$")

_URL = r"((?:https?:)?//[^\s'\"`)<>]+)"
_JS_IMPORT_RES = (
    re.compile(r"\bimport\s*(?:[\w*${}\s,]+?\bfrom\s*)?['\"`]" + _URL),
    re.compile(r"\bimport\s*\(\s*['\"`]" + _URL),
    re.compile(r"\bimportScripts\s*\(\s*['\"`]" + _URL),
    re.compile(r"\bnew\s+(?:Shared)?Worker\s*\(\s*['\"`]" + _URL),
)
_JS_STRING_URL_RE = re.compile(r"['\"`]" + _URL + r"['\"`]")
_CSS_URL_RES = (
    re.compile(r"@import\s+(?:url\(\s*)?['\"]?" + _URL, re.IGNORECASE),
    re.compile(r"\burl\(\s*['\"]?" + _URL, re.IGNORECASE),
)

# A comment that marks a file as someone's licensed work.
_BANNER_RE = re.compile(
    r"@license\b|@preserve\b|\bcopyright\s*(?:\(c\)|©|&copy;|\d{4})|\bSPDX-License-Identifier\b",
    re.IGNORECASE,
)


class Reference(NamedTuple):
    """One external resource a file loads."""

    url: str
    path: str
    line: int
    # Set for a script or link element: its integrity attribute ("" when the
    # element has none) and whether it has a crossorigin attribute. None for
    # an address found anywhere else, where a browser checks nothing.
    integrity: str | None = None
    crossorigin: bool = False

    @property
    def where(self) -> str:
        return f"{self.path}:{self.line}"


# ---------------------------------------------------------------------------
# Finding what the files load
# ---------------------------------------------------------------------------


def is_external(url: str) -> bool:
    return bool(_EXTERNAL_RE.match(url.strip()))


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def script_references(text: str, path: str, first_line: int = 1) -> list[Reference]:
    """External addresses a script loads, as far as the text shows them."""
    found: dict[tuple[str, int], Reference] = {}

    def add(url: str, offset: int) -> None:
        line = first_line + _line_of(text, offset) - 1
        found[(url, line)] = Reference(url, path, line)

    for pattern in _JS_IMPORT_RES:
        for match in pattern.finditer(text):
            add(match.group(1), match.start(1))
    for match in _JS_STRING_URL_RE.finditer(text):
        url = match.group(1)
        if urlsplit(url).path.lower().endswith(_LOADABLE_SUFFIXES):
            add(url, match.start(1))
    return sorted(found.values(), key=lambda r: (r.line, r.url))


def style_references(text: str, path: str, first_line: int = 1) -> list[Reference]:
    """External addresses a stylesheet loads."""
    found: dict[tuple[str, int], Reference] = {}
    for pattern in _CSS_URL_RES:
        for match in pattern.finditer(text):
            line = first_line + _line_of(text, match.start(1)) - 1
            found[(match.group(1), line)] = Reference(match.group(1), path, line)
    return sorted(found.values(), key=lambda r: (r.line, r.url))


def _srcset_urls(value: str) -> list[str]:
    return [part.split()[0] for part in value.split(",") if part.split()]


class _PageParser(HTMLParser):
    """Collects what an HTML or SVG document loads from other hosts."""

    def __init__(self, path: str):
        super().__init__(convert_charrefs=True)
        self.path = path
        self.references: list[Reference] = []
        self.inline: list[tuple[str, str, int]] = []  # (kind, text, first line)
        self._inside: str | None = None
        self._buffer: list[str] = []
        self._start_line = 1

    def _add(self, url: str | None, values: dict[str, str] | None = None) -> None:
        if url and is_external(url):
            integrity = None if values is None else values.get("integrity", "").strip()
            self.references.append(Reference(
                url.strip(), self.path, self.getpos()[0], integrity,
                values is not None and "crossorigin" in values))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name.lower(): (value or "") for name, value in attrs}
        if tag == "link":
            rels = set(values.get("rel", "").lower().split())
            if not rels or not rels <= _NAVIGATION_RELS:
                self._add(values.get("href"), values)
                for url in _srcset_urls(values.get("imagesrcset", "")):
                    self._add(url)
        for name in _LOADING_ATTRS.get(tag, ()):
            value = values.get(name)
            if not value:
                continue
            for url in (_srcset_urls(value) if name == "srcset" else [value]):
                self._add(url, values if tag == "script" else None)
        if "style" in values:
            line = self.getpos()[0]
            self.references += style_references(values["style"], self.path, line)
        if tag in ("script", "style"):
            self._inside = tag
            self._buffer = []
            self._start_line = self.getpos()[0]

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag in ("script", "style"):
            self._inside = None

    def handle_data(self, data: str) -> None:
        if self._inside:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == self._inside:
            self.inline.append((tag, "".join(self._buffer), self._start_line))
            self._inside = None
            self._buffer = []


def page_references(text: str, path: str) -> tuple[list[Reference], list[tuple[str, str, int]]]:
    """External resources of an HTML or SVG document, and its inline code."""
    parser = _PageParser(path)
    parser.feed(text)
    parser.close()
    references = list(parser.references)
    for kind, body, first_line in parser.inline:
        if kind == "script":
            references += script_references(body, path, first_line)
        else:
            references += style_references(body, path, first_line)
    unique = {(r.url, r.line): r for r in references}
    return sorted(unique.values(), key=lambda r: (r.line, r.url)), parser.inline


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


def scan_site(root: Path, paths: Iterable[str] | None = None) -> tuple[list[Reference], list[str]]:
    """All external references of the site, and the files that carry a banner."""
    references: list[Reference] = []
    banners: list[str] = []
    for path in (tracked_files(root) if paths is None else sorted(paths)):
        suffix = Path(path).suffix.lower()
        if suffix not in SCANNED_SUFFIXES:
            continue
        text = (root / path).read_text(encoding="utf-8", errors="replace")
        if suffix in HTML_SUFFIXES or suffix == ".svg":
            found, inline = page_references(text, path)
            references += found
            if any(_BANNER_RE.search(body) for _, body, _ in inline):
                banners.append(path)
        else:
            if suffix in SCRIPT_SUFFIXES:
                references += script_references(text, path)
            else:
                references += style_references(text, path)
            if _BANNER_RE.search(text):
                banners.append(path)
    return references, banners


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
    parts = urlsplit(url if not url.startswith("//") else "https:" + url)
    host = (parts.hostname or "").lower()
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
                 fonts: list[dict[str, Any]], vendored: list[dict[str, Any]]):
        self.dependencies = dependencies
        self.locked = locked
        self.fonts = fonts
        self.vendored = vendored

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
        return (f"{label} is loaded from code or from an element that cannot carry an "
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
    references, banners = scan_site(root, paths)

    font_names = {str(f.get("family", "")).lower() for f in inventory.fonts}
    used_packages: set[str] = set()
    used_fonts: set[str] = set()
    summary: list[str] = []

    for reference in references:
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
            else:
                reason = f" ({resolved.problem})" if resolved.problem else ""
                problems.append(
                    f"{reference.where}: external resource is not in the inventory{reason}: "
                    f"{reference.url}")

    for name in sorted(set(inventory.dependencies) - used_packages):
        problems.append(f"package.json lists {name}, which no page loads")
    for font in inventory.fonts:
        if str(font.get("family", "")).lower() not in used_fonts:
            problems.append(f"third-party.toml lists font {font.get('family')!r}, which no page loads")

    listed = {str(item.get("path")) for item in inventory.vendored}
    for path in banners:
        if path not in listed:
            problems.append(
                f"{path}: carries a license or copyright notice and is not listed under "
                "[[vendored]] in third-party.toml")
    tracked = set(tracked_files(root)) if paths is None else set(paths)
    for path in sorted(listed - tracked):
        problems.append(f"third-party.toml lists {path}, which is not a file of the site")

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
        "allow_empty": False,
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
    if installed is not None and not (installed / "node_modules").is_dir():
        print(f"::error::{installed} has no node_modules directory", file=sys.stderr)
        return 1
    problems, summary = check(Path(args.root), inventory, installed=installed)
    if installed is None:
        print("note: no --installed directory given; integrity values were not compared "
              "with the package files")
    print(f"{len(summary)} external resources matched the inventory:")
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
