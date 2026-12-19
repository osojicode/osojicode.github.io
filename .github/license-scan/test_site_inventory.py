"""Tests for site_inventory.py. Run with: python -m unittest discover -s .github/license-scan"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import site_inventory as si  # noqa: E402

FONT = {"family": "DM Sans", "license": "OFL-1.1", "source": "https://example.org/OFL.txt",
        "read": "2026-01-01"}


def inventory(dependencies=None, locked=None, fonts=None, vendored=None) -> si.Inventory:
    dependencies = {"react": "18.3.1"} if dependencies is None else dependencies
    return si.Inventory(
        dependencies,
        dict(dependencies) if locked is None else locked,
        [FONT] if fonts is None else fonts,
        vendored or [],
    )


REACT_FILE = b"/* the file the package ships */ var React = {};"


def sri(content: bytes, algorithm: str = "sha384") -> str:
    digest = getattr(hashlib, algorithm)(content).digest()
    return f"{algorithm}-{base64.b64encode(digest).decode('ascii')}"


REACT_TAG = (f'<script src="https://unpkg.com/react@18.3.1/umd/react.production.min.js" '
             f'integrity="{sri(REACT_FILE)}" crossorigin="anonymous"></script>')

PAGE = f"""<!doctype html>
<html><head>
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@300;400&display=swap" rel="stylesheet">
</head><body>
<a href="https://example.org/elsewhere">a link, not a load</a>
{REACT_TAG}
<script src="/local.js"></script>
</body></html>
"""


class SiteCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write(self, path: str, text: str) -> str:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return path

    def check(self, files: dict[str, str], inv: si.Inventory | None = None,
              installed: Path | None = None) -> list[str]:
        paths = [self.write(path, text) for path, text in files.items()]
        problems, _ = si.check(self.root, inv or inventory(), paths, installed=installed)
        return problems

    def install(self, files: dict[str, bytes]) -> Path:
        """A directory that looks like the lock installed into it."""
        for path, content in files.items():
            target = self.root / "installed" / "node_modules" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        return self.root / "installed"


class FindingReferences(unittest.TestCase):
    def test_page_finds_loads_and_ignores_links_and_local_files(self):
        found, _ = si.page_references(PAGE, "index.html")
        self.assertEqual(
            [(r.url.split("?")[0], r.line) for r in found],
            [("https://fonts.googleapis.com/css2", 3),
             ("https://unpkg.com/react@18.3.1/umd/react.production.min.js", 6)],
        )

    def test_navigation_links_and_preconnect_are_not_loads(self):
        page = ('<link rel="canonical" href="https://example.org/">'
                '<link rel="preconnect" href="https://fonts.gstatic.com">'
                '<link rel="alternate" href="https://example.org/feed">')
        self.assertEqual(si.page_references(page, "p.html")[0], [])

    def test_link_without_rel_or_with_a_loading_rel_is_a_load(self):
        page = ('<link href="https://example.org/a.css">\n'
                '<link rel="preload stylesheet" href="https://example.org/b.css">\n'
                '<link rel="icon" href="https://example.org/icon.png">')
        self.assertEqual([r.url for r in si.page_references(page, "p.html")[0]],
                         ["https://example.org/a.css", "https://example.org/b.css",
                          "https://example.org/icon.png"])

    def test_media_frames_and_protocol_relative_addresses_are_loads(self):
        page = ('<img src="//cdn.example.org/a.png">\n'
                '<img srcset="https://example.org/s.png 1x, https://example.org/l.png 2x">\n'
                '<iframe src="https://example.org/frame"></iframe>\n'
                '<video poster="https://example.org/p.jpg"></video>\n'
                '<object data="https://example.org/o.swf"></object>\n'
                '<svg><use href="https://example.org/sprite.svg#x"/></svg>\n'
                '<img src="data:image/png;base64,AAAA">')
        self.assertEqual([r.url for r in si.page_references(page, "p.html")[0]], [
            "//cdn.example.org/a.png", "https://example.org/l.png", "https://example.org/s.png",
            "https://example.org/frame", "https://example.org/p.jpg", "https://example.org/o.swf",
            "https://example.org/sprite.svg#x"])

    def test_inline_style_and_style_attribute_loads_are_found_with_line_numbers(self):
        page = ('<style>\n@import url("https://fonts.googleapis.com/css2?family=DM+Sans");\n'
                '.a { background: url(https://example.org/bg.png) }\n</style>\n'
                '<p style="background:url(\'https://example.org/p.png\')"></p>')
        self.assertEqual([(r.url, r.line) for r in si.page_references(page, "p.html")[0]], [
            ("https://fonts.googleapis.com/css2?family=DM+Sans", 2),
            ("https://example.org/bg.png", 3),
            ("https://example.org/p.png", 5)])

    def test_inline_script_imports_and_written_out_code_addresses_are_found(self):
        page = ('<script type="module">\n'
                'import x from "https://esm.example.org/x@1";\n'
                'const y = await import(\'https://cdn.example.org/y\');\n'
                'importScripts("https://cdn.example.org/worker-lib");\n'
                'const s = document.createElement("script"); s.src = "https://cdn.example.org/late.js";\n'
                'fetch("https://api.example.org/data");\n'
                'const docs = "https://example.org/docs";\n'
                '</script>')
        self.assertEqual([(r.url, r.line) for r in si.page_references(page, "p.html")[0]], [
            ("https://esm.example.org/x@1", 2),
            ("https://cdn.example.org/y", 3),
            ("https://cdn.example.org/worker-lib", 4),
            ("https://cdn.example.org/late.js", 5)])

    def test_script_file_and_stylesheet_file(self):
        self.assertEqual(
            [r.url for r in si.script_references('new Worker("https://x.example/w.js")', "a.js")],
            ["https://x.example/w.js"])
        self.assertEqual(
            [r.url for r in si.style_references('@import "https://x.example/a.css";', "a.css")],
            ["https://x.example/a.css"])


class ResolvingReferences(unittest.TestCase):
    def test_npm_cdn_addresses(self):
        cases = {
            "https://unpkg.com/react@18.3.1/umd/react.production.min.js":
                ("react", "18.3.1", "umd/react.production.min.js"),
            "https://unpkg.com/@scope/pkg@1.2.3/dist/x.js": ("@scope/pkg", "1.2.3", "dist/x.js"),
            "https://cdn.jsdelivr.net/npm/d3@7.9.2/dist/d3.min.js": ("d3", "7.9.2", "dist/d3.min.js"),
            "//unpkg.com/d3@7.9.2-rc.1/d3.js": ("d3", "7.9.2-rc.1", "d3.js"),
        }
        for url, (name, version, file) in cases.items():
            (resolved,) = si.resolve_reference(url)
            self.assertEqual(
                (resolved.kind, resolved.name, resolved.version, resolved.problem, resolved.file),
                ("npm", name, version, None, file), url)

    def test_npm_address_must_name_one_file_of_the_package(self):
        cases = {
            "https://unpkg.com/react@18.3.1": "does not name a file",
            "https://unpkg.com/react@18.3.1/": "does not name a file",
            "https://unpkg.com/react@18.3.1/umd/../../other@1.0.0/x.js": "does not name a file",
            "https://unpkg.com/react@18.3.1/umd/%2e%2e/x.js": "does not name a file",
            "https://unpkg.com/react@18.3.1/umd/react.js?module": "query string",
        }
        for url, expected in cases.items():
            (resolved,) = si.resolve_reference(url)
            self.assertEqual(resolved.kind, "npm", url)
            self.assertIn(expected, resolved.problem or "", url)

    def test_npm_address_without_an_exact_version_is_a_problem(self):
        for url in ("https://unpkg.com/react/umd/react.production.min.js",
                    "https://unpkg.com/react@18/umd/react.production.min.js",
                    "https://unpkg.com/react@latest",
                    "https://cdn.jsdelivr.net/npm/d3@^7.9.2/dist/d3.min.js",
                    "https://unpkg.com/@scope/pkg/dist/x.js"):
            (resolved,) = si.resolve_reference(url)
            self.assertEqual(resolved.kind, "npm", url)
            self.assertIn("exact version", resolved.problem or "", url)

    def test_google_fonts_address_names_each_family(self):
        url = ("https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@300;400"
               "&family=DM+Sans:wght@300&family=DM+Mono&display=swap")
        self.assertEqual([(r.kind, r.name) for r in si.resolve_reference(url)],
                         [("font", "Cormorant Garamond"), ("font", "DM Sans"), ("font", "DM Mono")])
        old = "https://fonts.googleapis.com/css?family=Roboto:400,700|Open+Sans"
        self.assertEqual([r.name for r in si.resolve_reference(old)], ["Roboto", "Open Sans"])

    def test_anything_else_is_unknown(self):
        for url in ("https://d3js.org/d3.v7.min.js",
                    "https://cdn.jsdelivr.net/gh/user/repo@1.0.0/x.js",
                    "https://fonts.gstatic.com/s/dmsans/v17/x.woff2",
                    "https://fonts.googleapis.com/css2?display=swap",
                    "https://example.org/a.png"):
            self.assertEqual(si.resolve_reference(url)[0].kind, "unknown", url)


class Checking(SiteCase):
    def test_site_that_matches_its_inventory_passes(self):
        self.assertEqual(self.check({"index.html": PAGE}), [])

    def test_unlisted_script_host_fails(self):
        page = PAGE.replace("</body>", '<script src="https://d3js.org/d3.v7.min.js"></script></body>')
        (problem,) = self.check({"index.html": page})
        self.assertIn("index.html:8: external resource is not in the inventory", problem)
        self.assertIn("https://d3js.org/d3.v7.min.js", problem)

    def test_package_that_is_not_in_the_manifest_fails(self):
        page = PAGE.replace("</body>", '<script src="https://unpkg.com/d3@7.9.2/dist/d3.min.js"></script></body>')
        (problem,) = self.check({"index.html": page})
        self.assertIn("d3@7.9.2 is loaded but is not in package.json", problem)

    def test_npm_file_without_integrity_or_crossorigin_fails(self):
        bare = '<script src="https://unpkg.com/react@18.3.1/umd/react.production.min.js"></script>'
        (problem,) = self.check({"index.html": PAGE.replace(REACT_TAG, bare)})
        self.assertIn("react@18.3.1 is loaded without an integrity attribute", problem)

        no_cors = REACT_TAG.replace(' crossorigin="anonymous"', "")
        (problem,) = self.check({"index.html": PAGE.replace(REACT_TAG, no_cors)})
        self.assertIn("no crossorigin attribute", problem)

    def test_npm_file_loaded_from_code_fails(self):
        page = PAGE.replace(REACT_TAG, "<script>const s = document.createElement('script');"
                            " s.src = 'https://unpkg.com/react@18.3.1/umd/react.production.min.js';</script>")
        (problem,) = self.check({"index.html": page})
        self.assertIn("react@18.3.1 is loaded from code", problem)

    def test_integrity_is_checked_against_the_installed_package_file(self):
        good = self.install({"react/umd/react.production.min.js": REACT_FILE})
        self.assertEqual(self.check({"index.html": PAGE}, installed=good), [])

        both = REACT_TAG.replace('integrity="', f'integrity="{sri(REACT_FILE, "sha512")} ')
        self.assertEqual(self.check({"index.html": PAGE.replace(REACT_TAG, both)}, installed=good), [])

    def test_integrity_that_does_not_match_the_installed_file_fails(self):
        other = self.install({"react/umd/react.production.min.js": b"a different file"})
        (problem,) = self.check({"index.html": PAGE}, installed=other)
        self.assertIn("the integrity attribute does not match umd/react.production.min.js", problem)
        self.assertIn(sri(b"a different file"), problem)

        # Every listed hash has to match, not just one.
        good = self.install({"react/umd/react.production.min.js": REACT_FILE})
        mixed = REACT_TAG.replace('integrity="', f'integrity="{sri(b"other", "sha512")} ')
        (problem,) = self.check({"index.html": PAGE.replace(REACT_TAG, mixed)}, installed=good)
        self.assertIn("does not match", problem)

        weak = REACT_TAG.replace(sri(REACT_FILE), "md5-AAAA")
        (problem,) = self.check({"index.html": PAGE.replace(REACT_TAG, weak)}, installed=good)
        self.assertIn("unsupported integrity value 'md5-AAAA'", problem)

    def test_file_the_installed_package_does_not_contain_fails(self):
        empty = self.install({"react/package.json": b"{}"})
        (problem,) = self.check({"index.html": PAGE}, installed=empty)
        self.assertIn("react@18.3.1 does not contain the file umd/react.production.min.js", problem)

    def test_version_that_differs_from_the_manifest_fails(self):
        problems = self.check({"index.html": PAGE.replace("react@18.3.1", "react@18.3.2")})
        self.assertTrue(any("react@18.3.2 is loaded, package.json pins 18.3.1" in p for p in problems))
        # The pinned version is then loaded by no page.
        self.assertTrue(any("package.json lists react, which no page loads" in p for p in problems))

    def test_unpinned_address_fails(self):
        problems = self.check({"index.html": PAGE.replace("react@18.3.1", "react@18")})
        self.assertTrue(any("does not name an exact version" in p for p in problems))

    def test_unlisted_font_fails(self):
        problems = self.check({"index.html": PAGE.replace("family=DM+Sans", "family=Inter")})
        self.assertTrue(any("font 'Inter' is loaded but is not in third-party.toml" in p for p in problems))
        self.assertTrue(any("lists font 'DM Sans', which no page loads" in p for p in problems))

    def test_inventory_entries_nothing_loads_fail(self):
        inv = inventory(dependencies={"react": "18.3.1", "d3": "7.9.2"})
        (problem,) = self.check({"index.html": PAGE}, inv)
        self.assertEqual(problem, "package.json lists d3, which no page loads")

    def test_manifest_must_pin_exactly_and_agree_with_the_lock(self):
        ranged = inventory(dependencies={"react": "^18.3.1"}, locked={"react": "18.3.1"})
        self.assertTrue(any("react is not pinned to an exact version" in p
                            for p in self.check({"index.html": PAGE}, ranged)))
        stale = inventory(dependencies={"react": "18.3.1"}, locked={"react": "18.2.0"})
        self.assertTrue(any("react is locked at 18.2.0, package.json says 18.3.1" in p
                            for p in self.check({"index.html": PAGE}, stale)))
        absent = inventory(dependencies={"react": "18.3.1"}, locked={})
        self.assertTrue(any("react is locked at no version" in p
                            for p in self.check({"index.html": PAGE}, absent)))

    def test_incomplete_font_and_vendored_entries_fail(self):
        inv = inventory(fonts=[{"family": "DM Sans", "license": "OFL-1.1"}],
                        vendored=[{"path": "lib.js", "name": "lib"}])
        problems = self.check({"index.html": PAGE, "lib.js": "// plain"}, inv)
        self.assertTrue(any("font entry 1 lacks ['read', 'source']" in p for p in problems))
        self.assertTrue(any("vendored entry 1 lacks" in p for p in problems))

    def test_file_with_a_license_banner_must_be_listed(self):
        files = {"index.html": PAGE, "vendor/lib.min.js": "/*! @license Lib v1 | MIT */\nvar a;"}
        (problem,) = self.check(files)
        self.assertIn("vendor/lib.min.js: carries a license or copyright notice", problem)

        listed = inventory(vendored=[{"path": "vendor/lib.min.js", "name": "lib", "version": "1.0.0",
                                      "license": "MIT", "source": "https://example.org", "read": "2026-01-01"}])
        self.assertEqual(self.check(files, listed), [])

    def test_banner_inside_an_inline_script_counts_and_page_text_does_not(self):
        inline = PAGE.replace("</body>", "<script>/* Copyright (c) 2020 Someone */</script></body>")
        self.assertTrue(any("carries a license or copyright notice" in p
                            for p in self.check({"index.html": inline})))
        footer = PAGE.replace("</body>", "<footer>Copyright 2026 the site owner. MIT license.</footer></body>")
        self.assertEqual(self.check({"index.html": footer}), [])

    def test_vendored_entry_for_a_file_that_is_gone_fails(self):
        gone = inventory(vendored=[{"path": "vendor/old.js", "name": "old", "version": "1", "license": "MIT",
                                    "source": "https://example.org", "read": "2026-01-01"}])
        (problem,) = self.check({"index.html": PAGE}, gone)
        self.assertEqual(problem, "third-party.toml lists vendor/old.js, which is not a file of the site")

    def test_files_that_are_not_pages_code_or_styles_are_not_read(self):
        files = {"index.html": PAGE, "data.json": '{"u": "https://cdn.example.org/x.js"}',
                 "notes.txt": "@license"}
        self.assertEqual(self.check(files), [])


class LoadingAndOutput(SiteCase):
    def test_inventory_loads_top_level_lock_entries_only(self):
        self.write("inv/package.json", json.dumps({"dependencies": {"react": "18.3.1"}}))
        self.write("inv/package-lock.json", json.dumps({"packages": {
            "": {"name": "x"},
            "node_modules/react": {"version": "18.3.1"},
            "node_modules/@scope/pkg": {"version": "2.0.0"},
            "node_modules/react/node_modules/react": {"version": "0.0.1"},
        }}))
        self.write("inv/third-party.toml",
                   '[[fonts]]\nfamily = "DM Sans"\nlicense = "OFL-1.1"\nsource = "s"\nread = "d"\n')
        inv = si.Inventory.load(self.root / "inv")
        self.assertEqual(inv.dependencies, {"react": "18.3.1"})
        self.assertEqual(inv.locked, {"react": "18.3.1", "@scope/pkg": "2.0.0"})
        self.assertEqual([f["family"] for f in inv.fonts], ["DM Sans"])
        self.assertEqual(inv.validate(), [])

    def test_collection_has_the_shape_the_license_scanner_reads(self):
        inv = inventory(vendored=[{"path": "v.js", "name": "lib", "version": "1.0.0", "license": "MIT",
                                   "source": "s", "read": "d"}])
        payload = si.collection(inv, "fonts", "Fonts")
        self.assertEqual((payload["scope"], payload["title"], payload["lock"]), ("fonts", "Fonts", None))
        self.assertEqual([(p["name"], p["version"], p["license_expression"]) for p in payload["packages"]],
                         [("DM Sans", "unversioned", "OFL-1.1"), ("lib", "1.0.0", "MIT")])
        for package in payload["packages"]:
            self.assertEqual({k: package[k] for k in ("binaries", "vendored_libraries", "classifiers",
                                                      "license_files", "license")},
                             {"binaries": [], "vendored_libraries": [], "classifiers": [],
                              "license_files": [], "license": None})

    def test_dot_directories_are_not_part_of_the_site(self):
        self.write("index.html", PAGE)
        self.write(".github/x.html", '<script src="https://evil.example/x.js"></script>')
        self.assertIn("index.html", si.tracked_files(self.root))
        self.assertNotIn(".github/x.html", si.tracked_files(self.root))

    def test_committed_inventory_matches_the_committed_site(self):
        repo = HERE.parent.parent
        problems, summary = si.check(repo, si.Inventory.load(HERE))
        self.assertEqual(problems, [])
        self.assertTrue(summary)


if __name__ == "__main__":
    unittest.main()
