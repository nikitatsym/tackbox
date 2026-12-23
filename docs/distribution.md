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
| ESLint, markdownlint and their parsers | `npm ci --ignore-scripts` of the pinned lockfile from the npm registry, run by the npm beside the chosen Node.js or on PATH, else by the nodejs.org build's npm | the same, with Termux's `npm` package |
| ast-grep | the `ast-grep-cli` wheel from PyPI, installed with tackbox | the crates.io crate, built with the system Rust toolchain |

A Node.js fits when its version is in `^22.18.0 || >=24.0.0`, the
range every pinned npm package supports. A fitting Node.js without npm still
runs the packages; only their first install fetches the nodejs.org build for
its npm. Go and Java stay host toolchains: tackbox compiles nothing for them.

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

Each entry records its pin and the tree it was installed with. A run uses an
entry only when that record names the pin and the entry holds the files the
pin promises; any other directory under the entry's name, such as one from a
copy cut short, is an error that names it. tackbox runs every engine by the
absolute path it resolved, so a store entry never falls back to a tool of the
same name on PATH, and a relative `TACKBOX_STORE` is taken relative to the
directory tackbox starts in.

`npm ci` runs with the npm settings that change what it installs held at
their defaults: dry run, lock-only, omitted dependency types, peer
dependency handling and install layout. Network, proxy, registry and
credential settings stay yours. The entry is kept only when every package of
the lockfile is installed at its locked version.

`tackbox doctor` resolves every engine, fetching what is absent, and reports
where each came from. It fails an entry whose files changed since install,
and npm packages from which the Node.js tackbox runs cannot resolve a module
tackbox loads. Removing an entry's directory makes the next run fetch it
again.

## Installed tools

`TACKBOX_USE_INSTALLED=1` makes tackbox run the opengrep, jscpd, Node.js and
ast-grep found on PATH instead of the pinned ones. Outside Android, ast-grep
is looked up past the directory of tackbox's own Python, which holds the
`ast-grep-cli` it depends on and which `uvx` puts first on PATH. It is never
automatic, and a tool it needs that is not installed is an error, not a
fallback to the pin. For each tool it uses, tackbox prints its path and
version and whether that matches the pin, for example:

```text
tackbox: TACKBOX_USE_INSTALLED: opengrep 1.9.0 at /usr/bin/opengrep differs from the pinned 2.2.0
```

The npm packages still come from the pinned lockfile, installed as without
the opt-in. Findings then depend on the installed versions.

## Offline

A store serves machines of the platform it was filled on (the same OS and
architecture, such as `linux-x86_64`), for the pins of the tackbox versions
that filled it. To fill one for an offline machine, run `tackbox fetch` with
the tackbox version that machine runs, on a networked machine of its
platform. It fetches every engine the platform pins, the nodejs.org Node.js
build included, and installs the npm packages. Ordinary runs and
`tackbox doctor` fetch that Node.js build only where no fitting Node.js is on
PATH or, to install the npm packages, where the fitting one has no npm; a
store they filled beside a fitting Node.js with npm lacks the build and
serves only machines that have a fitting Node.js. Copy the store directory
and point `TACKBOX_STORE` at the copy; entries are found by their pins, so
nothing is fetched.

The store holds the third-party engines only. The offline machine still
needs:

- tackbox and its Python dependencies (flake8, pyflakes, and `ast-grep-cli`
  outside Android) where `uvx` finds them without network, such as a uv cache
  that a networked run of the same `uvx tackbox@<version>` filled;
- Git, and Go or Java for repos with `.go` or `.java` files;
- on Android, Termux's Node.js; npm and Rust only to install npm packages
  or build crates the store lacks.

`TACKBOX_USE_INSTALLED=1` covers tools installed by other means, but the npm
packages still need a store that holds them.

## Android

Upstream publishes no Android build of Node.js, jscpd or ast-grep. tackbox
uses Termux's Node.js and npm (`pkg install nodejs-lts npm`; `nodejs-lts`
does not install npm itself), and builds the pinned jscpd and ast-grep
crates with Termux's Rust once per pin (`pkg install rust`). opengrep's static
Linux arm64 binary runs as is.

Building jscpd takes long, and a build that is cut off keeps nothing: the next
run starts over. The post-edit [agent hook](agent-hook.md) needs jscpd and can
time out during the build, so run `tackbox fetch` ahead of an edit session,
after the first install and after each update, with the tackbox version the hook
runs. It builds both crates and fetches the other engines.

## Bumping an engine

Change its URL and sha256 in `engines/manifest.json`, or regenerate
`engines/vendor/package-lock.json`. The next tackbox release carries the new
pins; no other project is published. How the wheels are built:
[CONTRIBUTING.md](../CONTRIBUTING.md#releases).
