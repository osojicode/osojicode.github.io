# Third-party inventory and license scan

The site has no build step. What it takes from other people is what its pages
load from other hosts. This directory is the written record of that material,
and the `License Scan` workflow (`.github/workflows/license-scan.yml`) checks
on every pull request to `main`, on every push to `main` and weekly that

- the record matches what the pages actually load,
- each npm file a page loads carries an `integrity` value that matches the
  file in the pinned package, so a browser runs only the scanned packages'
  files, and
- every item's license is on the allow list in `.github/license-policy.toml`.

`license-scan` is a required status check on `main`, and `main` takes changes
only through pull requests: a change cannot be merged, and so cannot be
published, while the check fails.

| File | What it holds |
|---|---|
| `package.json` | The npm packages the pages load from a CDN, each at an exact version |
| `package-lock.json` | Those packages and everything they depend on, pinned |
| `third-party.toml` | Fonts, and any third-party file kept in the repository |
| `site_inventory.py` | The check that compares the pages with the three files above |
| `test_site_inventory.py` | Its tests |

Nothing in this directory is served: GitHub Pages does not publish directories
whose names start with a dot.

## Changing what the site loads

**A script or stylesheet from npm.** Load it with a `script` or `link`
element from `unpkg.com` or `cdn.jsdelivr.net/npm`, at an exact version and
naming the file, for example `https://unpkg.com/d3@7.9.2/dist/d3.min.js`. Put
the same name and version in `package.json`, then refresh the lock and
compute the file's integrity value from the installed package:

```bash
cd .github/license-scan
npm install --package-lock-only --ignore-scripts
npm ci --ignore-scripts
openssl dgst -sha384 -binary node_modules/d3/dist/d3.min.js | openssl base64 -A
```

Give the element `integrity="sha384-<that value>"` and
`crossorigin="anonymous"`. Commit the page, `package.json` and
`package-lock.json` together (`node_modules` is ignored). To upgrade, change
the version in the page and in `package.json`, then refresh the lock and the
integrity value the same way. To stop loading a package, remove it from both.

**A font from Google Fonts.** Add a `[[fonts]]` entry to `third-party.toml`
with the license read from the family's directory in
<https://github.com/google/fonts>.

**A third-party file copied into the repository.** Add a `[[vendored]]` entry
to `third-party.toml`.

**Anything else from another host.** The check finds every address of another
host written anywhere in a page, script or stylesheet. A plain hyperlink (an
`a` element, a `form` action, a `canonical` link) is fine. Any other address
fails: an image, a frame, a script from a host other than the two npm CDNs, an
address in a script or in the text of a page. The scan has no way to learn the
license of what is behind it. Load the material from an npm CDN, or copy it
into the repository and list it under `[[vendored]]`. If the address brings in
no third-party material (the site's own API, an address shown as text), add an
`[[acknowledged]]` entry to `third-party.toml` with the reason. An address
that a `script`, `link`, image or frame element loads cannot be acknowledged.

**A new kind of file.** A tracked file of a kind the check does not know how to
read fails, as does a font file that is not listed under `[[vendored]]`. A
script has to be kept in a `.js`, `.mjs` or `.cjs` file and a stylesheet in a
`.css` file.

**Things the check refuses because it cannot follow them:** a `base` element,
a `srcdoc` attribute, a frame or script whose address is `javascript:` or
`data:`, a self-closed `script` or `style` element in an HTML page, capital
letters in the attribute names of an SVG or XHTML file, and a `.nojekyll`
file.

## Running the check locally

```bash
python -m unittest discover -s .github/license-scan
python .github/license-scan/site_inventory.py check
```

That checks that each npm file has an integrity value. To also compare the
values with the package files, as the workflow does, install the lock first
(`npm ci --ignore-scripts` in this directory) and add
`--installed .github/license-scan`.

## What the check cannot see

- It is built to catch what gets added to a site in the ordinary course of
  work. It reads addresses in the forms a browser accepts and fails on what it
  cannot follow, but someone set on hiding an address from it, in a repository
  they can change, can also change the check.
- It reads addresses written out in the site's files. An address a script
  assembles while the page runs is not seen.
- It reads the files as they are published. If the site starts using a site
  generator's templates or data files, the check has to read the generated
  pages instead.
- Third-party code, text or images copied into the site's own files are found
  only when the file carries a license or copyright notice. A copied file with
  no notice, or an image, looks like the site's own work.
- Data files (`.json`, `.txt`, images) are not read.
- Fonts are served by Google at whatever version is current, so the font
  entries record a license and no version.
- GitHub Pages leaves dot directories unpublished only while the site is built
  by its default (Jekyll) build. A `.nojekyll` file or a build of your own
  changes that.
