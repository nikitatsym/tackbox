"""The engine store: fetch-and-verify by pinned sha256, digest-keyed entries
published by one rename, exactly-once under concurrent first runs."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
from _upstream import serve, sha256

from tackbox import store

PY_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture
def store_root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "store"
    monkeypatch.setenv(store.STORE_ENV, str(root))
    return root


def _pin(url: str, data: bytes, **extra) -> dict:
    return {"version": "1.2.3", "source_url": url, "archive_sha256": sha256(data), "bin_name": "tool", **extra}


def _entries(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir() if not p.name.startswith(".")) if root.is_dir() else []


def _leftovers(root: Path) -> list[str]:
    scratch = root / ".tmp"
    return sorted(p.name for p in scratch.iterdir()) if scratch.is_dir() else []


def _tar(members: dict[str, bytes | str], mode: str = "w:gz") -> bytes:
    """Regular files from bytes, symlinks from str targets."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as tf:
        for name, value in members.items():
            info = tarfile.TarInfo(name)
            if isinstance(value, str):
                info.type = tarfile.SYMTYPE
                info.linkname = value
                tf.addfile(info)
            else:
                info.size = len(value)
                info.mode = 0o755
                tf.addfile(info, io.BytesIO(value))
    return buf.getvalue()


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_a_download_becomes_a_verified_executable_entry(store_root):
    data = b"#!/bin/sh\necho 1.2.3\n"
    with serve({"tool": data}) as upstream:
        entry = store.ensure_tool("tool", _pin(upstream.url("tool"), data))
    assert entry.parent == store_root
    assert (entry / "tool").read_bytes() == data
    if os.name != "nt":
        assert os.access(entry / "tool", os.X_OK)
    assert store.verify(entry) is None
    assert store.record(entry)["recipe"]["source_url"] == upstream.url("tool")
    assert _leftovers(store_root) == []


def test_a_present_entry_is_reused_without_a_request(store_root):
    data = b"tool\n"
    with serve({"tool": data}) as upstream:
        first = store.ensure_tool("tool", _pin(upstream.url("tool"), data))
        second = store.ensure_tool("tool", _pin(upstream.url("tool"), data))
    assert first == second
    assert upstream.hits == {"tool": 1}


def test_a_different_pin_gets_its_own_entry(store_root):
    old, new = b"old\n", b"new\n"
    with serve({"old": old, "new": new}) as upstream:
        a = store.ensure_tool("tool", _pin(upstream.url("old"), old))
        b = store.ensure_tool("tool", _pin(upstream.url("new"), new))
    assert a != b and (a / "tool").read_bytes() == old and (b / "tool").read_bytes() == new


def test_bytes_that_miss_the_pin_leave_nothing_and_name_artifact_and_remedy(store_root):
    with serve({"tool": b"substituted\n"}) as upstream:
        pin = _pin(upstream.url("tool"), b"pinned\n")
        with pytest.raises(store.EnginesStoreError) as error:
            store.ensure_tool("tool", pin)
    message = str(error.value)
    assert "tool 1.2.3" in message and upstream.url("tool") in message
    assert pin["archive_sha256"] in message and sha256(b"substituted\n") in message
    assert "rerun" in message
    assert _entries(store_root) == [] and _leftovers(store_root) == []


def test_an_unreachable_source_names_the_offline_remedies(store_root):
    with serve({}) as upstream:
        url = upstream.url("missing")
        with pytest.raises(store.EnginesStoreError) as error:
            store.ensure_tool("tool", _pin(url, b"x"))
    message = str(error.value)
    assert url in message and "TACKBOX_STORE" in message and "TACKBOX_USE_INSTALLED=1" in message
    assert _entries(store_root) == []


def test_a_member_and_its_libraries_come_out_of_a_zip(store_root):
    data = _zip({"opengrep.exe": b"exe", "libgmp-10.dll": b"gmp", "libzstd-1.dll": b"zstd", "README": b"no"})
    pin = _pin("", data, bin_name="opengrep.exe", archive_member="opengrep.exe",
               archive_libraries=["libgmp-10.dll", "libzstd-1.dll"])
    with serve({"opengrep.zip": data}) as upstream:
        entry = store.ensure_tool("opengrep", {**pin, "source_url": upstream.url("opengrep.zip")})
    assert {p.name: p.read_bytes() for p in entry.iterdir() if p.name != store.RECORD} == {
        "opengrep.exe": b"exe", "libgmp-10.dll": b"gmp", "libzstd-1.dll": b"zstd",
    }


