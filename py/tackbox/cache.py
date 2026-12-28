"""(unit, engine) cache: layout, digests, marker ops, GC.

Layout: `<TACKBOX_CACHE_HOME>/<CACHE_VERSION>/<engines-hash>/<unit-digest>.<engine-id>`.
`TACKBOX_CACHE_HOME` defaults to `~/.cache/tackbox`. Markdown caches document
facts separately in `<engines-hash>/tackbox-mdlint/` (D018).

Empty-file markers for clean units:
- Cache only clean results, never unchecked or unused suppressions (D028).
- Cache hit re-touches the marker: mtime is the LRU signal.
- Corrupt / unreadable marker -> treated as miss (rerun), never fatal.
- Cache failures warn once per process and do not stop lint.

Unit granularity:
- File digests include the repo-relative path, content and language-specific
  reporter policy. Test exemptions and the script language can depend on the path.
- erclint -> unit = Go package, including tests and transitive dependencies.
  The digest distinguishes active from ignored files, uses versions for pinned
  modules and content for local files, and includes go.mod, go.sum, reporter
  policy and the filenames eligible for marker checks.

engines-hash:
- Dev mode digests Go, Java, frontend, Markdown and Python rule sources plus their
  dependency manifests, so rule and dependency changes invalidate prior markers.
  Python engine result normalization is also payload; unrelated orchestration
  is not. Hermetic wheels include Python rule sources and analyzer pins in their digest.
- Unit digests also include the running Python implementation/version and
  installed flake8/pyflakes dependencies for pyrules, the system Java runtime
  version for javalint, and the PowerShell grammar version for pslint. In dev
  mode, Node and installed ESLint versions salt ESLint units. Pinned opengrep,
  Node.js and npm packages are covered by the
  engines-hash (the dev payload holds engines/manifest.json); a system Node.js
  salts hermetic ESLint units with its version, and under TACKBOX_USE_INSTALLED
  an installed opengrep or node salts its units the same way. A root
  .semgrepignore must invalidate hits so erclint-opengrep can reject it.
  Only dispatched cacheable engines resolve versions; unresolved versions fail
  the command rather than permitting a stale hit.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from . import proc, psgrammar
from .engines import (
    EnginesStoreError,
    erclint_base_import_path,
    is_hermetic,
    iter_json_objects,
    tool,
)
from .hashing import sha256_file
from .source_set import files_to_go_packages, group_go_packages_by_module, module_relative


CACHE_ROOT_ENV = "TACKBOX_CACHE_HOME"
# v2: the digest scheme changed (non-Go path+policy, Go test/cgo files + policy);
# the version namespace cleanly discards the stale v1 tree.
CACHE_VERSION = "v2"
SOFT_CAP = 20000


def default_cache_root() -> Path:
    """Root under which the `<CACHE_VERSION>/<engines-hash>/...` tree lives."""
    override = os.environ.get(CACHE_ROOT_ENV)
    if override:
        return Path(override) / CACHE_VERSION
    return Path.home() / ".cache" / "tackbox" / CACHE_VERSION


@dataclass(frozen=True)
class CacheKey:
    engines_hash: str
    unit_digest: str
    engine_id: str

    def marker(self, root: Path) -> Path:
        return root / self.engines_hash / f"{self.unit_digest}.{self.engine_id}"


# Engine payload in dev mode: everything that shapes findings, nothing else.
# java/src/main + java/pom.xml (not java/ whole - that would pull in the
# gitignored, per-build target/) so a javalint rule change invalidates markers;
# the built jar is a pure function of those.
_DEV_PAYLOAD = (
    "go",
    "go.mod",
    "go.sum",
    "py/tackbox/pyrules",
    "py/tackbox/filelint.py",
    "py/tackbox/psgrammar.py",
    "py/tackbox/pslint.py",
    "py/tackbox/psparse.py",
    "py/tackbox/rustlint.py",
    "py/tackbox/shelllint.py",
    "py/tackbox/sources.py",
    "py/tackbox/scopes.py",
    "py/tackbox/unused_markers.py",
    "py/tackbox/gitfiles.py",
    "py/tackbox/engines.py",
    "py/setup.py",
    "engines/manifest.json",
    "js",
    "bin",
    "eslint.config.preset.js",
    "package.json",
    "package-lock.json",
    "java/src/main",
    "java/pom.xml",
    "markdown/src",
    "markdown/Cargo.toml",
    "markdown/Cargo.lock",
    "rust-toolchain.toml",
)


def engines_hash_dev(tackbox_root: Path) -> str:
    h = hashlib.sha256()
    h.update(b"dev-payload-v1\n")
    for top in _DEV_PAYLOAD:
        p = tackbox_root / top
        if p.is_file():
            _hash_payload_file(h, top, p)
        elif p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and "__pycache__" not in f.parts:
                    _hash_payload_file(h, f.relative_to(tackbox_root).as_posix(), f)
    return h.hexdigest()


def _hash_payload_file(h, rel: str, path: Path) -> None:
    h.update(rel.encode())
    h.update(b"\t")
    h.update(sha256_file(path).encode())
    h.update(b"\n")


def policy_digest(repo_root: Path, reporter_pairs: tuple[tuple[str, str, str], ...]) -> str:
    """Hash declarations and sources, not reasons. A cache hit skips symbol checks."""
    h = hashlib.sha256()
    h.update(b"policy-v2\n")
    files = sorted({Path(file).as_posix() for file, _function, _kind in reporter_pairs})
    for file in files:
        _hash_payload_file(h, file, repo_root / file)
    # erclint finds the function in any active file of the declared file's package.
    groups, _orphans = group_go_packages_by_module(
        files_to_go_packages(files), lambda d: (repo_root / d / "go.mod").is_file()
    )
    for module in sorted(groups):
        for import_path, package in _go_list(repo_root, module, groups[module], "-find").items():
            h.update(f"{import_path}\t{_listed_digest(package, _optional_file_digest)}\n".encode())
    for file, function, kind in sorted(reporter_pairs):
        h.update(file.encode())
        h.update(b"\t")
        h.update(function.encode())
        h.update(b"\t")
        h.update(kind.encode())
        h.update(b"\n")
    return h.hexdigest()


def non_go_unit_digest(rel_path: str, content_sha: str, policy: str) -> str:
    """Unit digest for a non-Go file: repo-relative path + content sha + policy,
    joined with a separator. Path and policy fold in so identical content at two
    paths, or under a changed `.tackbox/reporters`, never share a marker."""
    h = hashlib.sha256()
    h.update(rel_path.encode())
    h.update(b"\0")
    h.update(content_sha.encode())
    h.update(b"\0")
    h.update(policy.encode())
    return h.hexdigest()


def with_runtime_digest(digest: str, runtime: str) -> str:
    return hashlib.sha256(f"runtime-v1\0{digest}\0{runtime}".encode()).hexdigest()


def required_tool_version(argv: list[str], cwd: Path, *, stderr: bool = False) -> str:
    """Probe the executable/environment used by the analyzer, never a banner fallback."""
    try:
        completed = proc.run(argv, cwd=cwd, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        raise EnginesStoreError(f"cannot determine toolchain version ({' '.join(argv)}): {error}") from error
    output = (completed.stderr if stderr else completed.stdout).strip()
    if completed.returncode != 0 or not output or output == "?":
        raise EnginesStoreError(
            f"cannot determine toolchain version ({' '.join(argv)}) in {cwd}: "
            f"exit {completed.returncode}; {completed.stderr.strip() or 'empty version output'}"
        )
    return output


def engine_runtime_version(engine_id: str, repo_root: Path, tackbox_root: Path) -> str:
    if engine_id == "pyrules":
        try:
            dependencies = [(name, metadata.version(name))
                            for name in ("flake8", "pyflakes", "pycodestyle", "mccabe")]
        except metadata.PackageNotFoundError as error:
            raise EnginesStoreError(f"cannot determine Python analyzer version: {error}") from error
        return json.dumps([sys.implementation.name, sys.version, dependencies])
    if engine_id == "javalint":
        return required_tool_version(["java", "-version"], repo_root, stderr=True)
    if engine_id == "rustlint":
        return tool("ast-grep").version
    if engine_id == "pslint":
        return tool(psgrammar.NAME).version
    if engine_id == "erclint-opengrep":
        opengrep = tool("opengrep")
        version = opengrep.version if opengrep.origin == "installed" else ""
        return version + (" .semgrepignore" if os.path.lexists(repo_root / ".semgrepignore") else "")
    if not is_hermetic():
        if engine_id == "tackbox-eslint":
            node = required_tool_version(["node", "--version"], repo_root)
            manifest = tackbox_root / "node_modules" / "eslint" / "package.json"
            try:
                version = json.loads(manifest.read_text(encoding="utf-8"))["version"]
            except (OSError, ValueError, KeyError) as error:
                raise EnginesStoreError(f"cannot determine ESLint version ({manifest}): {error}") from error
            if not isinstance(version, str) or not version.strip() or version == "?":
                raise EnginesStoreError(f"cannot determine ESLint version ({manifest}): invalid version")
            return json.dumps([node, version])
    elif engine_id == "tackbox-eslint":
        node = tool("node")
        return node.version if node.origin != "store" else ""
    return ""


_warned = False


@contextmanager
def _optional():
    global _warned
    try:
        yield
    except OSError as error:
        # no-report: the run goes on without the cache; an entry that a concurrent run removed is no failure
        if not _warned and not isinstance(error, FileNotFoundError):
            _warned = True
            print(f"tackbox: warning: cache unavailable: {error}", file=sys.stderr)


def is_cached(key: CacheKey, root: Path) -> bool:
    """Return True iff a valid marker file exists; re-touch for LRU on hit."""
    p = key.marker(root)
    with _optional():
        if p.is_file():
            p.touch()
            return True
    return False


def mark_clean(key: CacheKey, root: Path) -> None:
    p = key.marker(root)
    with _optional():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()


def gc_stale_engines(current: str, root: Path) -> None:
    """Drop every `<engines-hash>/` sibling other than `current`."""
    with _optional():
        for entry in root.iterdir():
            if entry.is_dir() and entry.name != current:
                with _optional():
                    shutil.rmtree(entry)


def gc_soft_cap(engines_hash: str, cap: int, root: Path) -> None:
    """Trim markers in the current dir when the count exceeds `cap`, oldest first.

    Files that vanish under us (concurrent run) are ignored - GC never blocks.
    """
    markers: list[Path] = []
    with _optional():
        markers = [p for p in (root / engines_hash).iterdir() if p.is_file()]
    if len(markers) <= cap:
        return

    def _mtime(p: Path) -> float:
        # A marker can vanish between iterdir and stat (concurrent run);
        # treat it as oldest so unlink handles it, never raise.
        try:
            return p.stat().st_mtime
        except OSError:
            # no-report: missing marker sorts as oldest for GC, never fails the run
            return 0.0

    markers.sort(key=_mtime)
    for m in markers[: len(markers) - cap]:
        with _optional():
            m.unlink()


# -- erclint package digest -----------------------------------------------


_GO_FILE_KINDS = ("GoFiles", "CgoFiles", "TestGoFiles", "XTestGoFiles", "IgnoredGoFiles")
_GO_LIST_FIELDS = ",".join(("ImportPath", "Dir", "Standard", "Module", "Deps", "Error", "DepsErrors", *_GO_FILE_KINDS))


class GoListError(EnginesStoreError):
    """`go list` failed; message carries the module dir and go's stderr."""


