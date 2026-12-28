from __future__ import annotations

import io
import json
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from conftest import count_calls

from tackbox import cli, doctor
from tackbox import engines as engines_mod
from tackbox import gitfiles, store

REPO = Path(__file__).resolve().parents[2]


def _needs_git():
    if not shutil.which("git"):
        pytest.fail("`git` toolchain not found on PATH; install it, do not skip")


def test_dev_mode_summary_and_exit_zero():
    _needs_git()
    with mock.patch.object(engines_mod, "is_hermetic", return_value=False):
        out = io.StringIO()
        rc = doctor.run(out)
    text = out.getvalue()
    assert rc == 0
    lines = text.strip().splitlines()
    assert lines[-1].startswith("doctor: 11 checks, 0 failed")
    ids = {ln.split(" ", 2)[1].rstrip(":") for ln in lines[:-1]}
    assert ids == {
        "platform",
        "opengrep",
        "jscpd",
        "node",
        "npm-packages",
        "payload-checksums",
        "binaries-start",
        "git-in-path",
        "go-toolchain",
        "java-toolchain",
        "ast-grep",
    }
    assert all(ln.startswith("ok ") for ln in lines[:-1])


def test_dev_mode_skips_payload_and_binaries():
    _needs_git()
    with mock.patch.object(engines_mod, "is_hermetic", return_value=False):
        out = io.StringIO()
        doctor.run(out)
    text = out.getvalue()
    for name in ("opengrep", "jscpd", "node", "npm-packages", "payload-checksums"):
        assert f"ok {name}: skipped (dev mode)" in text
    assert "ok binaries-start: skipped (dev mode)" in text


def _foreign_platform_key() -> str:
    """Any supported key guaranteed to differ from the host."""
    host = store.platform_key()
    return "linux-x86_64" if host != "linux-x86_64" else "macos-aarch64"


def _store_entry(name: str, recipe: dict) -> Path:
    """A real store entry for `name` holding one executable-named file."""
    def build(tree, _work):
        (tree / engines_mod.exe_name(name)).write_bytes(f"{name}\n".encode())
        (tree / "node_modules").mkdir()
    return store.ensure(name, "1.0.0", recipe, build, (engines_mod.exe_name(name),))


def _setup_hermetic(tmp_path, monkeypatch, pkg, engines_json) -> dict[str, engines_mod.Tool]:
    """A hermetic package at a tmp pkg whose tools resolve to real entries of a
    tmp store, so doctor runs offline against the supplied engines.json."""
    monkeypatch.setenv(store.STORE_ENV, str(tmp_path / "store"))
    tools = {}
    for name in ("opengrep", "jscpd", "node", "npm-packages"):
        entry = _store_entry(name, {"source_url": f"https://example.invalid/{name}"})
        path = entry / "node_modules" if name == "npm-packages" else entry / engines_mod.exe_name(name)
        tools[name] = engines_mod.Tool(name, path, "1.0.0", "store", entry)
    (pkg / "engines.json").write_text(json.dumps({"tools": {}, "engines": [], **engines_json}))
    real = engines_mod.tool
    monkeypatch.setattr(engines_mod, "_TACKBOX_PKG_ROOT", pkg)
    monkeypatch.setattr(engines_mod, "is_hermetic", lambda: True)
    monkeypatch.setattr(engines_mod, "tool", lambda name: tools[name] if name in tools else real(name))
    return tools


def test_hermetic_platform_mismatch_flags_check(tmp_path, monkeypatch):
    engines_json = {
        "payload_sha256": "deadbeef",
        "platform": _foreign_platform_key(),
        "wheel_plat": "manylinux_2_28_x86_64",
        "engines": [],
    }
    pkg = tmp_path / "tackbox"
    pkg.mkdir()
    _setup_hermetic(tmp_path, monkeypatch, pkg, engines_json)

    out = io.StringIO()
    rc = doctor.run(out)
    assert rc == 1
    text = out.getvalue()
    assert "fail platform:" in text
    assert f"wheel built for {_foreign_platform_key()}" in text
    assert "ok opengrep: 1.0.0 at " in text and "(from https://example.invalid/opengrep)" in text
    assert "doctor: 11 checks, " in text