def test_a_member_the_archive_lacks_is_named(store_root):
    data = _tar({"package/README": b"x"})
    with serve({"jscpd.tgz": data}) as upstream:
        pin = _pin(upstream.url("jscpd.tgz"), data, archive_member="package/bin/jscpd")
        with pytest.raises(store.EnginesStoreError, match="has no package/bin/jscpd"):
            store.ensure_tool("jscpd", pin)
    assert _entries(store_root) == []


def test_an_archive_tree_keeps_its_links_and_executables(store_root):
    data = _tar({
        "node-v1/bin/node": b"node",
        "node-v1/lib/node_modules/npm/bin/npm-cli.js": b"npm",
        "node-v1/bin/npm": "../lib/node_modules/npm/bin/npm-cli.js",
    }, mode="w:xz")
    with serve({"node.tar.xz": data}) as upstream:
        pin = _pin(upstream.url("node.tar.xz"), data, archive_root="node-v1", bin_name="bin/node",
                   npm_cli="lib/node_modules/npm/bin/npm-cli.js")
        entry = store.ensure_tool("node", pin)
    assert (entry / "bin" / "node").read_bytes() == b"node"
    assert (entry / "bin" / "npm").read_bytes() == b"npm"
    if os.name != "nt":
        assert os.access(entry / "bin" / "node", os.X_OK)
    assert store.verify(entry) is None


def test_a_zip_member_escaping_its_tree_is_refused_before_any_write(store_root, tmp_path):
    data = _zip({"node-v1/node.exe": b"node", "node-v1/../../escaped.txt": b"x"})
    with serve({"node.zip": data}) as upstream:
        pin = _pin(upstream.url("node.zip"), data, archive_root="node-v1", bin_name="node.exe",
                   npm_cli="node_modules/npm/bin/npm-cli.js")
        with pytest.raises(store.EnginesStoreError, match="escapes its tree"):
            store.ensure_tool("node", pin)
    assert not list(tmp_path.rglob("escaped.txt"))
    assert _entries(store_root) == []


def _published(data: bytes = b"tool\n") -> tuple[Path, dict]:
    with serve({"tool": data}) as upstream:
        pin = _pin(upstream.url("tool"), data)
        return store.ensure_tool("tool", pin), pin


def test_a_directory_without_an_install_record_is_refused_not_used(store_root):
    data = b"tool\n"
    with serve({"tool": data}) as upstream:
        pin = _pin(upstream.url("tool"), data)
        entry = store.entry_dir("tool", "1.2.3", pin)
        entry.mkdir(parents=True)
        with pytest.raises(store.EnginesStoreError, match="is incomplete: it has no install record") as error:
            store.ensure_tool("tool", pin)
    assert str(entry) in str(error.value) and "remove it" in str(error.value)
    assert upstream.hits == {}


def test_an_entry_that_lost_its_executable_is_refused(store_root):
    entry, pin = _published()
    (entry / "tool").unlink()
    with pytest.raises(store.EnginesStoreError, match=r"is incomplete: it lacks tool;"):
        store.ensure_tool("tool", pin)


@pytest.mark.parametrize("text", [
    "{}", "null", "[]", '{"name": "tool", "version": "1.2.3", "recipe": [], "tree_sha256": "0"}',
])
def test_a_record_of_the_wrong_shape_is_a_store_error(store_root, text):
    entry, pin = _published()
    (entry / store.RECORD).write_text(text)
    for check in (lambda: store.ensure_tool("tool", pin), lambda: store.verify(entry)):
        with pytest.raises(store.EnginesStoreError, match="is not an install record"):
            check()


def test_a_record_of_another_recipe_is_refused(store_root):
    entry, pin = _published()
    record = json.loads((entry / store.RECORD).read_text())
    record["recipe"]["source_url"] = "http://127.0.0.1:9/elsewhere"
    (entry / store.RECORD).write_text(json.dumps(record))
    with pytest.raises(store.EnginesStoreError, match="with another recipe than the pinned tool 1.2.3"):
        store.ensure_tool("tool", pin)


