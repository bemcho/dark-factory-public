# Offline preview dependencies

Unmodified browser distributions (no runtime package installation or CDN):

- @highlightjs/cdn-assets 11.12.0, BSD-3-Clause, `highlight.min.js`, `styles/github.min.css`, and the supplemental Julia, Dockerfile and PowerShell minified language modules.
- markdown-it 15.0.3, MIT, `dist/browser/markdown-it.umd.min.js`.
- mermaid 11.12.2, MIT, `dist/mermaid.min.js`.

Each adjacent LICENSE is copied from the associated npm distribution. To refresh,
download pinned releases with `npm pack`, review the package and license, copy
the specified distribution files, and exercise the monitor browser fixtures.
Source tarball SHA-256 digests for these releases:

    b8a006d30f45afe783072569f3d69c5b60c0e7b9ca28cd474e12f2584e2a3bd9  highlightjs-cdn-assets-11.12.0.tgz
    98a7453983ab0e268c17dbd5260bf7190ba46b4cca912327fc1c1a2578e4b56d  markdown-it-15.0.3.tgz
    c4ab1840638b1735135090c667382e89cc353b46b56761514a3d0a8a80963832  mermaid-11.12.2.tgz
