# Vendored front-end files

The app loads nothing from a CDN. Every third-party file it serves is committed here (or under
`../fonts/`) with its licence, and `tests/web/test_static_assets.py` checks the hash below.

| File | Package | Version | Licence | SHA-256 |
|------|---------|---------|---------|---------|
| `htmx.min.js` | `htmx.org` (npm, `dist/htmx.min.js`) | 2.0.11 | 0BSD (`htmx-LICENSE.txt`) | `d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717` |
| `../fonts/montserrat-{300,500,600}.woff2` | `@fontsource/montserrat` (npm, `files/montserrat-latin-*-normal.woff2`) | 5.3.0 | SIL OFL 1.1 (`../fonts/OFL.txt`) | see `../fonts/` |

To update htmx: download the npm tarball, check its `sha512` against the registry's `integrity`
field, copy `dist/htmx.min.js` here, and update the version and SHA-256 in this table.