def test_a_store_that_is_a_file_is_a_store_error_keeping_its_cause(tmp_path, monkeypatch):
    not_a_dir = tmp_path / "README.md"
    not_a_dir.write_text("x\n")
    monkeypatch.setenv(store.STORE_ENV, str(not_a_dir))
    with pytest.raises(store.EnginesStoreError) as error:
        store.ensure_tool("tool", _pin("http://127.0.0.1:9/tool", b"x"))
    assert str(not_a_dir) in str(error.value)
    assert isinstance(error.value.__cause__, OSError)


def test_an_archive_that_does_not_unpack_is_a_store_error_keeping_its_cause(store_root):
    data = b"not an archive"
    with serve({"node.tar.xz": data}) as upstream:
        pin = _pin(upstream.url("node.tar.xz"), data, archive_root="node-v1", bin_name="bin/node",
                   npm_cli="lib/npm-cli.js")
        with pytest.raises(store.EnginesStoreError, match="cannot install node 1.2.3") as error:
            store.ensure_tool("node", pin)
    assert isinstance(error.value.__cause__, tarfile.TarError)
    assert _entries(store_root) == [] and _leftovers(store_root) == []


def test_a_relative_store_is_anchored_where_it_is_selected(tmp_path, monkeypatch):
    (tmp_path / "repo" / "sub").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "repo" / "sub")
    monkeypatch.setenv(store.STORE_ENV, os.path.join("..", "..", "store"))
    entry = store.entry_dir("tool", "1.2.3", {})
    monkeypatch.chdir(tmp_path)
    assert entry.is_absolute()
    assert entry.parent.resolve() == (tmp_path / "store").resolve()


def test_verify_names_an_entry_changed_after_install(store_root):
    data = b"tool\n"
    with serve({"tool": data}) as upstream:
        entry = store.ensure_tool("tool", _pin(upstream.url("tool"), data))
    (entry / "tool").write_bytes(b"patched\n")
    problem = store.verify(entry)
    assert problem is not None and str(entry) in problem and "remove it" in problem


def test_an_incomplete_pin_is_refused(store_root):
    with pytest.raises(store.EnginesStoreError, match="lacks npm_cli"):
        store.validate_pin("node", {"version": "1", "source_url": "u", "archive_sha256": "s",
                                    "bin_name": "bin/node", "archive_root": "node-v1"})


