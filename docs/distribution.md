# Distribution

How tackbox gets the third-party engines it runs. The requirements and
platforms are in the [README](../README.md#requirements).

`uvx tackbox@latest` installs one platform wheel, `tackbox`. It carries
tackbox's own code - the CLI, the Go analyzers, `javalint.jar` and the rules -
and the pins of every third-party engine: a source URL and sha256 per
platform (`tackbox/engines.json`, from
[engines/manifest.json](../engines/manifest.json)) and the npm lockfile
(`tackbox/vendor`, from
[engines/vendor/package-lock.json](../engines/vendor/package-lock.json)). It
ships no third-party binary. Besides flake8 and pyflakes it depends on
`ast-grep-cli`, upstream's own PyPI distribution of ast-grep, except on
Android, where it has no wheel.

## Where each engine comes from

| Engine | Linux, macOS, Windows | Android (Termux) |
| --- | --- | --- |
| opengrep | its GitHub release; on Windows the zip, with its DLLs | the static Linux arm64 release binary |
| jscpd | its npm platform package from the npm registry | the crates.io crate, built with the system Rust toolchain |
| Node.js | the `node` on PATH if it fits; else the nodejs.org build | the `node` on PATH (Termux `nodejs-lts`) |
| ESLint, markdownlint and their parsers | `npm ci --ignore-scripts` of the pinned lockfile from the npm registry, run by the chosen Node.js's npm | the same, with Termux's npm |
| ast-grep | the `ast-grep-cli` wheel from PyPI, installed with tackbox | the crates.io crate, built with the system Rust toolchain |

A Node.js fits when its version is in `^20.19.0 || ^22.13.0 || >=24.0.0`, the
range every pinned npm package supports. Go and Java stay host toolchains:
tackbox compiles nothing for them.

## The store

Each artifact is fetched once, on the first run that needs it, and verified
against its pinned sha256 before anything is unpacked; npm verifies every
package against the lockfile's integrity hashes, and cargo every crate
against its `Cargo.lock`. The result lands in a per-user store:
`$TACKBOX_STORE`, else `$XDG_DATA_HOME/tackbox/store` (default
`~/.local/share/tackbox/store`). An entry's directory is named after the
artifact and the digest of its pin, `opengrep-2.2.0-<digest>`, so tackbox
versions that pin the same artifact share it and different pins coexist.

An entry is built in a private directory under `.tmp` and appears by one
rename, so no run ever sees a half-unpacked tree. A per-entry OS lock makes
concurrent first runs fetch once; the others wait, and a run killed mid-fetch
leaves nothing that a later run trusts. A failure names the artifact, its
URL and the remedy.

Each entry records the tree it was installed with. `tackbox doctor` resolves
every engine, fetching what is absent, and reports where each came from; it
fails an entry whose files changed since install. Removing an entry's
directory makes the next run fetch it again.

## Installed tools

`TACKBOX_USE_INSTALLED=1` makes tackbox run the opengrep, jscpd, Node.js and
ast-grep found on PATH instead of the pinned ones. It is never automatic. For
each tool it uses, tackbox prints its path and version and whether that
matches the pin, for example:

```text
tackbox: TACKBOX_USE_INSTALLED: opengrep 1.9.0 at /usr/bin/opengrep differs from the pinned 2.2.0
```

The npm packages still come from the pinned lockfile, installed by the PATH
Node.js's npm. Findings then depend on the installed versions.

## Offline

A store is portable. Run `tackbox doctor` once on a machine with network
access, copy its store, and point `TACKBOX_STORE` at the copy; entries are
found by their pins, so nothing is fetched. `TACKBOX_USE_INSTALLED=1` covers
tools installed by other means, but the npm packages still need a store that
holds them.

## Android

Upstream publishes no Android build of Node.js, jscpd or ast-grep. tackbox
uses Termux's Node.js and npm, and builds the pinned jscpd and ast-grep crates
with Termux's Rust once per pin (`pkg install rust`); the build takes minutes
on a phone. opengrep's static Linux arm64 binary runs as is.

## Bumping an engine

Change its URL and sha256 in `engines/manifest.json`, or regenerate
`engines/vendor/package-lock.json`. The next tackbox release carries the new
pins; no other project is published. How the wheels are built:
[CONTRIBUTING.md](../CONTRIBUTING.md#releases).
