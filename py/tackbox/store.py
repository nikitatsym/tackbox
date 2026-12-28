"""The per-user store of the third-party engines tackbox runs, fetched upstream.

Each entry is keyed by name, version and recipe digest. A per-entry lock and
one rename keep concurrent first runs from fetching twice or seeing partial
installs. Reuse requires matching recipes and expected files; `tackbox doctor`
also compares the tree digest recorded at install.

Standard library only: dev.py runs this module on the plain system Python, and
the runtime and the wheel builder import it too.
"""

from __future__ import annotations

import ctypes
import hashlib
import http.client
import importlib
import json
import os
import platform
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import zipfile
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse
from urllib.request import urlopen

from . import proc
from .hashing import sha256_file

STORE_ENV = "TACKBOX_STORE"
RECORD = ".tackbox-entry.json"

_OFFLINE = "without network access, point TACKBOX_STORE at a copy of a store that holds it"
_OFFLINE_TOOL = f"{_OFFLINE}, or set TACKBOX_USE_INSTALLED=1 to run the tools on PATH"

# Runtime (system, machine) -> the platform key engines/manifest.json pins by.
_PLATFORM_KEYS = {
    ("linux", "x86_64"): "linux-x86_64",
    ("linux", "amd64"): "linux-x86_64",
    ("linux", "aarch64"): "linux-aarch64",
    ("linux", "arm64"): "linux-aarch64",
    ("darwin", "arm64"): "macos-aarch64",
    ("darwin", "aarch64"): "macos-aarch64",
    ("windows", "x86_64"): "windows-x86_64",
    ("windows", "amd64"): "windows-x86_64",
    ("android", "aarch64"): "android-aarch64",
    ("android", "arm64"): "android-aarch64",
}

_RECORD_STRINGS = ("name", "version", "tree_sha256")
_REINSTALL = "remove it to fetch it again, or copy it again from a complete store"
# npm settings that change what `npm ci` installs, held at their defaults over
# any npmrc or npm_config_* value. Network, proxy, registry and credential
# settings stay the user's.
_NPM_INSTALL_FLAGS = (
    "--ignore-scripts", "--omit=dev", "--dry-run=false", "--package-lock-only=false",
    "--package-lock=true", "--legacy-peer-deps=false", "--install-strategy=hoisted",
    "--global=false", "--workspaces=false",
)
# Lockfile package flags of entries `npm ci --omit=dev` may leave out.
_NPM_SKIPPABLE = ("dev", "optional", "devOptional")

_SOURCE_KEYS = ("version", "source_url", "archive_sha256")
_DOWNLOAD_KEYS = (*_SOURCE_KEYS, "bin_name")
_CARGO_KEYS = (*_DOWNLOAD_KEYS, "cargo_bin")
_NODE_KEYS = (*_DOWNLOAD_KEYS, "archive_root", "npm_cli")
_PACKAGE_KEYS = (*_SOURCE_KEYS, "python_package")

_LOCKFILE_FAIL_IMMEDIATELY = 0x1
_LOCKFILE_EXCLUSIVE_LOCK = 0x2
_ERROR_LOCK_VIOLATION = 33


class EnginesStoreError(RuntimeError):
    """An engine could not be resolved, fetched, verified or installed; the
    message names the artifact and the remedy."""


class _WindowsOverlapped(ctypes.Structure):
    """Minimal OVERLAPPED layout used by blocking Win32 file locks."""
    _fields_ = [
        ("internal", ctypes.c_size_t),
        ("internal_high", ctypes.c_size_t),
        ("offset", wintypes.DWORD),
        ("offset_high", wintypes.DWORD),
        ("event", wintypes.HANDLE),
    ]


def platform_key() -> str | None:
    system = sys.platform
    if system.startswith("linux"):
        system = "linux"
    elif system.startswith("win") or system == "cygwin":
        system = "windows"
    return _PLATFORM_KEYS.get((system, platform.machine().lower()))


