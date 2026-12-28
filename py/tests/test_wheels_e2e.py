"""Session-scoped e2e: build the tackbox wheel for every platform, install the
host one alone into a fresh venv, and drive it against the fixture repo with a
fresh engine store, so every third-party engine comes from its upstream source
during the session.

Fixture materialization lives in scripts/materialize_fixture.py so the same
seeded violations drive both this session and the wheels CI matrix.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest
from _upstream import fake_tool
from test_cli_reporters import JS_DECLARED, _declare, _init

from tackbox import engines, store

from build_wheels import RUST_NOTICES, compute_payload_sha, load_manifest, python_rule_entries
from rust_licenses import lacks, linked_crates

REPO = Path(__file__).resolve().parents[2]
BUILD_SCRIPT = REPO / "scripts" / "build_wheels.py"
MATERIALIZE_SCRIPT = REPO / "scripts" / "materialize_fixture.py"
VERIFY_SCRIPT = REPO / "scripts" / "verify_fixture.py"
HOST = store.platform_key()


def test_hermetic_hash_changes_with_only_python_rule_or_dependency_pin(tmp_path):
    (tmp_path / 'tackbox' / 'pyrules').mkdir(parents=True)
    sources = [tmp_path / name for name in (
        'tackbox/pyrules/checker.py', 'tackbox/sources.py', 'tackbox/scopes.py',
        'tackbox/unused_markers.py', 'tackbox/gitfiles.py', 'tackbox/filelint.py',
        'tackbox/rustlint.py', 'tackbox/shelllint.py', 'tackbox/pslint.py',
        'tackbox/psparse.py', 'tackbox/psgrammar.py', 'setup.py')]
    for source in sources:
        source.write_text('first\n')
    before = compute_payload_sha(python_rule_entries(tmp_path))
    for source in sources:
        source.write_text('second\n')
        after = compute_payload_sha(python_rule_entries(tmp_path))
        assert after != before, source.name
        before = after


def _needs(cmd: str) -> None:
    if not shutil.which(cmd):
        pytest.fail(f"`{cmd}` toolchain not found on PATH; install it, do not skip")


def _run(argv: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, **kw)


@pytest.fixture(scope="session")
def wheels(tmp_path_factory) -> dict[str, Path]:
    """One wheel per platform: none carries a third-party binary, so this host builds them all."""
    _needs("go")
    _needs("cargo")
    _needs("uv")
    _needs("mvn")
    outdir = tmp_path_factory.mktemp("dist-wheels")
    platforms = sorted(load_manifest()["platforms"])
    result = subprocess.run(
        [sys.executable, str(BUILD_SCRIPT), "--outdir", str(outdir), "--version", "0.0.0",
         "--platform", *platforms],
        env={**os.environ, "TACKBOX_VERSION": "0.0.0"}, capture_output=True, text=True,
    )
    assert result.returncode == 0, (
        f"build_wheels.py exited {result.returncode}\n"
        f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    built = {key: Path(path) for key, path in json.loads(result.stdout)["wheels"].items()}
    assert sorted(built) == platforms
    return built


@pytest.fixture(scope="session")
def hermetic_venv(tmp_path_factory, wheels) -> Path:
    """A fresh venv with only the host wheel installed."""
    v = tmp_path_factory.mktemp("hermetic-venv")
    # uv venv, not python -m venv: off a uv-managed interpreter, libpython is
    # unresolvable via dyld @rpath on macOS.
    env = {k: val for k, val in os.environ.items() if k != "VIRTUAL_ENV"}
    subprocess.run(
        ["uv", "venv", str(v)],
        check=True, capture_output=True, text=True, env=env,
    )
    result = subprocess.run(
        ["uv", "pip", "install", "--python", str(_venv_bin(v, "python")), str(wheels[HOST])],
        capture_output=True, text=True, env=env,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"installing the wheel failed with exit {result.returncode}\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    return v


@pytest.fixture(scope="session")
def fixture_repo(tmp_path_factory) -> Path:
    parent = tmp_path_factory.mktemp("hermetic-fixture-parent")
    root = parent / "repo"
    subprocess.run(
        [sys.executable, str(MATERIALIZE_SCRIPT), str(root)],
        check=True, capture_output=True, text=True,
    )
    sources = {
        "unused.py": "import os\ndef public():\n    unused = 1\n    return 2\ndef _dead():\n    pass\n",
        "clean.py": "import json as _json\ndef public():\n    return 1\n",
        "pkga/unused.go": "package pkga\nfunc deadPrivate() {}\nfunc called(unused int) int { return 1 }\nfunc PublicUse() int { return called(3) }\n",
        "Unused.java": "import java.util.Map;\nclass Unused {\n    private int deadField;\n    private void deadMethod() {}\n    int publicUse() { int deadLocal = 1; return 2; }\n}\n",
        "unused.js": "const deadJs = 1;\nexport function publicJs() { return 2; }\n",
        "unused.ts": "type DeadType = number;\nexport const publicTs = 2;\n",
        "Unused.svelte": "<script>const deadSvelte = 1; const visible = 2;</script>\n<p>{visible}</p>\n",
    }
    for name, source in sources.items():
        (root / name).write_text(source, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    return root


def _venv_bin(venv: Path, name: str) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / f"{name}.exe"
    return venv / "bin" / name


def _tackbox(venv: Path) -> Path:
    return _venv_bin(venv, "tackbox")


_DECOYS = {"opengrep": "opengrep 9.9.9", "jscpd": "jscpd 9.9.9", "node": "v18.0.0", "ast-grep": "ast-grep 9.9.9"}


@pytest.fixture(scope="session")
def decoys(fixture_repo) -> dict:
    """An opengrep, a jscpd, an out-of-range node and an ast-grep that log every
    call, beside the repo (outside its source set) and first on PATH as a path
    relative to the repo, which is the child's working directory."""
    directory = fixture_repo.parent / "decoys"
    log = fixture_repo.parent / "decoys.log"
    for name, version in _DECOYS.items():
        fake_tool(directory, name, version, log)
    return {"dir": directory, "relative": os.path.relpath(directory, fixture_repo), "log": log}


