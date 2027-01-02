# Distribution

Wheels are available for Linux x86_64 and arm64 (manylinux), macOS 15+ on
arm64, Windows x86_64 and [Android arm64](#android) (`android_24_arm64_v8a`,
Termux). See the [requirements](../README.md#requirements) before running lint.

`uvx tackbox@latest` installs a platform wheel with the CLI, Go and Markdown
analyzers, `javalint.jar` and the rules. Third-party engines come from
upstream, not inside the wheel. The wheel pins downloads in
[`tackbox/engines.json`](../engines/manifest.json) and
[the npm lockfile](../engines/vendor/package-lock.json). Python dependencies
are installed with tackbox.

## Where each engine comes from

| Engine | Linux, macOS, Windows | Android (Termux) |
| --- | --- | --- |
| opengrep | its GitHub release; on Windows the zip, with its DLLs | the static Linux arm64 release binary |
| jscpd | its npm platform package from the npm registry | the crates.io crate, built with the system Rust toolchain |
| Node.js | the `node` on PATH if it fits; else the nodejs.org build | the `node` on PATH (Termux `nodejs-lts`) |
| ESLint and its parsers | `npm ci --ignore-scripts` of the pinned lockfile from the npm registry, run by the npm beside the chosen Node.js or on PATH, else by the nodejs.org build's npm | the same, with Termux's `npm` package |
| ast-grep | the `ast-grep-cli` wheel from PyPI, installed with tackbox | the crates.io crate, built with the system Rust toolchain |
| PowerShell parser | the `tree-sitter` and `tree-sitter-pwsh` wheels from PyPI, installed with tackbox | their pinned source archives, built with the system C compiler |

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

`tackbox doctor` fetches or builds missing engines and shows their sources.
It checks for changed store files, unresolved npm modules and a PowerShell
parser that fails to load or differs from its pin. To reinstall a store entry,
remove its directory and run `tackbox fetch`.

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

Findings depend on the installed versions. The npm packages and the
PowerShell parser stay pinned.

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

- tackbox and its Python dependencies (flake8, pyflakes, and outside Android
  `ast-grep-cli`, `tree-sitter` and `tree-sitter-pwsh`) where `uvx` finds them
  without network, such as a uv cache that a networked run of the same
  `uvx tackbox@<version>` filled;
- Git, and Go or Java for repos with `.go` or `.java` files;
- on Android, Termux's Node.js and the same Python ABI as the machine that
  built the PowerShell parser.

Even with `TACKBOX_USE_INSTALLED=1`, the store must hold the npm packages
and, on Android, the PowerShell parser if needed.

## Android

In Termux, use Python 3.13+ and a [supported Node.js](#where-each-engine-comes-from).
Install npm separately from Node.js. Add `golang` for Go files and
`openjdk-17` for Java files as needed.

```sh
pkg install python uv git nodejs-lts npm rust
uvx tackbox@latest fetch
```

Run `fetch` before lint to build jscpd, ast-grep and the PowerShell parser.
For an [agent hook](../README.md#agent-hook), replace `latest` with the
adapter's version to avoid a hook timeout during the first jscpd build.
An interrupted build starts over. Repeat `fetch` after updating tackbox or Python.

Termux's `rust` package supplies clang for the PowerShell parser. Only
`fetch` and `doctor` build it, once per pin and Python ABI. Lint and the
hook need it only for PowerShell files. If it is missing, they fail with
instructions to run `tackbox fetch`.

## Bumping an engine

Update the URL and sha256 in `engines/manifest.json`, regenerate the npm
lockfile or change the dependency pin in `py/setup.py`. For the PowerShell
parser, keep both Python pins in sync with the Android entry and `VERSION` in
`py/tackbox/psgrammar.py`. For rumdl and other libraries compiled into the
Markdown analyzer, see [Releases](../CONTRIBUTING.md#releases).