def test_hermetic_payload_mismatch_flags_check(tmp_path, monkeypatch):
    pkg = tmp_path / "tackbox"
    pkg.mkdir()
    (pkg / "bin").mkdir()
    bad = pkg / "bin" / "erclint"
    bad.write_bytes(b"not-the-real-binary")
    engines_json = {
        "payload_sha256": "deadbeef",
        "engines": [
            {
                "id": "erclint",
                "kind": "binary",
                "version": "0.0.0",
                "path": "tackbox/bin/erclint",
                "sha256": "aa" * 32,
                "license": "MIT",
                "license_path": "",
            },
        ],
    }
    _setup_hermetic(tmp_path, monkeypatch, pkg, engines_json)

    out = io.StringIO()
    rc = doctor.run(out)
    assert rc == 1
    text = out.getvalue()
    assert "fail payload-checksums: sha256 mismatch tackbox/bin/erclint" in text


def test_hermetic_missing_payload_flags_check(tmp_path, monkeypatch):
    pkg = tmp_path / "tackbox"
    pkg.mkdir()
    engines_json = {
        "payload_sha256": "deadbeef",
        "engines": [
            {"id": "vendor/package-lock.json", "kind": "pins",
             "path": "tackbox/vendor/package-lock.json", "sha256": "aa" * 32},
        ],
    }
    _setup_hermetic(tmp_path, monkeypatch, pkg, engines_json)

    out = io.StringIO()
    doctor.run(out)
    text = out.getvalue()
    assert "fail payload-checksums: missing tackbox/vendor/package-lock.json" in text


def test_doctor_command_names_a_missing_lockfile(tmp_path, monkeypatch, capsys):
    pkg = tmp_path / "tackbox"
    pkg.mkdir()
    lock = {"id": "lock", "path": "tackbox/vendor/package-lock.json", "sha256": "aa" * 32}
    _setup_hermetic(tmp_path, monkeypatch, pkg, {"engines": [lock]})
    assert cli._dispatch(["doctor"]) == 1
    out, err = capsys.readouterr()
    assert "fail payload-checksums: missing tackbox/vendor/package-lock.json" in out
    assert "doctor: 11 checks, " in out
    assert " eslint=? markdownlint=?" in err


def _commit_one_file(tmp_path: Path, name: str, content: str) -> None:
    """Commit a single file into a fresh repo at tmp_path - a source set of one,
    used to prove a toolchain is/isn't needed by what the tree actually holds."""
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / name).write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "init"],
        cwd=tmp_path, check=True, capture_output=True,
    )