def store_root() -> Path:
    """`$TACKBOX_STORE`, else `$XDG_DATA_HOME/tackbox/store` (default `~/.local/share/...`),
    absolute against the directory it is selected in, since engines run elsewhere."""
    override = os.environ.get(STORE_ENV)
    if override:
        return Path(override).absolute()
    xdg = os.environ.get("XDG_DATA_HOME")
    return ((Path(xdg) if xdg else Path.home() / ".local" / "share") / "tackbox" / "store").absolute()


def which(name: str, path: str | None = None) -> Path | None:
    """`shutil.which`, made absolute: a relative PATH entry names a directory
    relative to this process, not to a child that runs in another one."""
    found = shutil.which(name, path=path)
    return Path(found).absolute() if found else None


def entry_dir(name: str, version: str, recipe: dict) -> Path:
    digest = hashlib.sha256(json.dumps(recipe, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return store_root() / "-".join(part for part in (name, version, digest[:16]) if part)


def tree_sha256(root: Path) -> str:
    """Sorted relative paths and file contents, never modes, without the record."""
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel == RECORD or not path.is_file():
            continue
        h.update(rel.encode())
        h.update(b"\0")
        h.update(sha256_file(path).encode())
        h.update(b"\0")
    return h.hexdigest()


def ensure(name: str, version: str, recipe: dict, build: Callable[[Path, Path], None],
           artifacts: tuple[str, ...]) -> Path:
    """The entry for `recipe`, built by `build(tree, scratch)` when absent.

    `artifacts` are the entry-relative files the entry must hold. The lock makes
    the build exactly-once across processes; the kernel drops it when its holder
    dies, and the next holder removes that holder's leftovers.
    """
    final = entry_dir(name, version, recipe)
    root = final.parent
    what = f"{name} {version}".strip()
    try:
        if final.is_dir():
            _check_complete(final, name, version, recipe, artifacts)
            return final
        with _locked(root / ".locks" / f"{final.name}.lock", what):
            if final.is_dir():
                _check_complete(final, name, version, recipe, artifacts)
                return final
            scratch = root / ".tmp"
            scratch.mkdir(parents=True, exist_ok=True)
            for stale in scratch.glob(f"{final.name}.*"):
                shutil.rmtree(stale)
            work = Path(tempfile.mkdtemp(prefix=f"{final.name}.", dir=scratch))
            try:
                tree = work / "tree"
                tree.mkdir()
                build(tree, work)
                missing = [rel for rel in artifacts if not (tree / rel).is_file()]
                if missing:
                    raise EnginesStoreError(f"installing {what} produced no {_some(missing)}")
                record = {"name": name, "version": version, "recipe": recipe, "tree_sha256": tree_sha256(tree)}
                (tree / RECORD).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                os.rename(tree, final)
            finally:
                # A leftover is removed by the next install of this entry.
                shutil.rmtree(work, ignore_errors=True)
    except (OSError, tarfile.TarError, zipfile.BadZipFile) as error:
        raise EnginesStoreError(f"cannot install {what} as {final}: {error}") from error
    return final


def _check_complete(entry: Path, name: str, version: str, recipe: dict, artifacts: tuple[str, ...]) -> None:
    """Refuse an entry that is not a complete install of `recipe`: a copy cut
    short, or a directory put there by hand."""
    recorded = record(entry)
    if (recorded["name"], recorded["version"], recorded["recipe"]) != (name, version, recipe):
        raise EnginesStoreError(
            f"{entry} records {recorded['name']} {recorded['version']} with another recipe than "
            f"the pinned {name} {version}; {_REINSTALL}"
        )
    missing = [rel for rel in artifacts if not (entry / rel).is_file()]
    if missing:
        raise EnginesStoreError(f"{entry} is incomplete: it lacks {_some(missing)}; {_REINSTALL}")


def _some(items: list[str], shown: int = 3) -> str:
    more = len(items) - shown
    return ", ".join(items[:shown]) + (f" and {more} more" if more > 0 else "")


def record(entry: Path) -> dict:
    """The entry's install record: its name, version, recipe and tree digest."""
    path = entry / RECORD
    if not path.is_file():
        raise EnginesStoreError(f"{entry} is incomplete: it has no install record {RECORD}; {_REINSTALL}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise EnginesStoreError(f"cannot read {path}: {error}; {_REINSTALL}") from error
    if not (isinstance(data, dict) and all(isinstance(data.get(key), str) for key in _RECORD_STRINGS)
            and isinstance(data.get("recipe"), dict)):
        raise EnginesStoreError(
            f"{path} is not an install record: it needs the strings {', '.join(_RECORD_STRINGS)} "
            f"and the object recipe; {_REINSTALL}"
        )
    return data


def verify(entry: Path) -> str | None:
    """None when the entry holds the tree it was installed with, else what differs."""
    recorded = record(entry)["tree_sha256"]
    try:
        got = tree_sha256(entry)
    except OSError as error:
        raise EnginesStoreError(f"cannot read {entry}: {error}; {_REINSTALL}") from error
    if got == recorded:
        return None
    return f"{entry} changed after install (tree sha256 {got}, recorded {recorded}); {_REINSTALL}"


def platform_tools(key: str, platform: object) -> dict:
    """A manifest platform's engine pins by tool name, each complete for its kind."""
    if not isinstance(platform, dict):
        raise EnginesStoreError(f"the {key} platform is not an object: {platform!r}")
    tools = platform.get("tools")
    if not isinstance(tools, dict):
        raise EnginesStoreError(f"the {key} platform's tools are not an object: {tools!r}")
    for name, pin in tools.items():
        validate_pin(name, pin)
    return tools


def validate_pin(name: str, pin: dict) -> None:
    """Refuse a manifest pin that lacks what its kind needs to be fetched."""
    if not isinstance(pin, dict):
        raise EnginesStoreError(f"the {name} pin is not an object: {pin!r}")
    if "python_package" in pin:
        _require_keys(name, pin, (*_PACKAGE_KEYS, "runtime", "setuptools"))
        _require_keys(f"{name} runtime", pin["runtime"], _PACKAGE_KEYS)
        _require_keys(f"{name} setuptools", pin["setuptools"], _SOURCE_KEYS)
        return
    _require_keys(name, pin, _CARGO_KEYS if "cargo_bin" in pin else _NODE_KEYS if name == "node" else _DOWNLOAD_KEYS)


def _require_keys(name: str, pin: dict, keys: tuple[str, ...]) -> None:
    missing = [key for key in keys if not pin.get(key)]
    if missing:
        raise EnginesStoreError(f"the {name} pin lacks {', '.join(missing)}: {pin!r}")


def ensure_tool(name: str, pin: dict) -> Path:
    """Return the directory containing `bin_name`, or the import root for Python packages."""
    validate_pin(name, pin)
    what = f"{name} {pin['version']}"
    if "python_package" in pin:
        build = _python_build
        artifacts = tuple(f"{package['python_package']}/__init__.py" for package in (pin["runtime"], pin))
    else:
        build = _cargo_build if "cargo_bin" in pin else _download_build
        artifacts = (pin["bin_name"], *(Path(library).name for library in pin.get("archive_libraries", ())),
                     *((pin["npm_cli"],) if "npm_cli" in pin else ()))
    return ensure(name, pin["version"], _recipe(pin), lambda tree, work: build(what, pin, tree, work), artifacts)


def tool_entry(name: str, pin: dict) -> Path:
    """Where ensure_tool keeps the pin's entry, installed or not."""
    return entry_dir(name, pin["version"], _recipe(pin))


def _recipe(pin: dict) -> dict:
    # A compiled Python module loads only in the Python ABI it was built for.
    return {**pin, "python_abi": sysconfig.get_config_var("EXT_SUFFIX")} if "python_package" in pin else pin


def ensure_npm(lock_dir: Path, npm: Callable[[], tuple[list[str], dict[str, str]]]) -> Path:
    """The packages of the lockfile in `lock_dir`, installed by `npm ci --ignore-scripts`.

    `npm()` gives the npm argv prefix and environment that install them; it is
    called only when the entry has to be built. The entry is published only when
    every package the lockfile requires is installed at its locked version.
    """
    files = {name: sha256_file(lock_dir / name) for name in ("package.json", "package-lock.json")}
    packages = _npm_packages(lock_dir / "package-lock.json")

    def build(tree: Path, _work: Path) -> None:
        for name in files:
            shutil.copyfile(lock_dir / name, tree / name)
        argv, env = npm()
        print(f"tackbox: installing the pinned npm packages with {argv[-1]}", file=sys.stderr, flush=True)
        try:
            completed = proc.run(
                [*argv, "ci", *_NPM_INSTALL_FLAGS, "--no-audit", "--no-fund", "--no-update-notifier",
                 "--loglevel=error"],
                cwd=tree, env=env, capture_output=True,
            )
        except OSError as error:
            raise EnginesStoreError(f"cannot run {argv[-1]}: {error}") from error
        if completed.returncode != 0:
            raise EnginesStoreError(
                f"npm ci of tackbox's pinned packages failed (exit {completed.returncode}): "
                f"{_tail(completed.stderr or completed.stdout)}; check access to the npm registry, "
                f"or point TACKBOX_STORE at a copy of a store that holds them"
            )
        wrong = [f"{rel.removeprefix('node_modules/')}@{version}" for rel, version in packages.items()
                 if _installed_version(tree / rel / "package.json") != version]
        if wrong:
            raise EnginesStoreError(
                f"npm ci of tackbox's pinned packages exited 0 without installing {_some(wrong)}; "
                f"an npm setting tackbox does not hold may have changed the install (npm config ls -l)"
            )

    artifacts = tuple(f"{rel}/package.json" for rel in packages)
    return ensure("npm-packages", "", {"npm-ci": files}, build, artifacts)


def _npm_packages(lock: Path) -> dict[str, str]:
    """`node_modules/...` path -> locked version, for every package `npm ci --omit=dev` installs."""
    try:
        entries = json.loads(lock.read_text(encoding="utf-8"))["packages"]
        return {rel: entry["version"] for rel, entry in entries.items()
                if rel.startswith("node_modules/") and not any(entry.get(flag) for flag in _NPM_SKIPPABLE)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise EnginesStoreError(f"cannot read the npm lockfile {lock}: {error}; reinstall tackbox") from error


def _installed_version(manifest: Path) -> str | None:
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except ValueError as error:
        raise EnginesStoreError(f"npm ci wrote an unreadable {manifest}: {error}") from error
    return data.get("version") if isinstance(data, dict) else None


def download(url: str, sha256: str, dest: Path, what: str, offline: str = _OFFLINE_TOOL) -> None:
    """Fetch `url` into `dest`, refusing bytes that differ from the pinned sha256."""
    print(f"tackbox: fetching {what} from {url}", file=sys.stderr, flush=True)
    digest = hashlib.sha256()
    size = 0
    try:
        with urlopen(url, timeout=60) as response, dest.open("wb") as out:
            while chunk := response.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
                size += len(chunk)
    except (OSError, http.client.HTTPException) as error:
        raise EnginesStoreError(f"cannot fetch {what} from {url}: {error}; {offline}") from error
    if digest.hexdigest() != sha256:
        raise EnginesStoreError(
            f"{what} from {url} is not the pinned file: {size} bytes with sha256 "
            f"{digest.hexdigest()}, pinned {sha256}; rerun to fetch it again, and if it "
            f"persists the upstream file changed and its pin in engines/manifest.json needs review"
        )


def _download_build(what: str, pin: dict, tree: Path, work: Path) -> None:
    archive = work / Path(urlparse(pin["source_url"]).path).name
    download(pin["source_url"], pin["archive_sha256"], archive, what)
    exe = tree / pin["bin_name"]
    if "archive_root" in pin:
        _extract_tree(archive, pin["archive_root"], tree, what)
    elif "archive_member" in pin:
        _extract_member(archive, pin["archive_member"], exe, what)
        for library in pin.get("archive_libraries", ()):
            _extract_member(archive, library, tree / Path(library).name, what)
    else:
        os.replace(archive, exe)
    if not exe.is_file():
        raise EnginesStoreError(f"{what}: {pin['source_url']} holds no {pin['bin_name']}")
    exe.chmod(exe.stat().st_mode | 0o111)


def _cargo_build(what: str, pin: dict, tree: Path, work: Path) -> None:
    cargo = which("cargo")
    if cargo is None:
        raise EnginesStoreError(
            f"{what} has no upstream binary for this platform and builds from its crates.io "
            f"source with the system Rust toolchain, but cargo is not on PATH; install Rust "
            f"(Termux: pkg install rust), or set TACKBOX_USE_INSTALLED=1 to run an installed one"
        )
    crate = work / "source.crate"
    download(pin["source_url"], pin["archive_sha256"], crate, f"{what} source")
    source = _unpack_source(crate, work / "src", what, pin)
    print(f"tackbox: building {what} with {cargo}; this happens once", file=sys.stderr, flush=True)
    try:
        completed = proc.run(
            [cargo, "build", "--release", "--locked", "--bin", pin["cargo_bin"]],
            cwd=source, env={**os.environ, "CARGO_TARGET_DIR": str(work / "target")},
            stdout=subprocess.DEVNULL,
        )
    except OSError as error:
        raise EnginesStoreError(f"cannot run {cargo}: {error}") from error
    if completed.returncode != 0:
        raise EnginesStoreError(
            f"cargo build of {what} failed (exit {completed.returncode}); its output is above"
        )
    built = work / "target" / "release" / (pin["cargo_bin"] + (".exe" if os.name == "nt" else ""))
    exe = tree / pin["bin_name"]
    shutil.copyfile(built, exe)
    exe.chmod(exe.stat().st_mode | 0o111)


def _python_build(what: str, pin: dict, tree: Path, work: Path) -> None:
    # Use the pinned backend instead of letting an installer fetch setuptools.
    backend = work / "setuptools"
    wheel = work / "setuptools.whl"
    download(pin["setuptools"]["source_url"], pin["setuptools"]["archive_sha256"], wheel,
             f"setuptools {pin['setuptools']['version']} to build {what}", _OFFLINE)
    with zipfile.ZipFile(wheel) as zf:
        zf.extractall(backend)
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTHON")}
    env["PYTHONPATH"] = str(backend)
    for package in (pin["runtime"], pin):
        module = package["python_package"]
        label = f"{module} {package['version']}"
        archive = work / f"{module}.tar.gz"
        download(package["source_url"], package["archive_sha256"], archive, f"{label} source", _OFFLINE)
        source = _unpack_source(archive, work / module, label, package)
        print(f"tackbox: building {label} for {what}; this happens once per Python version",
              file=sys.stderr, flush=True)
        try:
            completed = proc.run(
                [sys.executable, "setup.py", "--no-user-cfg", "build", "--build-lib", str(tree),
                 "--build-temp", str(work / f"{module}-objects")],
                cwd=source, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
        except OSError as error:
            raise EnginesStoreError(f"cannot run {sys.executable}: {error}") from error
        if completed.returncode != 0:
            raise EnginesStoreError(
                f"building {label} for {what} failed (exit {completed.returncode}); it needs a C compiler "
                f"and the Python headers (Termux: pkg install clang python): {_tail(completed.stdout)}"
            )


def _unpack_source(archive: Path, dest: Path, what: str, pin: dict) -> Path:
    with tarfile.open(archive) as tf:
        tf.extractall(dest, filter="data")
    roots = list(dest.iterdir())
    if len(roots) != 1:
        raise EnginesStoreError(f"{what}: {pin['source_url']} unpacks to {len(roots)} top-level entries, not one")
    return roots[0]


def _extract_member(archive: Path, member: str, dest: Path, what: str) -> None:
    missing = EnginesStoreError(f"{what}: {archive.name} has no {member}")
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            if member not in zf.namelist():
                raise missing
            with zf.open(member) as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
        return
    with tarfile.open(archive) as tf:
        src = tf.extractfile(member) if member in tf.getnames() else None
        if src is None:
            raise missing
        with src, dest.open("wb") as out:
            shutil.copyfileobj(src, out)


def _extract_tree(archive: Path, root: str, dest: Path, what: str) -> None:
    """Everything under the archive's `root/` into dest, keeping modes and the
    in-tree symlinks (npm's bin links); a member escaping dest is refused."""
    prefix = root.rstrip("/") + "/"
    if archive.name.endswith(".zip"):
        resolved = dest.resolve()
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                rel = info.filename[len(prefix):] if info.filename.startswith(prefix) else ""
                if not rel or info.is_dir():
                    continue
                target = (resolved / rel).resolve()
                if os.path.isabs(rel) or not target.is_relative_to(resolved):
                    raise EnginesStoreError(f"{what}: {archive.name} member {info.filename!r} escapes its tree")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out)
                mode = (info.external_attr >> 16) & 0o777
                if mode:
                    target.chmod(mode)
        return
    with tarfile.open(archive) as tf:
        members = []
        for member in tf.getmembers():
            rel = member.name[len(prefix):] if member.name.startswith(prefix) else ""
            if not rel:
                continue
            linkname = member.linkname
            if member.islnk() and linkname.startswith(prefix):
                linkname = linkname[len(prefix):]
            if member.issym():
                # Windows resolves a relative symlink target only with its own separator.
                linkname = linkname.replace("/", os.sep)
            members.append(member.replace(name=rel, linkname=linkname, deep=False))
        tf.extractall(dest, members=members, filter="data")


def _tail(text: str, lines: int = 20) -> str:
    return "\n".join(text.strip().splitlines()[-lines:]) or "no output"


@contextmanager
def _locked(path: Path, what: str):
    """Hold the machine-wide lock of one entry. An OS lock dies with its holder,
    so a killed install never blocks later runs; the small file persists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        token = _lock_file(handle, what)
        try:
            yield
        finally:
            _unlock_file(handle, token)


def _windows_file_lock_api():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    lock = kernel32.LockFileEx
    lock.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_WindowsOverlapped),
    ]
    lock.restype = wintypes.BOOL
    unlock = kernel32.UnlockFileEx
    unlock.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_WindowsOverlapped),
    ]
    unlock.restype = wintypes.BOOL
    return lock, unlock


def _lock_file(handle, what: str) -> _WindowsOverlapped | None:
    if os.name == "nt":
        msvcrt = importlib.import_module("msvcrt")
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        raw_handle = msvcrt.get_osfhandle(handle.fileno())
        lock = _windows_file_lock_api()[0]
        token = _WindowsOverlapped()
        # The nonblocking probe makes a long cold-start wait diagnosable.
        if not lock(
            raw_handle,
            _LOCKFILE_EXCLUSIVE_LOCK | _LOCKFILE_FAIL_IMMEDIATELY,
            0,
            1,
            0,
            ctypes.byref(token),
        ):
            error = ctypes.get_last_error()
            if error != _ERROR_LOCK_VIOLATION:
                raise ctypes.WinError(error)
            sys.stderr.write(f"tackbox: waiting for another process to install {what}\n")
            token = _WindowsOverlapped()
            if not lock(
                raw_handle,
                _LOCKFILE_EXCLUSIVE_LOCK,
                0,
                1,
                0,
                ctypes.byref(token),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
        return token
    fcntl = importlib.import_module("fcntl")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return None


def _unlock_file(handle, token: _WindowsOverlapped | None) -> None:
    if os.name == "nt":
        if token is None:
            raise RuntimeError("Windows lock token missing")
        msvcrt = importlib.import_module("msvcrt")
        unlock = _windows_file_lock_api()[1]
        raw_handle = msvcrt.get_osfhandle(handle.fileno())
        if not unlock(raw_handle, 0, 1, 0, ctypes.byref(token)):
            raise ctypes.WinError(ctypes.get_last_error())
        return
    fcntl = importlib.import_module("fcntl")
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