def erclint_package_digests(
    repo_root: Path, package_dirs: list[str], policy: str, included: Iterable[str] = ()
) -> dict[str, str]:
    """Compute {package_dir: unit_digest} for erclint units.

    `included` is the sorted source set for the whole tree, not the lint scope.

    Missing / not-a-package / no-enclosing-module entries are dropped from
    the returned map; the caller decides what to do (usually: skip caching
    for that entry).
    """
    if not package_dirs:
        return {}
    groups, _orphans = group_go_packages_by_module(
        package_dirs, lambda d: (repo_root / d / "go.mod").is_file()
    )
    included_in: dict[str, list[str]] = {}
    for file in included:
        for package in files_to_go_packages([file]):
            included_in.setdefault(package, []).append(file)
    result: dict[str, str] = {}
    for module in sorted(groups):
        result.update(_module_digests(repo_root, module, groups[module], policy, included_in))
    return result


def _go_list(repo_root: Path, module: str, package_dirs: list[str], *flags: str) -> dict[str, dict]:
    # Without -e, a broken test import prevents caching the entire module.
    completed = proc.run(
        ["go", "list", "-e", *flags, f"-json={_GO_LIST_FIELDS}",
         *(f"./{module_relative(module, p)}" for p in package_dirs)],
        cwd=repo_root / module,
        capture_output=True,
    )
    if completed.returncode != 0:
        raise GoListError(
            f"go list failed in {module}: {completed.stderr.strip()}"
        )
    return {p["ImportPath"]: p for p in iter_json_objects(completed.stdout)}