def test_a_crate_pin_without_cargo_names_the_toolchain_to_install(store_root, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    pin = {"version": "5.0.12", "source_url": "http://127.0.0.1:9/jscpd.crate", "archive_sha256": "0" * 64,
           "cargo_bin": "jscpd", "bin_name": "jscpd"}
    with pytest.raises(store.EnginesStoreError, match=r"cargo is not on PATH.*pkg install rust"):
        store.ensure_tool("jscpd", pin)
    assert _entries(store_root) == []


_ENSURE = (
    "import json, sys\n"
    "from tackbox import store\n"
    "print(store.ensure_tool('tool', json.loads(sys.argv[1])))\n"
)


def _ensure_process(pin: dict, root: Path) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(PY_DIR), store.STORE_ENV: str(root)}
    return subprocess.Popen([sys.executable, "-c", _ENSURE, json.dumps(pin)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_concurrent_first_runs_fetch_once_and_share_one_entry(store_root):
    data = os.urandom(1 << 20)
    with serve({"tool": data}, chunk_delay=0.002) as upstream:
        pin = _pin(upstream.url("tool"), data)
        runs = [_ensure_process(pin, store_root) for _ in range(8)]
        results = [run.communicate(timeout=120) for run in runs]
    assert [run.returncode for run in runs] == [0] * 8, results
    paths = {Path(out.strip()) for out, _err in results}
    assert len(paths) == 1
    (entry,) = paths
    assert upstream.hits == {"tool": 1}
    assert (entry / "tool").read_bytes() == data
    assert store.verify(entry) is None
    assert _entries(store_root) == [entry.name] and _leftovers(store_root) == []


def test_a_killed_first_run_exposes_no_entry_and_the_next_run_completes(store_root):
    data = os.urandom(1 << 18)
    with serve({"tool": data}) as upstream:
        upstream.hold.add("tool")
        pin = _pin(upstream.url("tool"), data)
        first = _ensure_process(pin, store_root)
        assert upstream.started.wait(60), "the first run never reached the download"
        assert _entries(store_root) == []
        assert len(_leftovers(store_root)) == 1
        first.kill()
        first.communicate(timeout=60)
        upstream.hold.clear()
        upstream.release.set()
        second = _ensure_process(pin, store_root)
        out, err = second.communicate(timeout=60)
    assert second.returncode == 0, err
    entry = Path(out.strip())
    assert (entry / "tool").read_bytes() == data
    assert _leftovers(store_root) == []


def _npm_or_fail() -> str:
    npm = shutil.which("npm")
    if npm is None:
        pytest.fail("`npm` toolchain not found on PATH; install it, do not skip")
    return npm


@pytest.fixture
def scripted_lock(tmp_path, monkeypatch):
    """A lockfile of one package with an install script, served by a local
    registry for the test's duration: (lock dir, npm, install-script marker)."""
    npm = _npm_or_fail()
    package = tmp_path / "scripted"
    package.mkdir()
    marker = tmp_path / "install-script-ran"
    (package / "package.json").write_text(json.dumps({
        "name": "scripted", "version": "1.0.0",
        "scripts": {"install": f"node -e \"require('fs').writeFileSync({json.dumps(str(marker))}, '')\""},
    }))
    (package / "index.js").write_text("module.exports = 42;\n")
    packed = subprocess.run([npm, "pack", "--silent", "--pack-destination", str(tmp_path)], cwd=package,
                            capture_output=True, text=True, check=True).stdout.strip().splitlines()[-1]
    lock_dir = tmp_path / "vendor"
    lock_dir.mkdir()
    with serve({packed: (tmp_path / packed).read_bytes()}) as upstream:
        # npm 12 blocks direct tarball URLs, including this localhost fixture.
        monkeypatch.setenv("npm_config_allow_remote", "all")
        (lock_dir / "package.json").write_text(json.dumps({
            "name": "vendor", "version": "0.0.0", "private": True,
            "dependencies": {"scripted": upstream.url(packed)},
        }))
        subprocess.run([npm, "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund",
                        "--cache", str(tmp_path / "lock-cache")],
                       cwd=lock_dir, capture_output=True, text=True, check=True)
        yield lock_dir, npm, marker


def test_npm_packages_install_from_the_lockfile_without_running_scripts(store_root, tmp_path, scripted_lock):
    lock_dir, npm, marker = scripted_lock
    calls = []

    def npm_command():
        calls.append(1)
        return [npm], {**os.environ, "npm_config_cache": str(tmp_path / "npm-cache")}

    entry = store.ensure_npm(lock_dir, npm_command)
    assert store.ensure_npm(lock_dir, npm_command) == entry
    assert (entry / "node_modules" / "scripted" / "index.js").read_text() == "module.exports = 42;\n"
    assert not marker.exists()
    assert calls == [1]
    assert store.verify(entry) is None


@pytest.mark.parametrize("setting", ["npm_config_dry_run", "npm_config_package_lock_only"])
def test_npm_settings_that_skip_the_install_are_held_off(store_root, tmp_path, scripted_lock, setting):
    lock_dir, npm, _marker = scripted_lock
    entry = store.ensure_npm(lock_dir, lambda: (
        [npm], {**os.environ, "npm_config_cache": str(tmp_path / "npm-cache"), setting: "true"}))
    assert (entry / "node_modules" / "scripted" / "index.js").read_text() == "module.exports = 42;\n"


def test_an_npm_that_installs_nothing_publishes_no_entry(store_root, scripted_lock):
    lock_dir, _npm, _marker = scripted_lock
    with pytest.raises(store.EnginesStoreError, match=r"exited 0 without installing scripted@1\.0\.0"):
        store.ensure_npm(lock_dir, lambda: ([sys.executable, "-c", "pass"], dict(os.environ)))
    assert _entries(store_root) == []