def test_go_toolchain_ok_when_source_set_has_no_go(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _commit_one_file(tmp_path, "hello.py", "print('hi')\n")

    snap = doctor._resolve_source_snapshot()
    with mock.patch("shutil.which", side_effect=lambda name: {"git": "/usr/bin/git", "go": None}.get(name)):
        result = doctor._check_go_toolchain(snap)
    assert result.ok is True
    assert "not needed" in result.detail


# -- java-toolchain check --------------------------------------------------


def _java_repo(tmp_path: Path) -> None:
    """Commit one .java file so the source set needs the java toolchain."""
    _commit_one_file(tmp_path, "Handler.java", "class Handler {}\n")


def test_java_toolchain_ok_when_source_set_has_no_java(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _commit_one_file(tmp_path, "hello.py", "print('hi')\n")
    snap = doctor._resolve_source_snapshot()
    with mock.patch("shutil.which", side_effect=lambda n: {"git": "/usr/bin/git", "java": None}.get(n)):
        result = doctor._check_java_toolchain(snap)
    assert result.ok is True
    assert "not needed" in result.detail


def test_java_toolchain_fails_when_needed_but_absent(tmp_path, monkeypatch):
    # Adversarial: source set has .java but `java` is off PATH -> loud fail,
    # never a silent pass that lets javalint be skipped.
    monkeypatch.chdir(tmp_path)
    _java_repo(tmp_path)
    snap = doctor._resolve_source_snapshot()
    with mock.patch("shutil.which", side_effect=lambda n: {"git": "/usr/bin/git", "java": None}.get(n)):
        result = doctor._check_java_toolchain(snap)
    assert result.ok is False
    assert "not on PATH" in result.detail


def test_java_toolchain_fails_on_old_version(tmp_path, monkeypatch):
    # Adversarial: java present but below the 17 floor javalint compiles to ->
    # fail here rather than as an opaque UnsupportedClassVersionError mid-lint.
    monkeypatch.chdir(tmp_path)
    _java_repo(tmp_path)
    snap = doctor._resolve_source_snapshot()
    monkeypatch.setattr(doctor, "_java_major_version", lambda java: 11)
    with mock.patch("shutil.which", side_effect=lambda n: {"git": "/usr/bin/git", "java": "/usr/bin/java"}.get(n)):
        result = doctor._check_java_toolchain(snap)
    assert result.ok is False
    assert "17" in result.detail and "11" in result.detail


# -- shared snapshot: one resolution, and loud resolution failure ---------


def test_go_toolchain_excludes_attribute_marked_go(tmp_path, monkeypatch):
    # A tree whose only .go file is attribute-excluded needs no go toolchain: the
    # snapshot's included set drops it.
    monkeypatch.chdir(tmp_path)
    # `.gitattributes` is added by _commit_one_file's `git add -A`.
    (tmp_path / ".gitattributes").write_text("gen.go linguist-generated\n")
    _commit_one_file(tmp_path, "gen.go", "package p\n")
    snap = doctor._resolve_source_snapshot()
    with mock.patch("shutil.which", side_effect=lambda n: {"git": "/usr/bin/git", "go": None}.get(n)):
        result = doctor._check_go_toolchain(snap)
    assert result.ok is True
    assert "not needed" in result.detail


def test_go_and_java_sections_share_one_resolution(tmp_path, monkeypatch):
    # Both toolchain sections read one snapshot: attributes resolve exactly once
    # per doctor run (seam spy), not once per section.
    _needs_git()
    monkeypatch.chdir(tmp_path)
    _commit_one_file(tmp_path, "hello.py", "print('hi')\n")
    calls = count_calls(monkeypatch, gitfiles, "resolve_attributes")
    out = io.StringIO()
    with mock.patch.object(engines_mod, "is_hermetic", return_value=False):
        doctor.run(out)
    assert calls["n"] == 1, f"expected one attribute resolution, got {calls['n']}"


def test_unlisted_sources_fail_the_toolchain_checks_beside_the_others(tmp_path, monkeypatch):
    _needs_git()
    monkeypatch.chdir(tmp_path)
    _commit_one_file(tmp_path, "hello.py", "print('hi')\n")

    def boom(*a, **k):
        raise gitfiles.AttributeResolutionError("check-attr exploded")

    monkeypatch.setattr(gitfiles, "resolve_attributes", boom)
    out = io.StringIO()
    with mock.patch.object(engines_mod, "is_hermetic", return_value=False):
        assert doctor.run(out) == 1
    for check in ("go-toolchain", "java-toolchain"):
        assert f"fail {check}: cannot list the source files: check-attr exploded" in out.getvalue()
    assert "doctor: 11 checks, 2 failed" in out.getvalue()


@pytest.mark.parametrize(("git_file", "reason"), [
    ("gitdir: ../gone\n", "not a git repository: "),
    ("garbage\n", "invalid gitfile format"),
])
def test_a_worktree_git_cannot_open_is_not_a_missing_repository(tmp_path, monkeypatch, git_file, reason):
    (tmp_path / ".git").write_text(git_file)
    (tmp_path / "Main.java").write_text("class Main {}\n")
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    with mock.patch.object(engines_mod, "is_hermetic", return_value=False):
        assert doctor.run(out) == 1
    assert "fail java-toolchain: cannot list the source files: git rev-parse failed (exit 128)" in out.getvalue()
    assert reason in out.getvalue()
    assert "ok git-in-path" in out.getvalue()


@pytest.mark.parametrize(
    "banner, major",
    [
        ('openjdk version "21.0.11" 2026-04-21 LTS\n', 21),
        ('openjdk version "17.0.8" 2023-07-18\n', 17),
        ('java version "1.8.0_401"\n', 8),
    ],
)
def test_java_major_version_parses_modern_and_legacy(monkeypatch, banner, major):
    # `java -version` writes to stderr; the parser must read it there.
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda argv, **_: subprocess.CompletedProcess(argv, 0, "", banner))
    assert doctor._java_major_version("/usr/bin/java") == major


@pytest.mark.parametrize(("outcome", "reason"), [
    (subprocess.CompletedProcess([], 3, "", 'openjdk version "21.0.11"\nError: cannot open\n  the archive'),
     'exit 3; openjdk version "21.0.11" Error: cannot open the archive'),
    (subprocess.CompletedProcess([], 0, "", "no version here"), "exit 0; no version here"),
    (subprocess.CompletedProcess([], 0, "", ""), "exit 0; no output"),
    (PermissionError(13, "Permission denied", "/usr/bin/java"), "Permission denied"),
    (subprocess.TimeoutExpired(["java"], 60), "timed out after 60 seconds"),
])
def test_java_check_names_why_the_version_is_unknown(tmp_path, monkeypatch, outcome, reason):
    monkeypatch.chdir(tmp_path)
    _java_repo(tmp_path)
    snapshot = doctor._resolve_source_snapshot()

    def run(_argv, **_kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(doctor.subprocess, "run", run)
    result = doctor._check_java_toolchain(snapshot)
    assert not result.ok
    assert reason in result.detail and "\n" not in result.detail


@pytest.mark.parametrize("stdout", ["", "warning: something\n"])
def test_a_failing_node_is_named_by_its_own_message(tmp_path, monkeypatch, stdout):
    pkg = tmp_path / "tackbox"
    pkg.mkdir()
    _setup_hermetic(tmp_path, monkeypatch, pkg, {})
    monkeypatch.setattr(engines_mod.proc, "run", lambda argv, **_: subprocess.CompletedProcess(
        argv, 9, stdout, "node: bad option: --frobnicate"))
    result = doctor._check_store("npm-packages")
    assert not result.ok
    assert "(exit 9): node: bad option: --frobnicate" in result.detail


# -- ast-grep check --------------------------------------------------------


def _ast_grep(monkeypatch, version: str, origin: str = "python") -> None:
    exe = Path("/venv/bin/ast-grep")
    monkeypatch.setattr(engines_mod, "tool", lambda name: engines_mod.Tool(name, exe, version, origin))
    monkeypatch.setattr(engines_mod, "probe_version", lambda path: version)


def test_ast_grep_ok_when_pinned_version_present(monkeypatch):
    _ast_grep(monkeypatch, engines_mod.AST_GREP_VERSION)
    r = doctor._check_ast_grep()
    assert r.ok and engines_mod.AST_GREP_VERSION in r.detail


def test_ast_grep_fails_when_it_cannot_be_resolved(monkeypatch):
    def missing(name):
        raise engines_mod.EnginesStoreError("ast-grep is not beside the Python interpreter")

    monkeypatch.setattr(engines_mod, "tool", missing)
    r = doctor._check_ast_grep()
    assert not r.ok and "not beside the Python interpreter" in r.detail


def test_ast_grep_fails_on_version_drift(monkeypatch):
    # Adversarial: a grammar-bearing version bump can silently shift resolved
    # scope chains (A7); the pin must fail loudly, not pass on any ast-grep.
    _ast_grep(monkeypatch, "0.45.0")
    r = doctor._check_ast_grep()
    assert not r.ok
    assert "0.45.0" in r.detail and engines_mod.AST_GREP_VERSION in r.detail


def test_an_installed_ast_grep_reports_its_drift_without_failing(monkeypatch):
    _ast_grep(monkeypatch, "0.45.0", origin="installed")
    r = doctor._check_ast_grep()
    assert r.ok
    assert f"0.45.0 at {Path('/venv/bin/ast-grep')} (TACKBOX_USE_INSTALLED; differs from the pinned " \
           f"{engines_mod.AST_GREP_VERSION})" == r.detail


def test_binaries_start_keeps_the_failing_probes_first_stderr_line(tmp_path, monkeypatch):
    pkg = tmp_path / "tackbox"
    pkg.mkdir()
    _setup_hermetic(tmp_path, monkeypatch, pkg, {})
    startup_error = b'\nFatal error: exception Sys_error("/home/u/.config: No such file or directory")\nRaised by\n'

    def run_bytes(argv, **kwargs):
        failing = Path(argv[0]).name == engines_mod.exe_name("opengrep")
        return subprocess.CompletedProcess(argv, 2 if failing else 0, b"", startup_error if failing else b"")

    monkeypatch.setattr(engines_mod.proc, "run_bytes", run_bytes)
    result = doctor._check_binaries_start()
    assert not result.ok
    assert result.detail == 'opengrep(exit=2: Fatal error: exception Sys_error("/home/u/.config: No such file or directory"))'


# -- engine checks ----------------------------------------------------------


def test_engine_check_skipped_in_dev_mode(monkeypatch):
    monkeypatch.setattr(engines_mod, "is_hermetic", lambda: False)
    r = doctor._check_store("opengrep")
    assert r.ok and r.check_id == "opengrep" and "skipped" in r.detail


def test_engine_check_names_the_entry_and_its_source(tmp_path, monkeypatch):
    pkg = tmp_path / "tackbox"
    pkg.mkdir()
    tools = _setup_hermetic(tmp_path, monkeypatch, pkg, {})
    r = doctor._check_store("jscpd")
    assert r.ok
    assert r.detail == f"1.0.0 at {tools['jscpd'].path} (from https://example.invalid/jscpd)"


def test_engine_check_fails_on_an_entry_changed_after_install(tmp_path, monkeypatch):
    pkg = tmp_path / "tackbox"
    pkg.mkdir()
    tools = _setup_hermetic(tmp_path, monkeypatch, pkg, {})
    tools["opengrep"].path.write_bytes(b"patched\n")
    r = doctor._check_store("opengrep")
    assert not r.ok
    assert "changed after install" in r.detail and str(tools["opengrep"].entry) in r.detail


def test_engine_check_reports_a_resolution_failure(monkeypatch):
    monkeypatch.setattr(engines_mod, "is_hermetic", lambda: True)

    def offline(name):
        raise engines_mod.EnginesStoreError("cannot fetch node 22.24.0 from https://nodejs.org/...: offline")

    monkeypatch.setattr(engines_mod, "tool", offline)
    r = doctor._check_store("node")
    assert not r.ok
    assert "https://nodejs.org" in r.detail


def _npm_entry(modules: tuple[str, ...]) -> Path:
    """An npm-packages entry whose node_modules resolves exactly `modules`."""
    def build(tree, _work):
        for module in modules:
            package, _, sub = module.partition("/") if not module.startswith("@") else (module, "", "")
            target = tree / "node_modules" / package / (f"{sub}.js" if sub else "index.js")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("module.exports = {}\n")
        (tree / "node_modules").mkdir(exist_ok=True)
    return store.ensure("npm-packages", "", {"modules": list(modules)}, build, ())


@pytest.mark.parametrize("present,ok", [(engines_mod.NPM_MODULES, True), (("eslint",), False)])
def test_npm_packages_need_every_module_the_wrappers_load_through_the_selected_node(
        tmp_path, monkeypatch, present, ok):
    node = shutil.which("node")
    if node is None:
        pytest.fail("`node` toolchain not found on PATH; install it, do not skip")
    pkg = tmp_path / "tackbox"
    pkg.mkdir()
    tools = _setup_hermetic(tmp_path, monkeypatch, pkg, {})
    entry = _npm_entry(present)
    tools["npm-packages"] = engines_mod.Tool("npm-packages", entry / "node_modules", "1.0.0", "store", entry)
    tools["node"] = engines_mod.Tool("node", Path(node), "24.0.0", "system")
    r = doctor._check_store("npm-packages")
    assert r.ok is ok, r.detail
    if not ok:
        missing = ", ".join(m for m in engines_mod.NPM_MODULES if m != "eslint")
        assert r.detail.startswith(f"node 24.0.0 at {node} cannot resolve {missing} from {entry / 'node_modules'}")


def test_a_stored_ast_grep_changed_after_install_fails(tmp_path, monkeypatch):
    monkeypatch.setenv(store.STORE_ENV, str(tmp_path / "store"))
    entry = _store_entry("ast-grep", {"source_url": "https://example.invalid/ast-grep"})
    exe = entry / engines_mod.exe_name("ast-grep")
    monkeypatch.setattr(engines_mod, "tool", lambda name: engines_mod.Tool(
        name, exe, engines_mod.AST_GREP_VERSION, "store", entry))
    monkeypatch.setattr(engines_mod, "probe_version", lambda path: engines_mod.AST_GREP_VERSION)
    assert doctor._check_ast_grep().ok
    exe.write_bytes(b"patched\n")
    r = doctor._check_ast_grep()
    assert not r.ok and "changed after install" in r.detail


def test_doctor_runs_every_check_when_an_opted_in_tool_is_missing(tmp_path, monkeypatch, capsys):
    pkg = tmp_path / "tackbox"
    (pkg / "vendor").mkdir(parents=True)
    shutil.copyfile(REPO / "engines" / "vendor" / "package-lock.json", pkg / "vendor" / "package-lock.json")
    tools = _setup_hermetic(tmp_path, monkeypatch, pkg, {"tools": {"opengrep": {"version": "2.2.0"}}})
    monkeypatch.setenv(engines_mod.USE_INSTALLED_ENV, "1")
    missing = "TACKBOX_USE_INSTALLED=1 but opengrep is not on PATH"

    def resolve(name):
        if name not in tools or name == "opengrep":
            raise engines_mod.EnginesStoreError(missing if name == "opengrep" else f"no {name} here")
        return tools[name]

    monkeypatch.setattr(engines_mod, "tool", resolve)
    rc = cli._dispatch(["doctor"])
    out, err = capsys.readouterr()
    assert rc == 1
    assert " opengrep=unresolved " in err
    assert f"fail opengrep: {missing}" in out
    assert "doctor: 11 checks, " in out


@pytest.mark.parametrize("origin,version,detail", [
    ("system", "24.1.0", "24.1.0 at {path} (system, fits ^22.18.0 || >=24.0.0)"),
    ("installed", "22.24.0", "22.24.0 at {path} (TACKBOX_USE_INSTALLED; the pinned version)"),
    ("installed", "24.1.0", "24.1.0 at {path} (TACKBOX_USE_INSTALLED; differs from the pinned 22.24.0)"),
])
def test_node_check_names_where_a_path_node_came_from(monkeypatch, origin, version, detail):
    path = Path("/usr/bin/node")
    monkeypatch.setattr(engines_mod, "is_hermetic", lambda: True)
    monkeypatch.setattr(engines_mod, "tool", lambda name: engines_mod.Tool(name, path, version, origin))
    monkeypatch.setattr(engines_mod, "tool_pins", lambda: {"node": {"version": "22.24.0"}})
    r = doctor._check_store("node")
    assert r.ok and r.detail == detail.format(path=path)


# -- attributes section (informational, not a check) -----------------------


def _commit(root: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "init"],
        cwd=root, check=True, capture_output=True,
    )


def _attr_conditions_repo(root: Path) -> None:
    """A repo exercising all four attributes-section condition classes, in the
    order the canonical block pins them."""
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    # class 1: info/attributes mentions an exclusion attribute.
    (root / ".git" / "info").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "info" / "attributes").write_text("*.gen linguist-generated\n")
    # class 3: a tracked carrier with a skip-worktree bit (mentions an attribute).
    (root / "vendor").mkdir()
    (root / "vendor" / ".gitattributes").write_text("** linguist-vendored\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    _commit(root)
    subprocess.run(
        ["git", "update-index", "--skip-worktree", "vendor/.gitattributes"],
        cwd=root, check=True, capture_output=True,
    )
    # class 2: an untracked carrier that mentions an attribute.
    (root / "gen").mkdir()
    (root / "gen" / ".gitattributes").write_text("** linguist-generated\n")
    # class 4: a neutralized attribute source override.
    subprocess.run(["git", "config", "attr.tree", "HEAD"], cwd=root, check=True, capture_output=True)


CANON_ATTR_BLOCK = (
    "attributes: local divergence conditions (informational, not a check):\n"
    "  info/attributes mentions exclusion attributes: .git/info/attributes\n"
    "  untracked .gitattributes mentions exclusion attributes: gen/.gitattributes\n"
    "  carrier index state hides content from diff: vendor/.gitattributes (skip-worktree)\n"
    "  neutralized attribute source override: attr.tree=HEAD\n"
)


def test_attributes_section_renders_canonical_block(tmp_path, monkeypatch):
    _needs_git()
    _attr_conditions_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    doctor._attributes_section(out)
    assert out.getvalue() == CANON_ATTR_BLOCK


def test_attributes_section_absent_when_no_condition(tmp_path, monkeypatch):
    _needs_git()
    _commit_one_file(tmp_path, "hello.py", "print('hi')\n")
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    doctor._attributes_section(out)
    assert out.getvalue() == "", "section must be entirely absent when nothing holds"


def test_doctor_exit0_with_oddities_and_count_unaffected(tmp_path, monkeypatch):
    # The informational lines never affect the exit code or the N-checks tally: a
    # run with all four oddities present is still exit 0 with the pinned 11 checks.
    _needs_git()
    _attr_conditions_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    with mock.patch.object(engines_mod, "is_hermetic", return_value=False):
        rc = doctor.run(out)
    text = out.getvalue()
    assert rc == 0, text
    assert "doctor: 11 checks, 0 failed" in text
    assert "attributes: local divergence conditions (informational, not a check):" in text
    assert "vendor/.gitattributes (skip-worktree)" in text


def test_attributes_linked_worktree_info_attributes_common_dir(tmp_path, monkeypatch):
    # In a linked worktree the effective info/attributes lives in the COMMON git
    # dir; `--git-path` resolves it there (an absolute path into the main .git),
    # never a literal per-worktree $GIT_DIR join.
    _needs_git()
    main = tmp_path / "main"
    main.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=main, check=True, capture_output=True)
    (main / ".git" / "info").mkdir(parents=True, exist_ok=True)
    (main / ".git" / "info" / "attributes").write_text("*.gen linguist-generated\n")
    (main / "f.txt").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=main, check=True, capture_output=True)
    _commit(main)
    wt = tmp_path / "wt"
    subprocess.run(
        ["git", "worktree", "add", "-q", str(wt)], cwd=main, check=True, capture_output=True
    )
    monkeypatch.chdir(wt)
    out = io.StringIO()
    doctor._attributes_section(out)
    text = out.getvalue()
    assert "info/attributes mentions exclusion attributes:" in text
    common = (main / ".git" / "info" / "attributes").resolve().as_posix()
    assert common in text, f"expected common-dir path {common!r} in:\n{text}"