def _module_digests(
    repo_root: Path, module: str, package_dirs: list[str], policy: str, included_in: dict[str, list[str]]
) -> dict[str, str]:
    module_dir = repo_root / module
    pkgs = _go_list(repo_root, module, package_dirs, "-test", "-deps")
    build = required_tool_version(
        ["go", "env", "GOVERSION", "GOOS", "GOARCH", "CGO_ENABLED", "GOEXPERIMENT", "GOFLAGS"], module_dir)
    source_digest = functools.cache(_optional_file_digest)
    listed_digest = functools.cache(lambda import_path: _listed_digest(pkgs.get(import_path, {}), source_digest))

    go_mod_digest = _optional_file_digest(module_dir / "go.mod")
    go_sum_digest = _optional_file_digest(module_dir / "go.sum")

    dir_to_import: dict[str, str] = {}
    repo_resolved = repo_root.resolve()
    for import_path, package in pkgs.items():
        if "Dir" not in package or _pinned_version(package) or erclint_base_import_path(import_path) != import_path:
            continue
        try:
            rel = Path(package["Dir"]).resolve().relative_to(repo_resolved)
        except ValueError:
            # no-report: dir outside repo boundary - not ours to digest, skip
            continue
        key = rel.as_posix() if str(rel) != "." else "."
        dir_to_import[key] = import_path

    result: dict[str, str] = {}
    for pkg_dir in package_dirs:
        import_path = dir_to_import.get(pkg_dir)
        if import_path is None:
            continue
        package = pkgs[import_path]
        errors = [error for error in (package.get("Error"), *(package.get("DepsErrors") or [])) if error]
        if errors:
            reasons = dict.fromkeys(f"{error['Pos']}: {error['Err']}".removeprefix(": ") for error in errors)
            raise GoListError(f"go list failed in {module}: {'; '.join(reasons)}")
        test_main = pkgs.get(f"{import_path}.test", {})
        closure = {import_path, *(package.get("Deps") or []), *(test_main.get("Deps") or [])}
        result[pkg_dir] = with_runtime_digest(_package_digest(
            {path: listed_digest(path) for path in sorted(closure)},
            go_mod_digest, go_sum_digest, policy, included_in.get(pkg_dir, [])
        ), build)
    return result