@pytest.fixture(scope="session")
def session_store(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("engine-store")


@pytest.fixture(scope="session")
def hermetic_env(decoys, session_store) -> dict:
    """The venv is driven by entrypoint path, unactivated, as launchers and CI
    drive it; go, java and git stay on PATH behind the decoys."""
    drop = {"PYTHONPATH", "PYTHONHOME", engines.USE_INSTALLED_ENV}
    env = {key: value for key, value in os.environ.items() if key not in drop}
    env["PATH"] = os.pathsep.join([decoys["relative"], env.get("PATH", "")])
    env[store.STORE_ENV] = str(session_store)
    return env


@pytest.fixture(scope="session")
def first_doctor(hermetic_venv, fixture_repo, hermetic_env) -> subprocess.CompletedProcess:
    """The session's first run: it fetches every engine into the empty store."""
    return _run([str(_tackbox(hermetic_venv)), "doctor"], cwd=fixture_repo, env=hermetic_env)


def _child_which(name: str, env: dict, cwd: Path) -> str | None:
    """The executable the child resolves: relative PATH entries against its
    working directory, extensions by the host's PATHEXT."""
    entries = [entry if os.path.isabs(entry) else str(cwd / entry)
               for entry in env["PATH"].split(os.pathsep) if entry]
    return shutil.which(name, path=os.pathsep.join(entries))


def _doctor_line(stdout: str, check: str) -> str:
    return next(line for line in stdout.splitlines() if line.split(" ", 2)[1:2] == [f"{check}:"])


def test_first_run_fetches_every_engine_upstream_into_the_store(first_doctor, session_store):
    assert first_doctor.returncode == 0, first_doctor.stdout + first_doctor.stderr
    assert " checks, 0 failed" in first_doctor.stdout
    assert _doctor_line(first_doctor.stdout, "tree-sitter-pwsh").endswith("(installed with tackbox)")
    pins = load_manifest()["platforms"][HOST]["tools"]
    fetched = [line for line in first_doctor.stderr.splitlines() if line.startswith("tackbox: fetching ")]
    assert fetched == [f"tackbox: fetching {name} {pins[name]['version']} from {pins[name]['source_url']}"
                       for name in ("opengrep", "jscpd", "node")]
    entries = sorted(p.name.rsplit("-", 1)[0] for p in session_store.iterdir() if not p.name.startswith("."))
    assert entries == ["jscpd-5.4.4", "node-22.24.0", "npm-packages", "opengrep-2.2.0"]
    for name in ("opengrep", "jscpd", "node"):
        line = _doctor_line(first_doctor.stdout, name)
        assert line.startswith(f"ok {name}: {pins[name]['version']} at {session_store}")
        assert line.endswith(f"(from {pins[name]['source_url']})")


def test_engines_run_from_the_store_never_the_path_tools(hermetic_venv, fixture_repo, hermetic_env,
                                                        decoys, session_store, first_doctor):
    for name in _DECOYS:
        found = _child_which(name, hermetic_env, fixture_repo)
        assert found and Path(found).parent.samefile(decoys["dir"]), f"{name} decoy not first for the child"
    decoys["log"].unlink(missing_ok=True)
    report = fixture_repo.parent / "provenance.json"
    lint = _run([str(_tackbox(hermetic_venv)), "lint", ".", "--no-cache", "--codequality", str(report)],
                cwd=fixture_repo, env=hermetic_env)
    doctor = _run([str(_tackbox(hermetic_venv)), "doctor"], cwd=fixture_repo, env=hermetic_env)
    assert lint.returncode == 1 and doctor.returncode == 0, lint.stderr + doctor.stdout
    # Only the system-node probe may touch a decoy; it is out of range, so it is never used.
    calls = decoys["log"].read_text().splitlines() if decoys["log"].exists() else []
    assert set(calls) <= {"node --version"}, calls
    for name in ("opengrep", "jscpd", "node", "npm-packages"):
        assert f" at {session_store}" in _doctor_line(doctor.stdout, name)
    assert f"{_venv_bin(hermetic_venv, 'ast-grep')} ({engines.AST_GREP_VERSION})" in _doctor_line(doctor.stdout, "ast-grep")
    issues = json.loads(report.read_text(encoding="utf-8"))
    # Only the real opengrep runs the go-exit-in-recover rule.
    assert any(i["check_name"] == "go-exit-in-recover" for i in issues)
    assert not [i for i in issues if i["check_name"] == "tackbox-engine-error"]


def test_an_incomplete_store_entry_is_refused_and_no_path_tool_runs(tmp_path, hermetic_venv, fixture_repo,
                                                                   hermetic_env, decoys, session_store,
                                                                   first_doctor):
    """A store copy cut short leaves the opengrep entry's directory without its
    contents; the decoy opengrep first on PATH must still never run."""
    copied = tmp_path / "copied-store"
    incomplete = copied / _store_entry(session_store, "opengrep-").name
    incomplete.mkdir(parents=True)
    decoys["log"].unlink(missing_ok=True)
    result = _run([str(_tackbox(hermetic_venv)), "lint", "pkgb", "--no-cache"], cwd=fixture_repo,
                  env={**hermetic_env, store.STORE_ENV: str(copied)})
    assert result.returncode == 2, result.stdout + result.stderr
    reason = f"{incomplete} is incomplete: it has no install record"
    assert any("erclint-opengrep" in line and reason in line
               for line in result.stderr.splitlines()), result.stderr
    assert not decoys["log"].exists(), decoys["log"].read_text()


def test_the_shared_verifier_accepts_the_installed_wheel(hermetic_venv, fixture_repo, hermetic_env, first_doctor):
    for check in ("hook", "lint"):
        result = _run([sys.executable, str(VERIFY_SCRIPT), check, str(fixture_repo), str(_tackbox(hermetic_venv))],
                      env=hermetic_env)
        assert result.returncode == 0, f"{check}:\n{result.stdout}\n{result.stderr}"


def test_fetch_lists_every_entry_a_run_can_need(hermetic_venv, fixture_repo, hermetic_env, session_store,
                                                first_doctor):
    result = _run([str(_tackbox(hermetic_venv)), "fetch"], cwd=fixture_repo, env=hermetic_env)
    assert result.returncode == 0, result.stdout + result.stderr
    listed = dict(line.split(": ", 1) for line in result.stdout.splitlines())
    assert sorted(listed) == ["jscpd", "node", "npm-packages", "opengrep"]
    assert all(Path(entry).parent == session_store for entry in listed.values())
    assert "tackbox: fetching" not in result.stderr


def test_hermetic_lint_finds_all_engine_violations(hermetic_venv, fixture_repo, hermetic_env, first_doctor):
    result = _run(
        [str(_tackbox(hermetic_venv)), "lint", ".", "--no-cache"],
        cwd=fixture_repo, env=hermetic_env,
    )
    assert result.returncode == 1, (
        f"expected exit 1, got {result.returncode}\n"
        f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    assert "== erclint ==" in result.stdout
    assert "== erclint-opengrep ==" in result.stdout
    assert "== javalint ==" in result.stdout
    assert "== tackbox-eslint ==" in result.stdout
    assert "== tackbox-mdlint ==" in result.stdout
    # erclint ERC001 on pkga/violate.go
    assert "ERC001" in result.stdout
    assert "pkga" in result.stdout
    # javalint JV001 (swallowed catch) on Handler.java - the hermetic `java -jar`
    # path end to end, from the jar packed into the wheel.
    assert "JV001" in result.stdout
    assert "Handler.java" in result.stdout
    # same JV001, one directory deep: the repo-relative key must use "/" even
    # on a Windows runner (javasub/Deep.java, not javasub\Deep.java).
    assert "javasub/Deep.java" in result.stdout
    assert "javasub\\Deep.java" not in result.stdout
    # eslint no-swallow-catch on swallow.js
    assert "no-swallow-catch" in result.stdout
    assert "MD-CHARS" in result.stdout
    for rule in ("python-unused-import", "python-unused-variable", "python-unused-private",
                 "ERC010", "ERC011", "JV011", "JV012", "JV013", "JV014",
                 "@typescript-eslint/no-unused-vars"):
        assert rule in result.stdout, result.stdout + result.stderr

    report_path = fixture_repo.parent / "quality.json"
    quality = _run(
        [str(_tackbox(hermetic_venv)), "lint", ".", "--no-cache", "--codequality", str(report_path)],
        cwd=fixture_repo, env=hermetic_env,
    )
    assert quality.returncode == 1, quality.stdout + quality.stderr
    issues = json.loads(report_path.read_text(encoding="utf-8"))
    locations = {(i['check_name'], i['location']['path'], i['location']['lines']['begin']) for i in issues}
    assert {
        ('python-unused-import', 'unused.py', 1),
        ('python-unused-variable', 'unused.py', 3),
        ('python-unused-private', 'unused.py', 5),
        ('unused', 'pkga/unused.go', 2), ('unusedparams', 'pkga/unused.go', 3),
        ('go-exit-in-recover', 'pkgb/recover.go', 7),
        ('JV011', 'Unused.java', 5), ('JV012', 'Unused.java', 3),
        ('JV013', 'Unused.java', 4), ('JV014', 'Unused.java', 1),
        ('@typescript-eslint/no-unused-vars', 'unused.js', 1),
        ('@typescript-eslint/no-unused-vars', 'unused.ts', 1),
        ('@typescript-eslint/no-unused-vars', 'Unused.svelte', 1),
    } <= locations
    assert not any(i['location']['path'] == 'clean.py' for i in issues)


def test_the_wheel_validates_a_js_reporter_declaration(tmp_path, hermetic_venv, hermetic_env, first_doctor):
    (tmp_path / "app.js").write_text(JS_DECLARED)
    _init(tmp_path)
    lint = [str(_tackbox(hermetic_venv)), "lint", ".", "--no-cache"]
    _declare(tmp_path, "app.js#myReport: local js sink\n")
    declared = _run(lint, cwd=tmp_path, env=hermetic_env)
    assert declared.returncode == 0, declared.stdout + declared.stderr
    _declare(tmp_path, "app.js#nope: dead\n")
    dead = _run(lint, cwd=tmp_path, env=hermetic_env)
    assert dead.returncode == 2, dead.stdout + dead.stderr
    assert "no top-level function nope in app.js" in dead.stderr


def _store_entry(session_store: Path, prefix: str) -> Path:
    (entry,) = [p for p in session_store.iterdir() if p.name.startswith(prefix)]
    return entry


def test_doctor_fails_on_a_patched_transitive_npm_package(hermetic_venv, fixture_repo, hermetic_env,
                                                          session_store, first_doctor):
    """A byte flipped anywhere in an entry turns doctor red; this one targets a
    dependency of a dependency, which no top-level pin covers."""
    modules = _store_entry(session_store, "npm-packages-") / "node_modules"
    lock = json.loads((REPO / "engines" / "vendor" / "package.json").read_text())
    victim = next(p for p in sorted(modules.rglob("*.js"))
                  if p.is_file() and p.relative_to(modules).parts[0] not in lock["dependencies"]
                  and not p.relative_to(modules).parts[0].startswith(("@typescript-eslint", ".")))
    original = victim.read_bytes()
    tackbox = _tackbox(hermetic_venv)
    try:
        victim.write_bytes(original + b"\n// locally patched\n")
        result = _run([str(tackbox), "doctor"], cwd=fixture_repo, env=hermetic_env)
        assert result.returncode == 1, result.stdout
        assert _doctor_line(result.stdout, "npm-packages").startswith("fail npm-packages: ")
        assert "changed after install" in result.stdout
        assert _doctor_line(result.stdout, "opengrep").startswith("ok opengrep: ")
    finally:
        victim.write_bytes(original)
    result = _run([str(tackbox), "doctor"], cwd=fixture_repo, env=hermetic_env)
    assert result.returncode == 0, "doctor must recover after restore"


def test_doctor_fails_on_a_patched_opengrep(hermetic_venv, fixture_repo, hermetic_env, session_store, first_doctor):
    binary = _store_entry(session_store, "opengrep-") / engines.exe_name("opengrep")
    original = binary.read_bytes()
    tackbox = _tackbox(hermetic_venv)
    try:
        binary.write_bytes(original + b"locally patched\n")
        result = _run([str(tackbox), "doctor"], cwd=fixture_repo, env=hermetic_env)
        assert result.returncode == 1, result.stdout
        assert _doctor_line(result.stdout, "opengrep").startswith("fail opengrep: ")
        assert _doctor_line(result.stdout, "npm-packages").startswith("ok npm-packages: ")
    finally:
        binary.write_bytes(original)
    result = _run([str(tackbox), "doctor"], cwd=fixture_repo, env=hermetic_env)
    assert result.returncode == 0, "doctor must recover after restore"


def test_hermetic_banner_carries_engines_sha_and_versions(hermetic_venv, fixture_repo, hermetic_env, first_doctor):
    result = _run(
        [str(_tackbox(hermetic_venv)), "lint", ".", "--no-cache"],
        cwd=fixture_repo, env=hermetic_env,
    )
    banner = next((line for line in result.stderr.splitlines() if line.startswith("tackbox ")), None)
    assert banner is not None, f"no banner on stderr:\n{result.stderr}"
    assert "engines=sha256:" in banner
    assert "opengrep=2.2.0" in banner
    assert "node=22.24.0" in banner
    assert "eslint=" in banner and "eslint=?" not in banner
    assert "rumdl=" in banner and "rumdl=?" not in banner


@pytest.fixture
def installed_tools(tmp_path, hermetic_venv, session_store, first_doctor) -> Path:
    """Copies, not links, of the pinned opengrep and jscpd and of the venv's
    ast-grep, as a user would install them."""
    directory = tmp_path / "installed"
    directory.mkdir()
    for prefix in ("opengrep-", "jscpd-"):
        for item in _store_entry(session_store, prefix).iterdir():
            if item.name != store.RECORD:
                shutil.copy2(item, directory / item.name)
    shutil.copy2(_venv_bin(hermetic_venv, "ast-grep"), directory / engines.exe_name("ast-grep"))
    return directory


def _opted_in_env(tmp_path: Path, first_on_path: list[Path]) -> dict:
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
    env["PATH"] = os.pathsep.join([*map(str, first_on_path), env.get("PATH", "")])
    env[store.STORE_ENV] = str(tmp_path / "opt-in-store")
    env[engines.USE_INSTALLED_ENV] = "1"
    return env


def test_the_opt_in_lints_with_installed_tools_and_names_each_version(
        tmp_path, hermetic_venv, fixture_repo, installed_tools):
    _needs("node")
    _needs("npm")
    env = _opted_in_env(tmp_path, [installed_tools])
    report = tmp_path / "quality.json"
    result = _run([str(_tackbox(hermetic_venv)), "lint", ".", "--no-cache", "--codequality", str(report)],
                  cwd=fixture_repo, env=env)
    assert result.returncode == 1, result.stdout + result.stderr
    # The fixture has no suppression marker, so lint never needs ast-grep; doctor does.
    doctor = _run([str(_tackbox(hermetic_venv)), "doctor"], cwd=fixture_repo, env=env)
    for name, version, output in (("opengrep", "2.2.0", result.stderr), ("jscpd", "5.4.4", result.stderr),
                                  ("ast-grep", engines.AST_GREP_VERSION, doctor.stderr)):
        found = _child_which(name, env, fixture_repo)
        assert f"tackbox: TACKBOX_USE_INSTALLED: {name} {version} at {found} matches the pin" in output
    node = engines.probe_version(Path(_child_which("node", env, fixture_repo)))
    note = "matches the pin" if node == "22.24.0" else "differs from the pinned 22.24.0"
    assert f"tackbox: TACKBOX_USE_INSTALLED: node {node} at {_child_which('node', env, fixture_repo)} {note}" \
        in result.stderr
    issues = json.loads(report.read_text(encoding="utf-8"))
    assert any(i["check_name"] == "go-exit-in-recover" for i in issues)
    assert not [i for i in issues if i["check_name"] == "tackbox-engine-error"]
    fetched = sorted(p.name for p in (tmp_path / "opt-in-store").iterdir() if not p.name.startswith("."))
    assert [name.rsplit("-", 1)[0] for name in fetched] == ["npm-packages"]


def test_the_opt_in_reports_an_installed_version_that_differs_from_the_pin(
        tmp_path, hermetic_venv, fixture_repo, installed_tools):
    older = tmp_path / "older"
    fake_tool(older, "opengrep", "opengrep 1.0.0", tmp_path / "older.log")
    env = _opted_in_env(tmp_path, [older, installed_tools])
    result = _run([str(_tackbox(hermetic_venv)), "doctor"], cwd=fixture_repo, env=env)
    found = _child_which("opengrep", env, fixture_repo)
    assert f"tackbox: TACKBOX_USE_INSTALLED: opengrep 1.0.0 at {found} differs from the pinned 2.2.0" in result.stderr
    assert _doctor_line(result.stdout, "opengrep") == (
        f"ok opengrep: 1.0.0 at {found} (TACKBOX_USE_INSTALLED; differs from the pinned 2.2.0)"
    )


def test_the_opt_in_runs_an_installed_ast_grep_not_the_dependency_uvx_puts_first(
        tmp_path, hermetic_venv, fixture_repo, session_store, first_doctor):
    """uvx runs tackbox with its environment's bin, which holds the ast-grep-cli
    dependency, first on PATH; the ast-grep the user installed comes after it."""
    own_bin = _venv_bin(hermetic_venv, "ast-grep").parent
    external = tmp_path / "external"
    fake_tool(external, "ast-grep", "ast-grep 0.44.0", tmp_path / "external.log")
    env = {**_opted_in_env(tmp_path, [own_bin, external]), store.STORE_ENV: str(session_store)}
    result = _run([str(_tackbox(hermetic_venv)), "doctor"], cwd=fixture_repo, env=env)
    found = _child_which("ast-grep", {"PATH": str(external)}, fixture_repo)
    pinned = engines.AST_GREP_VERSION
    assert f"tackbox: TACKBOX_USE_INSTALLED: ast-grep 0.44.0 at {found} differs from the pinned {pinned}" \
        in result.stderr
    assert _doctor_line(result.stdout, "ast-grep") == (
        f"ok ast-grep: 0.44.0 at {found} (TACKBOX_USE_INSTALLED; differs from the pinned {pinned})"
    )


def test_build_restores_source_tree(wheels):
    """Leftover staged files in py/tackbox would ride into every dev
    `uv run --directory py` rebuild."""
    pkg = REPO / "py" / "tackbox"
    for sub in ("bin", "rules", "third_party", "vendor"):
        assert not (pkg / sub).exists(), f"{sub} not restored"
    assert not (pkg / "engines.json").exists(), "engines.json not restored"


def test_every_wheel_pins_its_platform_engines_and_ships_none(wheels):
    manifest = load_manifest()
    for key, wheel in wheels.items():
        with zipfile.ZipFile(wheel) as zf:
            names = set(zf.namelist())
            ej = json.loads(zf.read("tackbox/engines.json"))
            assert zf.read("tackbox/vendor/package-lock.json") == (REPO / "engines" / "vendor" / "package-lock.json").read_bytes()
        suffix = ".exe" if key == "windows-x86_64" else ""
        assert {n for n in names if n.startswith("tackbox/bin/")} == {
            *(f"tackbox/bin/{cmd}{suffix}" for cmd in ("erclint", "erclint-opengrep", "tackbox-jscpd",
                                                       "tackbox-mdlint")),
            "tackbox/bin/javalint.jar",
        }, key
        assert ej["platform"] == key
        assert ej["tools"] == manifest["platforms"][key]["tools"]


def test_unix_wheels_install_only_the_native_binaries_as_executable(wheels):
    """Installers take the mode from the wheel; uv ignores it unless the entry says Unix (3)."""
    for key, wheel in wheels.items():
        if key == "windows-x86_64":
            continue
        with zipfile.ZipFile(wheel) as zf:
            modes = {entry.filename: (entry.create_system, entry.external_attr >> 16) for entry in zf.infolist()}
        native = {cmd: modes.pop(f"tackbox/bin/{cmd}")
                  for cmd in ("erclint", "erclint-opengrep", "tackbox-jscpd", "tackbox-mdlint")}
        assert set(native.values()) == {(3, 0o100755)}, (key, native)
        assert not [name for name, (_, mode) in modes.items() if mode & 0o111], key


def _elf(binary: bytes) -> tuple[int, bool]:
    """The machine, and whether a dynamic loader must exist to start it."""
    assert binary[:5] == b"\x7fELF\x02"
    (machine,), (headers,) = struct.unpack_from("<H", binary, 18), struct.unpack_from("<Q", binary, 32)
    size, count = struct.unpack_from("<HH", binary, 54)
    kinds = {struct.unpack_from("<I", binary, headers + index * size)[0] for index in range(count)}
    return machine, 3 in kinds


def _macho(binary: bytes) -> tuple[int, set[str], bool]:
    """The CPU type, the libraries loaded, and whether it is signed."""
    magic, cpu, _, _, commands = struct.unpack_from("<5I", binary)
    assert magic == 0xFEEDFACF
    offset, libraries, signed = 32, set(), False
    for _ in range(commands):
        command, size = struct.unpack_from("<2I", binary, offset)
        if command == 0xC:
            (name,) = struct.unpack_from("<I", binary, offset + 8)
            libraries.add(binary[offset + name:offset + size].rstrip(b"\0").decode())
        signed = signed or command == 0x1D
        offset += size
    return cpu, libraries, signed


def test_every_mdlint_binary_runs_on_a_bare_platform(wheels):
    binaries = {}
    for key, wheel in wheels.items():
        with zipfile.ZipFile(wheel) as zf:
            binaries[key] = zf.read("tackbox/bin/tackbox-mdlint" + (".exe" if key == "windows-x86_64" else ""))
    assert _elf(binaries["linux-x86_64"]) == (62, False)
    for key in ("linux-aarch64", "android-aarch64"):
        assert _elf(binaries[key]) == (183, False), key
    cpu, libraries, signed = _macho(binaries["macos-aarch64"])
    assert cpu == 0x0100000C and signed
    assert libraries and all(name.startswith("/usr/lib/") for name in libraries), libraries
    windows = binaries["windows-x86_64"]
    (header,) = struct.unpack_from("<I", windows, 0x3C)
    assert struct.unpack_from("<4sH", windows, header) == (b"PE\0\0", 0x8664)
    assert b"vcruntime" not in windows.lower() and b"libgcc" not in windows.lower()


def test_thin_wheel_carries_javalint_jar(wheels):
    """F8a: the wheel ships the platform-independent javalint.jar and pins it in
    engines.json, so doctor checksums it. A dropped jar must fail the build
    here, not the consumer."""
    with zipfile.ZipFile(wheels[HOST]) as zf:
        ej = json.loads(zf.read("tackbox/engines.json"))
    entry = next((e for e in ej["engines"] if e.get("id") == "javalint"), None)
    assert entry is not None, "engines.json is missing the javalint entry"
    assert entry["path"] == "tackbox/bin/javalint.jar"
    assert entry.get("sha256"), "javalint entry must carry a sha256 for doctor"
    python_entries = python_rule_entries(REPO / 'py')
    by_id = {component['id']: component for component in ej['engines']}
    for component in python_entries:
        assert by_id[component['id']]['sha256'] == component['sha256']


def _incomplete_licenses(read, prefix: str) -> list[str]:
    problems = []
    for component in json.loads(read(prefix + "inventory.json"))["components"]:
        paths = [component["license_path"], *component.get("additional_license_paths", ())]
        text = "\n".join(read(prefix + path).decode("utf-8") for path in paths)
        missing = [clause for license_id in component["license"].split(" AND ") for clause in lacks(text, license_id)]
        if missing:
            problems.append(f"{prefix}{component['license_path']} ({component['id']}, {component['license']}): "
                            f"missing {missing}")
    return problems


def test_every_wheel_and_jar_ships_complete_license_texts(wheels):
    for key, wheel in wheels.items():
        with zipfile.ZipFile(wheel) as zf:
            licenses = sorted(n for n in zf.namelist() if n.startswith("tackbox/third_party/licenses/"))
            assert {n.split("/")[3] for n in licenses} == {"go", "javalint", "rust", "tackbox.LICENSE.txt"}, key
            problems = [problem for engine in ("go", "javalint", "rust")
                        for problem in _incomplete_licenses(zf.read, f"tackbox/third_party/licenses/{engine}/")]
            own = zf.read("tackbox/third_party/licenses/tackbox.LICENSE.txt").decode()
            problems += [f"tackbox.LICENSE.txt missing {c!r}" for c in lacks(own, "MIT")]
            with zipfile.ZipFile(io.BytesIO(zf.read("tackbox/bin/javalint.jar"))) as jar:
                problems += _incomplete_licenses(jar.read, "META-INF/third-party/")
                jar_own = jar.read("META-INF/LICENSE").decode()
                problems += [f"jar META-INF/LICENSE missing {c!r}" for c in lacks(jar_own, "MIT")]
        assert not problems, f"{wheel.name}:\n" + "\n".join(problems)


def test_thin_wheel_preserves_engine_dependency_licenses(wheels, tmp_path):
    dependency_file = tmp_path / "maven-runtime.txt"
    # Windows ships mvn as mvn.cmd, which CreateProcess resolves only by full path.
    mvn = shutil.which("mvn")
    assert mvn, "`mvn` toolchain not found on PATH; install it, do not skip"
    subprocess.run([
        mvn, "-q", "-B", "-f", str(REPO / "java" / "pom.xml"),
        "org.apache.maven.plugins:maven-dependency-plugin:3.7.0:list", "-DincludeScope=runtime", f"-DoutputFile={dependency_file}",
    ], check=True, capture_output=True, text=True)
    maven_dependencies = set()
    for line in dependency_file.read_text().splitlines():
        fields = line.strip().split(":")
        if len(fields) >= 5 and fields[-1].split()[0] in {"compile", "runtime"}:
            maven_dependencies.add((fields[0] + ":" + fields[1], fields[-2]))
    assert maven_dependencies
    assert not any("Saxon" in name or "xmlresolver" in name for name, _ in maven_dependencies)
    with zipfile.ZipFile(wheels[HOST]) as wheel:
        names = set(wheel.namelist())
        metadata = json.loads(wheel.read("tackbox/engines.json"))
        inventories = {}
        for engine in ("go", "javalint", "rust"):
            prefix = f"tackbox/third_party/licenses/{engine}/"
            inventory = json.loads(wheel.read(prefix + "inventory.json"))
            inventories[engine] = inventory["components"]
            assert wheel.read(prefix + "NOTICE.txt") == (REPO / "engines" / "licenses" / engine / "NOTICE.txt").read_bytes()
            for component in inventory["components"]:
                # Cargo links two versions of one crate where its dependents need both.
                entry = next(e for e in metadata["engines"]
                             if e["id"] == f"{engine}-dependency/{component['id']}"
                             and e["version"] == component["version"])
                assert entry["license"] == component["license"]
                assert entry["license_path"] == prefix + component["license_path"]
                source = REPO / "engines" / "licenses" / engine / component["license_path"]
                if source.name != RUST_NOTICES:
                    assert wheel.read(entry["license_path"]) == source.read_bytes()
                if component.get("notice_path"):
                    assert entry["notice_path"] == prefix + component["notice_path"]
                    assert wheel.read(entry["notice_path"]) == (source.parent / component["notice_path"]).read_bytes()
        assert {(c["id"], c["version"]) for c in inventories["javalint"]} == maven_dependencies
        crates = {(c["id"], c["version"]) for c in inventories["rust"] if c.get("kind") != "runtime"}
        assert crates == linked_crates(), "run scripts/rust_licenses.py"
        toolchain = tomllib.loads((REPO / "rust-toolchain.toml").read_text())["toolchain"]
        assert {c["id"]: c["version"] for c in inventories["rust"] if c.get("kind") == "runtime"}["rust"] \
            == toolchain["channel"], "run scripts/rust_licenses.py"
        linked_modules = set()
        build_versions = set()
        for command in ("erclint", "erclint-opengrep", "tackbox-jscpd"):
            path = next(n for n in names if n in {f"tackbox/bin/{command}", f"tackbox/bin/{command}.exe"})
            binary = tmp_path / Path(path).name
            binary.write_bytes(wheel.read(path))
            info = subprocess.run(["go", "version", "-m", str(binary)], check=True, capture_output=True, text=True).stdout
            build_versions.add(info.splitlines()[0].rsplit(': ', 1)[1].removeprefix('go'))
            for line in info.splitlines():
                fields = line.split()
                if fields and fields[0] == "dep":
                    linked_modules.add((fields[1], fields[2]))
        recorded_modules = {(c["id"], c["version"]) for c in inventories["go"]
                            if c.get("kind") != "runtime" and not c.get("vendored_source")}
        recorded_modules.update((c["id"], c["version"]) for c in inventories["go"]
                                if c.get("vendored_source") and c["id"] in dict(linked_modules))
        assert recorded_modules == linked_modules
        vendored = [c for c in inventories["go"] if c.get("vendored_source") and c["id"] not in dict(linked_modules)]
        assert {c["id"] for c in vendored} == {"golang.org/x/tools/gopls"}
        assert all((REPO / c["local_path"]).is_file() for c in vendored)
        assert {(c["id"], c["version"]) for c in inventories["go"] if c.get("kind") == "runtime"} == {
            ('go', version) for version in build_versions
        }
        with zipfile.ZipFile(io.BytesIO(wheel.read("tackbox/bin/javalint.jar"))) as jar:
            prefix = "tackbox/third_party/licenses/javalint/"
            for filename in (REPO / "engines" / "licenses" / "javalint").iterdir():
                assert jar.read("META-INF/third-party/" + filename.name) == wheel.read(prefix + filename.name)
            assert not any(n.startswith(("net/sf/saxon/", "org/xmlresolver/")) for n in jar.namelist())
            assert "META-INF/LICENSE.txt" not in jar.namelist()
            assert "META-INF/NOTICE.txt" not in jar.namelist()
            assert "META-INF/LICENSE" in jar.namelist()
