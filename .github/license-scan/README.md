# Third-party inventory and license scan

The site has no build step. What it takes from other people is what its pages
load from other hosts. This directory is the written record of that material,
and the `License Scan` workflow (`.github/workflows/license-scan.yml`) checks
on every pull request and every push that

- the record matches what the pages actually load,
- each npm file a page loads carries an `integrity` value that matches the
  file in the pinned package, so a browser runs only the scanned packages'
  files, and
- every item's license is on the allow list in `.github/license-policy.toml`.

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

**Anything else from another host** (an image, a frame, a script from a host
other than the two npm CDNs) fails the check: the scan has no way to learn its
license. Load it from an npm CDN, or copy it into the repository and list it
under `[[vendored]]`.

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

It reads addresses written out in the site's files. An address a script
assembles while the page runs is not seen. Fonts are served by Google at
whatever version is current, so the font entries record a license and no
version.
