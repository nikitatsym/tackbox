# Contributing to tackbox

## Gate

Run `python3 dev.py hook` once per clone (on Windows, `py -3 dev.py hook`). It
sets the clone's `core.hooksPath` to the relative `.githooks`, so every
worktree runs its own checkout's [.githooks/pre-commit](.githooks/pre-commit),
which runs `dev.py check` with the first working Python 3.11+ among `python3`,
`python` and `py -3`. It refuses to replace another hooks setup: a
`core.hooksPath` that is already set, or hooks already in `.git/hooks`
(`pre-commit uninstall` removes the pre-commit framework's). The hook checks
the working tree, not just what is staged. CI runs the identical gate. The
gate is [dev.py](dev.py), with text hygiene in [hygiene.py](hygiene.py).

The following host toolchains must be on `PATH`:

- Go, at the version `go.mod` requires;
- Bash for the shell gate tests (on Windows, the Bash shipped with Git for Windows);
- Node.js with npm, at the major version `.github/workflows/ci.yml` sets up;
- a JDK with Maven, at the Java release `java/pom.xml` sets;
- rustup and the host's C linker (on Windows, Visual Studio Build Tools with
  C++; on macOS, the Xcode command line tools). Run `rustup toolchain install`
  in the repository root to get the Rust version and targets that
  [rust-toolchain.toml](rust-toolchain.toml) pins, and again when that file
  changes;
- uv.

`dev.py check` installs dependencies and builds the analyzers. The first run
compiles Rust crates for every wheel target; later runs reuse `markdown/target`.
`dev.py` fetches the pinned opengrep from its upstream release into the tackbox
store on first use (see [docs/distribution.md](docs/distribution.md#the-store)),
verifies its sha256 and version, and puts it first on `PATH`, where the Go
wrapper tests find it; `tackbox lint` runs the same entry by its path. The
test suite shares the same store. `dev.py` ignores `TACKBOX_USE_INSTALLED`.

## Releases

Every green push to `main` is a release: CI tags the next patch version
(`vMAJOR.MINOR.PATCH`), publishes the wheels to PyPI after a protocol canary,
and then publishes the npm package of the same version. Batch related changes
before pushing. If a pending npm job is canceled, rerun `publish` from the
Actions UI; there is no standalone npm redispatch.

The release workflows are in [.github/workflows](.github/workflows). They
build the `tackbox` wheels with [scripts/build_wheels.py](scripts/build_wheels.py),
which builds any platform's wheel on any host (`--platform` takes several
keys), and check each installed wheel against the fixture of
[scripts/materialize_fixture.py](scripts/materialize_fixture.py) with
[scripts/verify_fixture.py](scripts/verify_fixture.py), as the Termux smoke
does. See [Bumping an engine](docs/distribution.md#bumping-an-engine) for
third-party pins. After changing `markdown/Cargo.lock` or `rust-toolchain.toml`,
run [scripts/rust_licenses.py](scripts/rust_licenses.py) to refresh the Rust
license inventory and crate notices.

The runtime helper libraries release on their own tags; see
[docs/publishing-helpers.md](docs/publishing-helpers.md).

## Oh My Pi against a working tree

For development against a working tree, name the command explicitly - a JSON array
of argv, never a shell string:

```bash
TACKBOX_OMP_COMMAND='["uv","run","--directory","/absolute/path/to/tackbox/py","python","-m","tackbox.cli"]'
```

The extension appends `hook-protocol` or `approval-request`. Without the
override it runs `uvx tackbox@<npm package version>`, never `@latest`.

## Rule changes

Read [rules/DECISIONS.md](rules/DECISIONS.md) before changing a rule: it
records every rule decision and its rationale.