def erclint_import_paths(
    repo_root: Path, package_dirs: list[str]
) -> dict[str, str]:
    """Return {package_dir: import_path}. Used to interpret erclint findings."""
    if not package_dirs:
        return {}
    groups, _orphans = group_go_packages_by_module(
        package_dirs, lambda d: (repo_root / d / "go.mod").is_file()
    )
    repo_resolved = repo_root.resolve()
    result: dict[str, str] = {}
    for module in sorted(groups):
        module_pkgs = groups[module]
        args = [f"./{module_relative(module, p)}" for p in module_pkgs]
        completed = proc.run(
            ["go", "list", "-json", *args],
            cwd=repo_root / module,
            capture_output=True,
        )
        if completed.returncode != 0:
            raise GoListError(
                f"go list failed in {module}: {completed.stderr.strip()}"
            )
        for p in iter_json_objects(completed.stdout):
            try:
                rel = Path(p["Dir"]).resolve().relative_to(repo_resolved)
            except ValueError:
                # no-report: dir outside repo boundary - not ours to digest, skip
                continue
            key = rel.as_posix() if str(rel) != "." else "."
            if key in module_pkgs:
                result[key] = p["ImportPath"]
    return result


def _pinned_version(package: dict) -> str:
    """Local modules can change in place, so they have no pinned version."""
    if package.get("Standard"):
        return "std"
    module = package.get("Module") or {}
    return (module.get("Replace") or module).get("Version", "")


def _listed_digest(package: dict, source_digest: Callable[[Path], str]) -> str:
    """Build settings can change file selection without changing file contents."""
    version = _pinned_version(package)
    h = hashlib.sha256()
    for kind in _GO_FILE_KINDS:
        h.update(f"---{kind}---\n".encode())
        for name in package.get(kind) or []:
            h.update(f"{name}\t{version or source_digest(Path(package['Dir'], name))}\n".encode())
    return h.hexdigest()


def _package_digest(
    listed: dict[str, str],
    go_mod_digest: str,
    go_sum_digest: str,
    policy: str,
    included: list[str],
) -> str:
    h = hashlib.sha256()
    for import_path, digest in listed.items():
        h.update(f"{import_path}\t{digest}\n".encode())
    h.update(b"---go.mod---\n")
    h.update(go_mod_digest.encode())
    h.update(b"\n---go.sum---\n")
    h.update(go_sum_digest.encode())
    h.update(b"\n---policy---\n")
    h.update(policy.encode())
    h.update(b"\n---included---\n")
    h.update("\0".join(included).encode())
    return h.hexdigest()


def _optional_file_digest(path: Path) -> str:
    if not path.is_file():
        return ""
    return sha256_file(path)
