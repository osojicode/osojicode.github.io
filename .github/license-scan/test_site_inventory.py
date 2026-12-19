"""Tests for site_inventory.py. Run with: python -m unittest discover -s .github/license-scan"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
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
REACT_URL = "https://unpkg.com/react@18.3.1/umd/react.production.min.js"
REACT_FILE = b"/* the file the package ships */ var React = {};"
FONT_URL = "https://fonts.googleapis.com/css2?family=DM+Sans:wght@300;400&display=swap"


def sri(content: bytes, algorithm: str = "sha384") -> str:
    digest = getattr(hashlib, algorithm)(content).digest()
    return f"{algorithm}-{base64.b64encode(digest).decode('ascii')}"


REACT_TAG = f'<script src="{REACT_URL}" integrity="{sri(REACT_FILE)}" crossorigin="anonymous"></script>'
FONT_TAG = f'<link href="{FONT_URL.replace("&", "&amp;")}" rel="stylesheet">'

PAGE = f"""<!doctype html>
<html><head>
{FONT_TAG}
</head><body>
<a href="https://example.org/elsewhere">a link, not a load</a>
{REACT_TAG}
<script src="/local.js"></script>
</body></html>
"""


def inventory(dependencies=None, locked=None, fonts=None, vendored=None, acknowledged=None) -> si.Inventory:
    dependencies = {"react": "18.3.1"} if dependencies is None else dependencies
    return si.Inventory(
        dependencies,
        dict(dependencies) if locked is None else locked,
        [FONT] if fonts is None else fonts,
        vendored or [],
        acknowledged or [],
    )


def page(extra: str = "", *, replace: tuple[str, str] | None = None) -> str:
    """The passing page with something added before ``</body>``, or one part replaced."""
    text = PAGE.replace("</body>", extra + "\n</body>") if extra else PAGE
    if replace:
        assert replace[0] in text
        text = text.replace(replace[0], replace[1])
    return text


class SiteCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write(self, path: str, text: str | bytes) -> str:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            target.write_bytes(text)
        else:
            target.write_text(text, encoding="utf-8")
        return path

    def check(self, files: dict[str, str | bytes], inv: si.Inventory | None = None,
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

    def assertFlags(self, problems: list[str], *needles: str) -> None:
        for needle in needles:
            self.assertTrue(any(needle in p for p in problems), f"{needle!r} not in {problems}")


class Addresses(unittest.TestCase):
    def test_forms_a_browser_reads_as_another_host(self):
        cases = {
            "https://evil.example/x.js": "https://evil.example/x.js",
            "HTTPS://evil.example/x.js": "https://evil.example/x.js",
            "//evil.example/x.js": "https://evil.example/x.js",
            "\\\\evil.example/x.js": "https://evil.example/x.js",
            "/\\evil.example/x.js": "https://evil.example/x.js",
            "https:\\\\evil.example/x.js": "https://evil.example/x.js",
            "http:/evil.example/x.js": "http://evil.example/x.js",
            "https:evil.example/x.js": "https://evil.example/x.js",
            "ht\ttps://evil.example/x.js": "https://evil.example/x.js",
            "  https://evil.example/x.js\n": "https://evil.example/x.js",
        }
        for value, expected in cases.items():
            self.assertEqual(si.normalize_address(value), expected, repr(value))

    def test_addresses_on_this_site_or_of_another_kind(self):
        for value in ("/local.js", "local.js", "../x.js", "#top", "data:image/png;base64,AAAA",
                      "mailto:someone@example.org", "javascript:void(0)", ""):
            self.assertIsNone(si.normalize_address(value), repr(value))

    def test_mentions_finds_addresses_however_they_are_written(self):
        text = ('import x from "https://esm.example/x@1";\n'
                's.src = "https://cdn.example.org/late";\n'
                "fetch('//api.example.org/data');\n"
                '@import"https://fonts.example/a.css";\n'
                'const escaped = "https:\\/\\/json.example\\/x.js";\n'
                "// see https://docs.example/page.\n"
                "const local = '/x.js'; // a comment, not an address\n")
        self.assertEqual([(r.url, r.line) for r in si.mentions(text, "a.js")], [
            ("https://esm.example/x@1", 1),
            ("https://cdn.example.org/late", 2),
            ("//api.example.org/data", 3),
            ("https://fonts.example/a.css", 4),
            ("//x.js", 5),                         # an address inside the one below
            ("https:////json.example//x.js", 5),   # backslashes read as slashes
            ("https://json.example/x.js", 5),      # and as the script's own escapes
            ("https://docs.example/page", 6),
        ])


class ResolvingReferences(unittest.TestCase):
    def test_npm_cdn_addresses(self):
        cases = {
            REACT_URL: ("react", "18.3.1", "umd/react.production.min.js"),
            "https://unpkg.com/@scope/pkg@1.2.3/dist/x.js": ("@scope/pkg", "1.2.3", "dist/x.js"),
            "https://cdn.jsdelivr.net/npm/d3@7.9.2/dist/d3.min.js": ("d3", "7.9.2", "dist/d3.min.js"),
            "//unpkg.com/d3@7.9.2-rc.1/d3.js": ("d3", "7.9.2-rc.1", "d3.js"),
            "HTTPS:\\\\UNPKG.COM/d3@7.9.2/d3.js": ("d3", "7.9.2", "d3.js"),
        }
        for url, (name, version, file) in cases.items():
            (resolved,) = si.resolve_reference(url)
            self.assertEqual(
                (resolved.kind, resolved.name, resolved.version, resolved.problem, resolved.file),
                ("npm", name, version, None, file), url)

    def test_npm_address_without_an_exact_version_is_a_problem(self):
        for url in ("https://unpkg.com/react/umd/react.production.min.js",
                    "https://unpkg.com/react@18/umd/react.production.min.js",
                    "https://unpkg.com/react@latest",
                    "https://cdn.jsdelivr.net/npm/d3@^7.9.2/dist/d3.min.js",
                    "https://unpkg.com/@scope/pkg/dist/x.js"):
            (resolved,) = si.resolve_reference(url)
            self.assertEqual(resolved.kind, "npm", url)
            self.assertIn("exact version", resolved.problem or "", url)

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
                    "https://cdn.jsdelivr.net/combine/npm/react@18.3.1,npm/d3@7",
                    "https://fonts.gstatic.com/s/dmsans/v17/x.woff2",
                    "https://fonts.googleapis.com/css2?display=swap",
                    "https://fonts.googleapis.com/icon?family=DM+Sans",
                    "https://esm.sh/react@18.3.1",
                    "https://example.org/a.png",
                    # Look-alike hosts, user names and ports.
                    "https://evilunpkg.com/react@18.3.1/umd/x.js",
                    "https://unpkg.com.evil.example/react@18.3.1/umd/x.js",
                    "https://unpkg.com@evil.example/react@18.3.1/umd/x.js",
                    "https://evil.example\\@unpkg.com/react@18.3.1/umd/x.js",
                    "https://unpkg.com:8443/react@18.3.1/umd/x.js",
                    "https://x.cdn.jsdelivr.net/npm/d3@7.9.2/dist/d3.min.js",
                    "https://fonts.googleapis.com.evil.example/css2?family=DM+Sans",
                    "https://evilfonts.googleapis.com/css2?family=DM+Sans",
                    "https://fonts.googleapis.com/css2x?family=DM+Sans",
                    "https://fonts.googleapis.com/css2?family=DM+Sans*/@import",
                    "http://[x",
                    "https://evil.example\\@fonts.googleapis.com/css2?family=DM+Sans",
                    "https://evil.example/fonts.googleapis.com/css2?family=DM+Sans"):
            self.assertEqual(si.resolve_reference(url)[0].kind, "unknown", url)


class WhatAPageMayContain(SiteCase):
    def test_site_that_matches_its_inventory_passes(self):
        self.assertEqual(self.check({"index.html": PAGE}), [])

    def test_hyperlinks_namespaces_and_navigation_links_load_nothing(self):
        extra = ('<a href="https://example.org/a">x</a><area href="//example.org/b">'
                 '<form action="https://example.org/post"></form>'
                 '<link rel="canonical" href="https://example.org/">'
                 '<link rel="preconnect" href="https://fonts.gstatic.com">'
                 '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"></svg>'
                 '<style>@namespace svg url(http://www.w3.org/2000/svg);</style>'
                 '<img src="data:image/png;base64,AAAA"><img src="/local.png">')
        self.assertEqual(self.check({"index.html": page(extra)}), [])

    def test_fonts_may_be_loaded_from_a_stylesheet_or_an_svg(self):
        css = f'@import url("{FONT_URL}");'
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg"><style>@import url("{FONT_URL.replace("&", "&amp;")}");'
               '</style></svg>')
        self.assertEqual(self.check({"index.html": PAGE, "site.css": css, "logo.svg": svg}), [])

    def test_every_other_way_of_naming_another_host_fails(self):
        cases = {
            "script element": '<script src="https://d3js.org/d3.v7.min.js"></script>',
            "import map": '<script type="importmap">{"imports":{"preact":"https://esm.sh/preact@10.19.2"}}</script>',
            "script made in code": '<script>var s=document.createElement("script");'
                                   's.src="https://cdn.tailwindcss.com";</script>',
            "document.write": "<script>document.write('<script src=\"https://cdn.example/x\"><\\/script>')</script>",
            "module import": '<script type="module">import x from "https://esm.sh/x@1";</script>',
            "module re-export": '<script type="module">export * from "https://esm.sh/x@1";</script>',
            "dynamic import": '<script>import(/* webpackIgnore */ "https://esm.sh/x@1")</script>',
            "worker": '<script>new Worker("https://cdn.example/w")</script>',
            "font face in code": '<script>new FontFace("X","url(https://evil.example/f.woff2)")</script>',
            "fetch": '<script>fetch("https://api.example.org/data")</script>',
            "event handler": "<button onclick=\"import('https://esm.sh/confetti')\">x</button>",
            "encoded event handler": '<button onclick="import(\'&#104;ttps://esm.sh/confetti\')">x</button>',
            "data attribute": '<div data-src="https://cdn.example/x.js"></div>',
            "style attribute": "<p style=\"background:url('https://example.org/p.png')\"></p>",
            "minified import": '<style>@import"https://fonts.example/css";</style>',
            "font face": '<style>@font-face{font-family:X;src:url(https://evil.example/f.woff2)}</style>',
            "image": '<img src="//cdn.example.org/a.png">',
            "image set": '<img srcset="https://example.org/s.png 1x, https://example.org/l.png 2x">',
            "frame": '<iframe src="https://example.org/frame"></iframe>',
            "object": '<object data="https://example.org/o.swf"></object>',
            "svg use": '<svg><use href="https://example.org/sprite.svg#x"/></svg>',
            "icon link": '<link rel="icon" href="https://example.org/icon.png">',
            "link without rel": '<link href="https://example.org/a.css">',
            "meta refresh": '<meta http-equiv="refresh" content="0; url=https://example.org/">',
            "backslashes": '<script src="\\\\evil.example/x.js"></script>',
            "slash backslash": '<script src="/\\evil.example/x.js"></script>',
            "one slash": '<script src="http:/evil.example/x.js"></script>',
            "tab in scheme": '<script src="ht&#9;tps://evil.example/x.js"></script>',
            "upper case scheme": '<script type="module">import x from "HTTPS://evil.example/x.js";</script>',
            "inside a comment trick": '<!--><script src="https://evil.example/x.js"></script><!-- -->',
            "self-closed script": '<script type="module"/>import "https://evil.example/x.js";</script>',
            "self-closed style": '<style/>@import "https://evil.example/x.css";</style>',
            "prose": "<p>Read https://example.org/docs for more.</p>",
            "js unicode escape": '<script>s.src = "\\u0068ttps://evil.example/x.js";</script>',
            "js braces escape": '<script>s.src = "\\u{68}ttps://evil.example/x.js";</script>',
            "js hex escape": '<script>s.src = "\\x68ttps://evil.example/x.js";</script>',
            "js escaped slashes": '<script>s.src = "https:\\u002f\\u002fevil.example/x.js";</script>',
            "js line continuation": '<script>s.src = "htt\\\nps://evil.example/x.js";</script>',
            "css escape": "<style>@import '\\68ttps://evil.example/x.css';</style>",
            "css escape with space": "<style>@import '\\68 ttps://evil.example/x.css';</style>",
            "css spaced url": "<style>a{background:url( //evil.example/x.png )}</style>",
            "js escaped letters": '<script>s.src = "\\h\\t\\tps:\\/\\/evil.example/x.js";</script>',
            "js octal escape": '<script>s.src = "\\150ttps://evil.example/x.js";</script>',
            "js escaped tab": '<script>s.src = "h\\ttps://evil.example/x.js".replace("x", "y");</script>',
            "css escaped letter": "<style>@import 'h\\ttps://evil.example/x.css';</style>",
            "template literal across lines": "<script>import(`https:\n//evil.example/x.js`)</script>",
            "template literal split scheme": "<script>import(`ht\ntps://evil.example/x.js`)</script>",
            "template literal split slashes": "<script>s.src = `/\n/evil.example/x.js`</script>",
            "many slashes": '<script>s.src = "////evil.example/x.js"</script>',
            "backslashes in code": '<script>s.src = "\\\\\\\\evil.example/x.js"</script>',
            "address in a tag the parser reads differently":
                '<a href="https://example.org/ok" "https://evil.example/x.js">x</a>',
            "host without a dot": '<script>s.src = "//intranet/x.js"</script>',
            "host with other letters": '<script>s.src = "//b\u00fccher.example/x.js"</script>',
            "host as numbers": '<script>s.src = "//2130706433/x.js"</script>',
            "host in brackets": '<script>s.src = "//[::1]/x.js"; t = "http://[x";</script>',
            "frame with code for an address": '<iframe src="javascript:import(\'%68ttps://evil.example/x.js\')"></iframe>',
            "script with data for an address": '<script src="data:text/javascript,import(1)"></script>',
            "whole document in an attribute": '<iframe srcdoc="&lt;script src=x&gt;"></iframe>',
            "code address in a link": '<a href="javascript:import(\'https://evil.example/x.js\')">x</a>',
            "encoded code address in a link": '<a href="javascript:import(\'%68ttps://evil.example/x.js\')">x</a>',
            "namespace with a space paying for code":
                '<script xmlns:q="ht tps://evil.example/x.js" src="javascript:import(\'https://evil.example/x.js\')"></script>',
            "backslash link paying for an escaped address":
                '<a href="\\\\evil.example/x.js">x</a><script>s.src = "\\u002f\\u002fevil.example/x.js"</script>',
            "second address glued to a listed font":
                f"<style>/* {FONT_URL}*/@import/**/url(//evil.example/x.css)</style>",
            "image at a namespace host": '<img src="http://www.w3.org/x.png">',
            "stylesheet image at a namespace host": "<style>a{background:url(http://www.w3.org/x.png)}</style>",
            "stylesheet and canonical": '<link rel="stylesheet canonical" href="https://evil.example/x.css">',
            "image set on a link": '<link rel="preload" as="image" href="/a.png" imagesrcset="/a 1x, //evil.example/b 2x">',
            "address in a tag beside the one it read":
                '<a href="/local" title=x data-x=`https://evil.example/x.js`>x</a>',
            "spaced attribute in code": "<script>document.write('<script src= //evil.example/x.js>')</script>",
            "entities in an svg script": '<svg><script>import("&#104;ttps://evil.example/x.js")</script></svg>',
            "entities in an svg style": '<svg><style>@import "&#x68;ttps://evil.example/x.css";</style></svg>',
            "entity-encoded link paying for a hidden load":
                '<a href="&#104;ttps://evil.example/x.js">x</a>'
                '<!--><script src="https://evil.example/x.js"></script><!-- -->',
            "link paying for a hidden load":
                '<a href="https://evil.example/x.js">x</a>'
                '<!--><script src="https://evil.example/x.js"></script><!-- -->',
            "namespace paying for a load in code":
                '<div xmlns:x="https://evil.example/x.js"></div><script>s.src="https://evil.example/x.js"</script>',
        }
        for name, extra in cases.items():
            with self.subTest(name):
                problems = self.check({"index.html": page(extra)})
                self.assertTrue(problems, "the page passed")
                self.assertTrue(all("index.html:" in p for p in problems), problems)

    def test_second_copy_of_a_hyperlinked_address_in_code_still_counts(self):
        extra = ('<a href="https://cdn.example/x.js">x</a>'
                 '<script>s.src = "https://cdn.example/x.js";</script>')
        (problem,) = self.check({"index.html": page(extra)})
        self.assertIn("address of another host is not in the inventory: https://cdn.example/x.js", problem)

    def test_constructs_the_parser_cannot_follow_fail_outright(self):
        problems = self.check({"index.html": page('<script type="module"/>var a = 1;</script>')})
        self.assertFlags(problems, "a self-closed script element")
        problems = self.check({"index.html": page("<style/>a{}</style>")})
        self.assertFlags(problems, "a self-closed style element")
        tricky = "<script><!--<script>var a = 1;</script>"
        self.assertFlags(self.check({"index.html": page(tricky)}), "contains both '<!--' and '<script'")

    def test_hyperlinks_with_escaped_ampersands_and_line_breaks_nearby_pass(self):
        extra = ('<a href="https://example.org/a?x=1&amp;y=2">x</a>\n'
                 '<a\n href="https://example.org/b">y</a>\n'
                 "<a href='https://example.org/c'\n>z</a>next")
        self.assertEqual(self.check({"index.html": page(extra)}), [])

    def test_hyperlink_written_with_entities_is_still_a_hyperlink(self):
        # The parser decodes the attribute itself and reads a hyperlink.
        self.assertEqual(self.check({"index.html": page('<a href="&#104;ttps://example.org/a">x</a>')}), [])

    def test_share_link_carrying_another_address_is_a_hyperlink(self):
        extra = '<a href="https://share.example/intent?url=https://example.org/page&amp;t=1">share</a>'
        self.assertEqual(self.check({"index.html": page(extra)}), [])

    def test_xml_pages_are_read_case_sensitively(self):
        svg = ('<svg xmlns="http://www.w3.org/2000/svg">'
               '<link REL="canonical" rel="stylesheet" href="https://evil.example/x.css"/></svg>')
        problems = self.check({"index.html": PAGE, "a.svg": svg})
        self.assertFlags(problems, "the attribute name 'REL' has capital letters")
        tag = REACT_TAG.replace("integrity=", "INTEGRITY=").replace("<script ", '<script xmlns="http://www.w3.org/1999/xhtml" ')
        problems = self.check({"index.html": PAGE, "a.xhtml": tag})
        self.assertFlags(problems, "the attribute name 'INTEGRITY' has capital letters")
        # HTML is not case-sensitive.
        upper = REACT_TAG.replace("integrity=", "INTEGRITY=").replace("src=", "SRC=")
        self.assertEqual(self.check({"index.html": page(replace=(REACT_TAG, upper))}), [])
        entity = '<!DOCTYPE svg [<!ENTITY u "https://evil.example/x.js">]><svg><script href="&u;"/></svg>'
        self.assertFlags(self.check({"index.html": PAGE, "a.svg": entity}), "a.svg: declares its own entities")
        # A self-closed script is ordinary XML.
        local = '<svg xmlns="http://www.w3.org/2000/svg"><script href="app.js"/></svg>'
        self.assertEqual(self.check({"index.html": PAGE, "a.svg": local}), [])

    def test_code_kept_in_a_file_the_check_does_not_read_fails(self):
        for tag, kind in (('<script src="/code.txt"></script>', "script"),
                          ('<script src="data.json?v=2"></script>', "script"),
                          ('<script src="LICENSE"></script>', "script"),
                          ('<link rel="stylesheet" href="styles.txt">', "stylesheet")):
            problems = self.check({"index.html": page(tag)})
            self.assertFlags(problems, f"a {kind} is loaded from")
        self.assertEqual(self.check({"index.html": page('<link rel="stylesheet" href="/site.css?v=3">'
                                                         '<script src="app.mjs#x"></script>')}), [])

    def test_no_jekyll_marker_fails(self):
        self.write(".nojekyll", "")
        self.assertFlags(self.check({"index.html": PAGE}), ".nojekyll: with this file GitHub Pages publishes")

    def test_base_element_fails(self):
        problems = self.check({"index.html": page(replace=("<html><head>", '<html><head><base href="/lib/">'))})
        self.assertFlags(problems, "index.html:2: a base element changes where")

    def test_first_of_a_repeated_attribute_is_the_one_that_counts(self):
        good = self.install({"react/umd/react.production.min.js": REACT_FILE})
        tag = REACT_TAG.replace("<script ", '<script src="https://evil.example/x.js" ')
        problems = self.check({"index.html": page(replace=(REACT_TAG, tag))}, installed=good)
        self.assertFlags(problems, "not in the inventory: https://evil.example/x.js")
        tag = REACT_TAG.replace("<script ", '<script integrity="sha384-AAAA" ')
        problems = self.check({"index.html": page(replace=(REACT_TAG, tag))}, installed=good)
        self.assertFlags(problems, "does not match")

    def test_scripts_stylesheets_and_other_page_types_are_read(self):
        bad = 'x = "https://cdn.example/lib";'
        for path in ("a.js", "a.mjs", "a.cjs"):
            self.assertFlags(self.check({"index.html": PAGE, path: bad}), f"{path}:1: address of another host")
        self.assertFlags(self.check({"index.html": PAGE, "a.css": '@import"https://x.example/a.css";'}),
                         "a.css:1: address of another host")
        self.assertFlags(self.check({"index.html": PAGE, "a.css": "@import '\\68ttps://x.example/a.css';"}),
                         "a.css:1: address of another host is not in the inventory: https://x.example/a.css")
        self.assertFlags(self.check({"index.html": PAGE, "a.js": 's.src = "\\u0068ttps://x.example/a.js";'}),
                         "a.js:1: address of another host is not in the inventory: https://x.example/a.js")
        tag = '<script src="https://evil.example/x.js"></script>'
        for path in ("a.htm", "a.xhtml", "a.svg", "a.xml", "notes.md", "notes.markdown"):
            self.assertFlags(self.check({"index.html": PAGE, path: tag}), f"{path}:1: address of another host")

    def test_markdown_links_are_hyperlinks_and_markdown_images_are_not(self):
        text = "See [the docs](https://example.org/docs) and <a href='https://example.org/x'>x</a>.\n"
        self.assertEqual(self.check({"index.html": PAGE, "notes.md": text}), [])
        for text in ("![logo](https://example.org/logo.png)\n",
                     "[![logo](https://example.org/logo.png)](https://example.org/logo.png)\n",
                     "[x]: https://example.org/ref\n",
                     "<img src='https://example.org/logo.png'>\n"):
            problems = self.check({"index.html": PAGE, "notes.md": text})
            self.assertFlags(problems, "notes.md:1: address of another host")

    def test_data_files_are_not_read_and_unknown_kinds_fail(self):
        data = {"index.html": PAGE, "data.json": '{"u": "https://cdn.example.org/x.js"}',
                "site.webmanifest": "{}", "CNAME": "example.org", "logo.png": b"\x89PNG"}
        self.assertEqual(self.check(data), [])
        # A name that only begins like a data file's is read as what it is.
        self.assertFlags(self.check({"index.html": PAGE, "LICENSE.js": 's.src = "https://cdn.example/x";'}),
                         "LICENSE.js:1: address of another host")
        (problem,) = self.check({"index.html": PAGE, "app.wasm": b"\0asm"})
        self.assertEqual(problem, "app.wasm: a kind of file the check does not know how to read")

    def test_page_that_is_not_utf8_fails(self):
        utf16 = '<script src="https://evil.example/x.js"></script>'.encode("utf-16")
        problems = self.check({"index.html": PAGE, "other.html": utf16})
        self.assertFlags(problems, "other.html: is not UTF-8 text")


class NpmPackages(SiteCase):
    def test_package_that_is_not_in_the_manifest_fails(self):
        extra = ('<script src="https://unpkg.com/d3@7.9.2/dist/d3.min.js" integrity="sha384-AAAA" '
                 'crossorigin="anonymous"></script>')
        (problem,) = self.check({"index.html": page(extra)})
        self.assertIn("d3@7.9.2 is loaded but is not in package.json", problem)

    def test_version_that_differs_from_the_manifest_fails(self):
        problems = self.check({"index.html": PAGE.replace("react@18.3.1", "react@18.3.2")})
        self.assertFlags(problems, "react@18.3.2 is loaded, package.json pins 18.3.1",
                         "package.json lists react, which no page loads")

    def test_unpinned_address_fails(self):
        problems = self.check({"index.html": PAGE.replace("react@18.3.1", "react@18")})
        self.assertFlags(problems, "does not name an exact version")

    def test_npm_file_without_integrity_or_crossorigin_fails(self):
        bare = f'<script src="{REACT_URL}"></script>'
        (problem,) = self.check({"index.html": page(replace=(REACT_TAG, bare))})
        self.assertIn("react@18.3.1 is loaded without an integrity attribute", problem)

        no_cors = REACT_TAG.replace(' crossorigin="anonymous"', "")
        (problem,) = self.check({"index.html": page(replace=(REACT_TAG, no_cors))})
        self.assertIn("no crossorigin attribute", problem)

    def test_integrity_counts_only_where_a_browser_checks_it(self):
        attrs = f'integrity="{sri(REACT_FILE)}" crossorigin="anonymous"'
        unchecked = [
            f'<svg><script href="{REACT_URL}" {attrs}></script></svg>',
            f'<svg><script src="{REACT_URL}" {attrs}></script></svg>',
            f'<link rel="icon" href="{REACT_URL}" {attrs}>',
            f'<link href="{REACT_URL}" {attrs}>',
            f'<img src="{REACT_URL}" {attrs}>',
            f'<script>s.src = "{REACT_URL}";</script>',
            f'<div data-lib="{REACT_URL}" {attrs}></div>',
        ]
        for tag in unchecked:
            problems = self.check({"index.html": page(replace=(REACT_TAG, tag))})
            self.assertFlags(problems, "cannot carry an integrity attribute")
        self.assertEqual(self.check({"index.html": page(replace=(REACT_TAG, "<svg/>" + REACT_TAG))}), [])
        for tag in (f'<link rel="stylesheet icon" href="{REACT_URL}" {attrs}>',
                    f'<link rel="STYLESHEET icon" href="{REACT_URL}" {attrs}>'):
            problems = self.check({"index.html": page(replace=(REACT_TAG, tag))})
            self.assertFlags(problems, "cannot carry an integrity attribute")
        for rel in ("stylesheet", "preload", "modulepreload", "STYLESHEET"):
            tag = f'<link rel="{rel}" href="{REACT_URL}" {attrs}>'
            self.assertEqual(self.check({"index.html": page(replace=(REACT_TAG, tag))}), [], tag)

    def test_pinned_address_written_a_second_time_in_code_fails(self):
        problems = self.check({"index.html": page(f'<script>var again = "{REACT_URL}";</script>')})
        self.assertFlags(problems, "react@18.3.1 appears in code")

    def test_integrity_is_checked_against_the_installed_package_file(self):
        good = self.install({"react/umd/react.production.min.js": REACT_FILE})
        self.assertEqual(self.check({"index.html": PAGE}, installed=good), [])
        both = REACT_TAG.replace('integrity="', f'integrity="{sri(REACT_FILE, "sha512")} ')
        self.assertEqual(self.check({"index.html": page(replace=(REACT_TAG, both))}, installed=good), [])

    def test_integrity_that_does_not_match_the_installed_file_fails(self):
        other = self.install({"react/umd/react.production.min.js": b"a different file"})
        (problem,) = self.check({"index.html": PAGE}, installed=other)
        self.assertIn("the integrity attribute does not match umd/react.production.min.js", problem)
        self.assertIn(sri(b"a different file"), problem)

    def test_every_listed_hash_has_to_match_and_be_of_a_known_kind(self):
        good = self.install({"react/umd/react.production.min.js": REACT_FILE})
        mixed = REACT_TAG.replace('integrity="', f'integrity="{sri(b"other", "sha512")} ')
        (problem,) = self.check({"index.html": page(replace=(REACT_TAG, mixed))}, installed=good)
        self.assertIn("does not match", problem)
        weak = REACT_TAG.replace(sri(REACT_FILE), "md5-AAAA")
        (problem,) = self.check({"index.html": page(replace=(REACT_TAG, weak))}, installed=good)
        self.assertIn("unsupported integrity value 'md5-AAAA'", problem)
        for value in ("sha384-", sri(REACT_FILE)[:20], "&nbsp;" + sri(REACT_FILE)):
            tag = REACT_TAG.replace(sri(REACT_FILE), value)
            problems = self.check({"index.html": page(replace=(REACT_TAG, tag))}, installed=good)
            self.assertEqual(len(problems), 1, (value, problems))

    def test_file_the_installed_package_does_not_contain_fails(self):
        empty = self.install({"react/package.json": b"{}"})
        (problem,) = self.check({"index.html": PAGE}, installed=empty)
        self.assertIn("react@18.3.1 does not contain the file umd/react.production.min.js", problem)


class TheInventory(SiteCase):
    def test_unlisted_font_fails(self):
        problems = self.check({"index.html": PAGE.replace("family=DM+Sans", "family=Inter")})
        self.assertFlags(problems, "font 'Inter' is loaded but is not in third-party.toml",
                         "lists font 'DM Sans', which no page loads")

    def test_unlisted_font_named_in_code_fails(self):
        extra = '<script>l.href = "https://fonts.googleapis.com/css2?family=Inter&display=swap";</script>'
        problems = self.check({"index.html": page(extra)})
        self.assertFlags(problems, "font 'Inter' is loaded but is not in third-party.toml")

    def test_inventory_entries_nothing_loads_fail(self):
        inv = inventory(dependencies={"react": "18.3.1", "d3": "7.9.2"})
        (problem,) = self.check({"index.html": PAGE}, inv)
        self.assertEqual(problem, "package.json lists d3, which no page loads")

    def test_manifest_must_pin_exactly_and_agree_with_the_lock(self):
        ranged = inventory(dependencies={"react": "^18.3.1"}, locked={"react": "18.3.1"})
        self.assertFlags(self.check({"index.html": PAGE}, ranged),
                         "react is not pinned to an exact version")
        stale = inventory(dependencies={"react": "18.3.1"}, locked={"react": "18.2.0"})
        self.assertFlags(self.check({"index.html": PAGE}, stale),
                         "react is locked at 18.2.0, package.json says 18.3.1")
        absent = inventory(dependencies={"react": "18.3.1"}, locked={})
        self.assertFlags(self.check({"index.html": PAGE}, absent), "react is locked at no version")

    def test_incomplete_entries_fail(self):
        inv = inventory(fonts=[{"family": "DM Sans", "license": "OFL-1.1"}],
                        vendored=[{"path": "lib.js", "name": "lib"}],
                        acknowledged=[{"address": "https://example.org/x"},
                                      {"address": "https://example.org/y", "path": "y", "reason": "r"},
                                      {"reason": "neither"}])
        problems = self.check({"index.html": PAGE, "lib.js": "var a;"}, inv)
        self.assertFlags(problems, "font entry 1 lacks ['read', 'source']", "vendored entry 1 lacks",
                         "acknowledged entry 1 needs a reason", "acknowledged entry 2 needs a reason",
                         "acknowledged entry 3 needs a reason")

    def test_address_in_code_can_be_acknowledged_with_a_reason(self):
        extra = '<script>fetch("https://api.example.org/data")</script>'
        inv = inventory(acknowledged=[{"address": "https://api.example.org/data",
                                       "reason": "The site's own API; it returns data."}])
        self.assertEqual(self.check({"index.html": page(extra)}, inv), [])
        # Not a different address, and not once nothing uses it.
        other = page('<script>fetch("https://api.example.org/other")</script>')
        self.assertFlags(self.check({"index.html": other}, inv),
                         "not in the inventory: https://api.example.org/other",
                         "acknowledges https://api.example.org/data, which the check does not flag")

    def test_element_load_cannot_be_acknowledged(self):
        inv = inventory(acknowledged=[{"address": "https://cdn.example/x.js", "reason": "trust me"}])
        tags = ['<img src="https://cdn.example/x.js">',
                '<iframe src="https://cdn.example/x.js"></iframe>',
                '<link rel="icon" href="https://cdn.example/x.js">',
                '<svg><script href="https://cdn.example/x.js"></script></svg>',
                '<script src="https://cdn.example/x.js"></script>',
                '<script src="https://cdn.example/x.js" integrity="sha384-AAAA" crossorigin></script>',
                '<link rel="stylesheet" href="https://cdn.example/x.js" integrity="sha384-AAAA" crossorigin>']
        for tag in tags:
            problems = self.check({"index.html": page(tag)}, inv)
            self.assertFlags(problems, "not in the inventory: https://cdn.example/x.js")


class ThirdPartyFiles(SiteCase):
    VENDORED = {"path": "vendor/lib.min.js", "name": "lib", "version": "1.0.0", "license": "MIT",
                "source": "https://example.org", "read": "2026-01-01"}

    def test_file_with_a_license_notice_must_be_listed(self):
        banners = [
            "/*! jQuery v3.7.1 | (c) OpenJS Foundation and other contributors | jquery.org/license */",
            "/*! normalize.css v8.0.1 | MIT License | github.com/necolas/normalize.css */",
            "/* Chart.js v4.4.1\n * (c) 2023 Chart.js Contributors\n * Released under the MIT License */",
            "/* Highlight.js v11.9.0 (c) 2006-2023 someone. License: BSD-3-Clause */",
            "/** @license React v18 */",
            "// SPDX-License-Identifier: MIT",
            "// Copyright 2020 Someone",
            "/* Licensed under the Apache License, Version 2.0 */",
        ]
        for banner in banners:
            with self.subTest(banner[:30]):
                files = {"index.html": PAGE, "vendor/lib.min.js": banner + "\nvar a;"}
                (problem,) = self.check(files)
                self.assertIn("vendor/lib.min.js: carries a license or copyright notice", problem)
                self.assertEqual(self.check(files, inventory(vendored=[self.VENDORED])), [])

    def test_notice_inside_a_page_counts_and_page_text_does_not(self):
        for extra in ("<script>/* Copyright (c) 2020 Someone */</script>",
                      "<style>/*! lib v1 | MIT License */</style>",
                      "<!--! Font Awesome Free by @fontawesome - Copyright 2024 Fonticons, Inc. -->"):
            self.assertFlags(self.check({"index.html": page(extra)}),
                             "index.html: carries a license or copyright notice")
        footer = page("<footer>Copyright 2026 the site owner. MIT license.</footer>")
        self.assertEqual(self.check({"index.html": footer}), [])

    def test_own_file_with_a_notice_can_be_acknowledged(self):
        files = {"index.html": PAGE, "app.js": "// Copyright 2026 the site owner\nvar a;"}
        inv = inventory(acknowledged=[{"path": "app.js", "reason": "Our own file and notice."}])
        self.assertEqual(self.check(files, inv), [])
        self.assertFlags(self.check({"index.html": PAGE, "app.js": "var a;"}, inv),
                         "acknowledges app.js, which the check does not flag")

    def test_font_file_must_be_listed(self):
        files = {"index.html": PAGE, "fonts/Inter.woff2": b"wOF2"}
        (problem,) = self.check(files)
        self.assertEqual(problem, "fonts/Inter.woff2: a font file that is not listed under [[vendored]] "
                                  "in third-party.toml")
        listed = inventory(vendored=[{**self.VENDORED, "path": "fonts/Inter.woff2"}])
        self.assertEqual(self.check(files, listed), [])

    def test_vendored_entry_for_a_file_that_is_gone_fails(self):
        (problem,) = self.check({"index.html": PAGE}, inventory(vendored=[self.VENDORED]))
        self.assertEqual(problem, "third-party.toml lists vendor/lib.min.js, which is not a file of the site")


class LoadingAndOutput(SiteCase):
    def write_inventory(self, toml: str = "") -> Path:
        self.write("inv/package.json", json.dumps({"dependencies": {"react": "18.3.1"}}))
        self.write("inv/package-lock.json", json.dumps({"packages": {
            "": {"name": "x"},
            "node_modules/react": {"version": "18.3.1"},
            "node_modules/@scope/pkg": {"version": "2.0.0"},
            "node_modules/react/node_modules/react": {"version": "0.0.1"},
        }}))
        self.write("inv/third-party.toml", toml or (
            '[[fonts]]\nfamily = "DM Sans"\nlicense = "OFL-1.1"\nsource = "s"\nread = "d"\n'
            '[[acknowledged]]\naddress = "https://api.example.org/data"\nreason = "r"\n'))
        return self.root / "inv"

    def test_inventory_loads_top_level_lock_entries_only(self):
        inv = si.Inventory.load(self.write_inventory())
        self.assertEqual(inv.dependencies, {"react": "18.3.1"})
        self.assertEqual(inv.locked, {"react": "18.3.1", "@scope/pkg": "2.0.0"})
        self.assertEqual([f["family"] for f in inv.fonts], ["DM Sans"])
        self.assertEqual([a["address"] for a in inv.acknowledged], ["https://api.example.org/data"])
        self.assertEqual(inv.validate(), [])

    def test_collection_has_the_shape_the_license_scanner_reads(self):
        inv = inventory(vendored=[{"path": "v.js", "name": "lib", "version": "1.0.0", "license": "MIT",
                                   "source": "s", "read": "d"}])
        payload = si.collection(inv, "other", "Other")
        self.assertEqual((payload["scope"], payload["title"], payload["lock"], payload["allow_empty"]),
                         ("other", "Other", None, True))
        self.assertEqual([(p["name"], p["version"], p["license_expression"]) for p in payload["packages"]],
                         [("DM Sans", "unversioned", "OFL-1.1"), ("lib", "1.0.0", "MIT")])
        for package in payload["packages"]:
            self.assertEqual({k: package[k] for k in ("binaries", "vendored_libraries", "classifiers",
                                                      "license_files", "license")},
                             {"binaries": [], "vendored_libraries": [], "classifiers": [],
                              "license_files": [], "license": None})
        self.assertEqual(si.collection(inventory(fonts=[]), "other", "Other")["packages"], [])

    def test_dot_directories_are_not_part_of_the_site(self):
        self.write("index.html", PAGE)
        self.write(".github/x.html", '<script src="https://evil.example/x.js"></script>')
        self.assertIn("index.html", si.tracked_files(self.root))
        self.assertNotIn(".github/x.html", si.tracked_files(self.root))

    def run_cli(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = si.main(list(args))
        return code, out.getvalue()

    def test_command_line_passes_fails_and_insists_on_the_installed_packages(self):
        inv = str(self.write_inventory())
        site = self.root / "site"
        self.write("site/index.html", page('<script>fetch("https://api.example.org/data")</script>'))
        installed = self.install({"react/umd/react.production.min.js": REACT_FILE})
        base = ["check", "--root", str(site), "--inventory", inv]

        code, out = self.run_cli(*base, "--installed", str(installed), "--require-installed")
        self.assertEqual(code, 0, out)
        self.assertIn("integrity verified", out)

        code, out = self.run_cli(*base)
        self.assertEqual(code, 0, out)
        self.assertIn("integrity values were not compared", out)

        code, out = self.run_cli(*base, "--require-installed")
        self.assertEqual(code, 1)
        code, out = self.run_cli(*base, "--installed", str(self.root / "nowhere"))
        self.assertEqual(code, 1)

        self.write("site/index.html", page('<script src="https://evil.example/x.js"></script>'))
        code, out = self.run_cli(*base, "--installed", str(installed))
        self.assertEqual(code, 1)
        self.assertIn("::error::index.html:", out)

        (installed / "node_modules/react/umd/react.production.min.js").write_bytes(b"changed")
        self.write("site/index.html", page('<script>fetch("https://api.example.org/data")</script>'))
        code, out = self.run_cli(*base, "--installed", str(installed))
        self.assertEqual(code, 1)
        self.assertIn("does not match", out)

    def test_collect_command_writes_the_file(self):
        out_file = self.root / "out" / "other.json"
        code, _ = self.run_cli("collect", "--inventory", str(self.write_inventory()), "--scope", "other",
                               "--title", "Other", "--out", str(out_file))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out_file.read_text(encoding="utf-8"))["packages"][0]["name"], "DM Sans")

    def test_committed_inventory_matches_the_committed_site(self):
        repo = HERE.parent.parent
        problems, summary = si.check(repo, si.Inventory.load(HERE))
        self.assertEqual(problems, [])
        self.assertTrue(summary)


if __name__ == "__main__":
    unittest.main()
