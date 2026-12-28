"""Unit tests for the (unit, engine) cache module.

These pin the plan's cache semantics before implementation:

- Layout: `<root>/<CACHE_VERSION>/<engines-hash>/<unit-digest>.<engine-id>`.
- Marker is an empty file; `is_cached` re-touches on hit for LRU.
- `mark_clean` never raises; corruption -> rerun, not fail.
- `gc_stale_engines` drops non-current engines-hash dirs.
- `gc_soft_cap` drops oldest markers within the current dir once the cap
  is exceeded.
- erclint unit digest = import-path + own `.go` files + transitive
  in-module deps' `.go` files + go.mod + go.sum + selected Go toolchain version.

End-to-end CLI cache tests live in test_cli_cache.py.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tackbox import cache, reporters
from tackbox.engines import Tool


# -- Layout


def test_cache_key_marker_layout(tmp_path):
    key = cache.CacheKey(engines_hash="e1", unit_digest="ab12", engine_id="erclint")
    assert key.marker(tmp_path) == tmp_path / "e1" / "ab12.erclint"


def _payload_tree(root: Path) -> None:
    (root / "go" / "analyzers").mkdir(parents=True)
    (root / "go" / "analyzers" / "a.go").write_text("package a\n")
    (root / "js" / "rules").mkdir(parents=True)
    (root / "js" / "rules" / "r.js").write_text("rule\n")
    (root / "bin").mkdir()
    (root / "bin" / "t.js").write_text("wrapper\n")
    (root / "eslint.config.preset.js").write_text("preset\n")
    (root / "package.json").write_text("{}\n")
    (root / "package-lock.json").write_text("{}\n")
    (root / "py").mkdir()
    (root / "py" / "cli.py").write_text("orchestrator\n")


def test_engines_hash_dev_is_deterministic(tmp_path):
    _payload_tree(tmp_path)
    assert cache.engines_hash_dev(tmp_path) == cache.engines_hash_dev(tmp_path)


def test_engines_hash_dev_changes_when_rule_source_changes(tmp_path):
    _payload_tree(tmp_path)
    before = cache.engines_hash_dev(tmp_path)
    (tmp_path / "js" / "rules" / "r.js").write_text("edited rule\n")
    assert cache.engines_hash_dev(tmp_path) != before


@pytest.mark.parametrize("relative", ["py/tackbox/pyrules/checker.py", "py/tackbox/engines.py", "py/tackbox/gitfiles.py",
                                      "py/setup.py", "go.mod", "go.sum"])
def test_engines_hash_dev_changes_with_python_rules_and_go_dependencies(tmp_path, relative):
    _payload_tree(tmp_path)
    target = tmp_path / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("first\n")
    before = cache.engines_hash_dev(tmp_path)
    target.write_text("second\n")
    assert cache.engines_hash_dev(tmp_path) != before


def test_engines_hash_dev_ignores_orchestrator_sources(tmp_path):
    _payload_tree(tmp_path)
    before = cache.engines_hash_dev(tmp_path)
    (tmp_path / "py" / "cli.py").write_text("edited orchestrator\n")
    assert cache.engines_hash_dev(tmp_path) == before


@pytest.mark.parametrize("engine_id,argv,stderr", [
    ("tackbox-eslint", ["node", "--version"], False),
    ("javalint", ["java", "-version"], True),
])
def test_external_runtime_version_invalidates_marker(monkeypatch, tmp_path, engine_id, argv, stderr):
    manifest = tmp_path / "node_modules" / "eslint" / "package.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"version":"9.0.0"}')
    monkeypatch.setattr(cache, "is_hermetic", lambda: False)
    version = {"value": "old-version"}

    def probe(command, **kwargs):
        assert command == argv
        assert kwargs["cwd"] == tmp_path
        output = version["value"]
        return subprocess.CompletedProcess(command, 0, "" if stderr else output, output if stderr else "")

    monkeypatch.setattr(cache.proc, "run", probe)
    runtime = cache.engine_runtime_version(engine_id, tmp_path, tmp_path)
    key = cache.CacheKey("payload", cache.with_runtime_digest("source", runtime), engine_id)
    cache.mark_clean(key, tmp_path / "cache")
    assert cache.is_cached(key, tmp_path / "cache")
    version["value"] = "new-version"
    runtime = cache.engine_runtime_version(engine_id, tmp_path, tmp_path)
    assert not cache.is_cached(cache.CacheKey("payload", cache.with_runtime_digest("source", runtime), engine_id),
                               tmp_path / "cache")


def test_python_interpreter_version_invalidates_marker(monkeypatch, tmp_path):
    runtime = cache.engine_runtime_version("pyrules", tmp_path, tmp_path)
    key = cache.CacheKey("payload", cache.with_runtime_digest("source", runtime), "pyrules")
    cache.mark_clean(key, tmp_path)
    monkeypatch.setattr(cache.sys, "version", "changed interpreter version")
    changed = cache.engine_runtime_version("pyrules", tmp_path, tmp_path)
    assert not cache.is_cached(cache.CacheKey("payload", cache.with_runtime_digest("source", changed), "pyrules"), tmp_path)


@pytest.mark.parametrize("origin,runtime", [("system", "24.1.0"), ("installed", "24.1.0"), ("store", "")])
def test_hermetic_eslint_salted_by_a_node_the_pins_do_not_cover(monkeypatch, tmp_path, origin, runtime):
    """System runtime upgrades must invalidate otherwise identical ESLint units."""
    monkeypatch.setattr(cache, "is_hermetic", lambda: True)
    monkeypatch.setattr(cache, "tool", lambda name: Tool(name, tmp_path / "node", "24.1.0", origin))
    assert cache.engine_runtime_version("tackbox-eslint", tmp_path, tmp_path) == runtime


@pytest.mark.parametrize("hermetic", [True, False])
@pytest.mark.parametrize("origin,runtime", [("installed", "1.9.0"), ("store", "")])
def test_opengrep_salted_only_when_installed(monkeypatch, tmp_path, hermetic, origin, runtime):
    monkeypatch.setattr(cache, "is_hermetic", lambda: hermetic)
    monkeypatch.setattr(cache, "tool", lambda name: Tool(name, tmp_path / "opengrep", "1.9.0", origin))
    assert cache.engine_runtime_version("erclint-opengrep", tmp_path, tmp_path) == runtime



@pytest.mark.parametrize("returncode,output", [(0, ""), (0, "?"), (1, "go1.27.0")])
def test_unknown_runtime_version_cannot_reuse_cache(monkeypatch, tmp_path, returncode, output):
    monkeypatch.setattr(cache.proc, "run", lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, returncode, output, "probe failure"))
    with pytest.raises(cache.EnginesStoreError, match="cannot determine toolchain version"):
        cache.required_tool_version(["go", "env", "GOVERSION"], tmp_path)


# -- is_cached / mark_clean


def test_is_cached_missing_returns_false(tmp_path):
    key = cache.CacheKey("e1", "d1", "eng")
    assert cache.is_cached(key, tmp_path) is False


def test_is_cached_hit_returns_true_and_touches_mtime(tmp_path):
    key = cache.CacheKey("e1", "d1", "eng")
    p = key.marker(tmp_path)
    p.parent.mkdir(parents=True)
    p.touch()
    old = p.stat().st_mtime
    # Backdate so touch is observable regardless of filesystem mtime resolution.
    os.utime(p, (old - 3600, old - 3600))
    assert cache.is_cached(key, tmp_path) is True
    assert p.stat().st_mtime > old - 3600


def test_is_cached_directory_at_marker_path_is_treated_as_miss(tmp_path):
    key = cache.CacheKey("e1", "d1", "eng")
    p = key.marker(tmp_path)
    p.mkdir(parents=True)
    assert cache.is_cached(key, tmp_path) is False


def test_mark_clean_creates_parent_and_marker(tmp_path):
    key = cache.CacheKey("e1", "d1", "eng")
    cache.mark_clean(key, tmp_path)
    assert key.marker(tmp_path).is_file()


def test_mark_clean_swallows_when_marker_path_is_directory(tmp_path):
    key = cache.CacheKey("e1", "d1", "eng")
    key.marker(tmp_path).mkdir(parents=True)
    cache.mark_clean(key, tmp_path)  # must not raise


def test_mark_clean_swallows_when_parent_is_file(tmp_path):
    key = cache.CacheKey("e1", "d1", "eng")
    parent = key.marker(tmp_path).parent
    parent.parent.mkdir(parents=True, exist_ok=True)
    parent.write_bytes(b"")  # file where we expected a directory
    cache.mark_clean(key, tmp_path)  # must not raise


# -- GC


def test_gc_stale_engines_removes_non_current_dirs(tmp_path):
    (tmp_path / "old-hash-1").mkdir()
    (tmp_path / "old-hash-2").mkdir()
    (tmp_path / "current-hash").mkdir()
    cache.gc_stale_engines("current-hash", tmp_path)
    assert (tmp_path / "current-hash").is_dir()
    assert not (tmp_path / "old-hash-1").exists()
    assert not (tmp_path / "old-hash-2").exists()


def test_gc_stale_engines_no_op_when_root_missing(tmp_path):
    missing = tmp_path / "not-there"
    cache.gc_stale_engines("x", missing)  # must not raise


def test_gc_stale_engines_ignores_stray_files(tmp_path):
    (tmp_path / "e1").mkdir()
    (tmp_path / "stray").write_bytes(b"junk")
    cache.gc_stale_engines("e1", tmp_path)
    assert (tmp_path / "stray").is_file()  # untouched
    assert (tmp_path / "e1").is_dir()


def test_gc_soft_cap_keeps_newest_and_drops_oldest(tmp_path):
    d = tmp_path / "eng-hash"
    d.mkdir()
    marks = []
    now = time.time()
    for i in range(6):
        p = d / f"mark{i}.eng"
        p.touch()
        os.utime(p, (now - (6 - i) * 100, now - (6 - i) * 100))
        marks.append(p)
    cache.gc_soft_cap("eng-hash", cap=3, root=tmp_path)
    remaining = sorted(p.name for p in d.iterdir())
    # marks 3,4,5 are newest by mtime; 0-2 are dropped
    assert remaining == ["mark3.eng", "mark4.eng", "mark5.eng"]


@pytest.mark.parametrize("source", [
    "markdown/src/main.rs", "markdown/Cargo.lock", "py/tackbox/sources.py", "py/tackbox/shelllint.py",
    "py/tackbox/pslint.py", "py/tackbox/psparse.py", "py/tackbox/psgrammar.py", "py/tackbox/filelint.py",
])
def test_dev_hash_follows_the_script_and_markdown_analyzers(tmp_path, source):
    path = tmp_path / source
    path.parent.mkdir(parents=True)
    path.write_text("old")
    before = cache.engines_hash_dev(tmp_path)
    path.write_text("new")
    assert cache.engines_hash_dev(tmp_path) != before


def test_gc_soft_cap_no_op_under_cap(tmp_path):
    d = tmp_path / "eng-hash"
    d.mkdir()
    (d / "a.eng").touch()
    (d / "b.eng").touch()
    cache.gc_soft_cap("eng-hash", cap=5, root=tmp_path)
    assert {p.name for p in d.iterdir()} == {"a.eng", "b.eng"}


def test_gc_soft_cap_no_op_when_dir_missing(tmp_path):
    cache.gc_soft_cap("nope", cap=5, root=tmp_path)  # must not raise


def test_gc_soft_cap_survives_files_vanishing_mid_scan(monkeypatch, tmp_path):
    d = tmp_path / "dev"
    d.mkdir()
    for i in range(3):
        (d / f"m{i}.eng").touch()
    victim = "m1.eng"
    real_stat = Path.stat
    calls = {"n": 0}

    def flaky_stat(self, **kwargs):
        # First stat (iterdir/is_file) sees the file; the sort-key stat
        # simulates a concurrent run unlinking it mid-scan.
        if self.name == victim:
            calls["n"] += 1
            if calls["n"] > 1:
                raise FileNotFoundError(victim)
        return real_stat(self, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    cache.gc_soft_cap("dev", cap=1, root=tmp_path)  # must not raise
    monkeypatch.undo()
    assert len([p for p in d.iterdir() if p.is_file()]) == 1


@pytest.mark.parametrize(("error", "warnings"), [
    (PermissionError(13, "Permission denied"), 1), (FileNotFoundError(2, "a concurrent run removed it"), 0),
])
def test_gc_that_cannot_list_the_cache_never_fails_the_run(monkeypatch, tmp_path, capsys, error, warnings):
    (tmp_path / "current").mkdir()

    def unlistable(_self):
        raise error

    monkeypatch.setattr(cache, "_warned", False)
    monkeypatch.setattr(Path, "iterdir", unlistable)
    cache.gc_stale_engines("current", tmp_path)
    cache.gc_soft_cap("current", cap=0, root=tmp_path)
    assert capsys.readouterr().err.count("cache unavailable: [Errno 13] Permission denied") == warnings


# -- File digest


def test_sha256_file_matches_hashlib(tmp_path):
    p = tmp_path / "x"
    p.write_bytes(b"hello world")
    assert cache.sha256_file(p) == hashlib.sha256(b"hello world").hexdigest()


# -- erclint package digest (needs `go` toolchain)

_GO_MOD_DIGEST = """module cachefixture

go 1.24
"""

_PKG_B_ADD2 = """package pkg_b

func Add(a, b int) int { return a + b }
"""

_PKG_B_ADD3 = """package pkg_b

func Add(a, b, c int) int { return a + b + c }
"""

_PKG_A_USES_B = """package pkg_a

import "cachefixture/pkg_b"

func Two() int { return pkg_b.Add(1, 1) }
"""

_PKG_A_USES_B_ADD3 = """package pkg_a

import "cachefixture/pkg_b"

func Two() int { return pkg_b.Add(1, 1, 1) }
"""

_PKG_C_UNRELATED = """package pkg_c

func Ping() int { return 42 }
"""


def _needs_go():
    # Conventions: no test skips - a missing toolchain is an environment
    # bug to fix, not a reason to silently shrink coverage.
    if shutil.which("go") is None:
        pytest.fail("go toolchain not installed; install it, do not skip")


def _init_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)


def _make_go_repo(root: Path) -> None:
    (root / "go.mod").write_text(_GO_MOD_DIGEST)
    (root / "pkg_b").mkdir()
    (root / "pkg_b" / "b.go").write_text(_PKG_B_ADD2)
    (root / "pkg_a").mkdir()
    (root / "pkg_a" / "a.go").write_text(_PKG_A_USES_B)
    (root / "pkg_c").mkdir()
    (root / "pkg_c" / "c.go").write_text(_PKG_C_UNRELATED)
    _init_repo(root)


def test_erclint_digest_deterministic(tmp_path):
    _needs_go()
    _make_go_repo(tmp_path)
    d1 = cache.erclint_package_digests(tmp_path, ["pkg_a", "pkg_b"], "")
    d2 = cache.erclint_package_digests(tmp_path, ["pkg_a", "pkg_b"], "")
    assert d1 == d2
    assert set(d1) == {"pkg_a", "pkg_b"}


def test_erclint_digest_changes_when_own_files_change(tmp_path):
    _needs_go()
    _make_go_repo(tmp_path)
    before = cache.erclint_package_digests(tmp_path, ["pkg_b"], "")["pkg_b"]
    (tmp_path / "pkg_b" / "b.go").write_text(_PKG_B_ADD2 + "\n// tail\n")
    after = cache.erclint_package_digests(tmp_path, ["pkg_b"], "")["pkg_b"]
    assert before != after


def test_erclint_digest_changes_with_excluded_signature_twin(tmp_path):
    _needs_go()
    _make_go_repo(tmp_path)
    before = cache.erclint_package_digests(tmp_path, ["pkg_b"], "")["pkg_b"]
    twin = tmp_path / "pkg_b" / "alternate.go"
    twin.write_text("//go:build tackbox_alternate\n\npackage pkg_b\nfunc Add(a, b int) int { return a + b }\n")
    after = cache.erclint_package_digests(tmp_path, ["pkg_b"], "")["pkg_b"]
    assert before != after


def test_erclint_digest_of_dependent_changes_when_dep_changes(tmp_path):
    """Plan acceptance: signature change in B invalidates A (which imports B)."""
    _needs_go()
    _make_go_repo(tmp_path)
    before = cache.erclint_package_digests(tmp_path, ["pkg_a", "pkg_b"], "")
    (tmp_path / "pkg_b" / "b.go").write_text(_PKG_B_ADD3)
    (tmp_path / "pkg_a" / "a.go").write_text(_PKG_A_USES_B_ADD3)
    after = cache.erclint_package_digests(tmp_path, ["pkg_a", "pkg_b"], "")
    assert before["pkg_b"] != after["pkg_b"]
    assert before["pkg_a"] != after["pkg_a"], (
        "pkg_a depends on pkg_b - a signature change in B must invalidate A's digest"
    )


def test_erclint_digest_of_dependent_stable_when_unrelated_pkg_changes(tmp_path):
    _needs_go()
    _make_go_repo(tmp_path)
    before = cache.erclint_package_digests(tmp_path, ["pkg_a"], "")["pkg_a"]
    (tmp_path / "pkg_c" / "c.go").write_text(_PKG_C_UNRELATED + "\n// unrelated\n")
    after = cache.erclint_package_digests(tmp_path, ["pkg_a"], "")["pkg_a"]
    assert before == after, "unrelated pkg change must not touch pkg_a's digest"


def test_erclint_digest_follows_the_files_that_go_selects(tmp_path, monkeypatch):
    _needs_go()
    _make_go_repo(tmp_path)
    (tmp_path / "pkg_b" / "fast.go").write_text("//go:build amd64.v2\n\npackage pkg_b\n")
    monkeypatch.setenv("GOARCH", "amd64")
    digests = []
    for level in ("v1", "v2", "v1"):
        monkeypatch.setenv("GOAMD64", level)
        digests.append(cache.erclint_package_digests(tmp_path, ["pkg_a", "pkg_b", "pkg_c"], ""))
    low, high, low_again = digests
    assert low == low_again
    assert {package for package in low if low[package] != high[package]} == {"pkg_a", "pkg_b"}


def test_erclint_digest_covers_what_only_a_test_imports(tmp_path):
    _needs_go()
    _make_go_repo(tmp_path)
    (tmp_path / "pkg_c" / "c_test.go").write_text('package pkg_c\n\nimport _ "cachefixture/pkg_b"\n')
    before = cache.erclint_package_digests(tmp_path, ["pkg_c"], "")["pkg_c"]
    (tmp_path / "pkg_b" / "b.go").write_text(_PKG_B_ADD3)
    assert cache.erclint_package_digests(tmp_path, ["pkg_c"], "")["pkg_c"] != before


def test_a_broken_test_import_does_not_cost_the_module_its_digests(tmp_path):
    _needs_go()
    _make_go_repo(tmp_path)
    before = cache.erclint_package_digests(tmp_path, ["pkg_a", "pkg_c"], "")
    (tmp_path / "pkg_c" / "c_test.go").write_text('package pkg_c\n\nimport _ "cachefixture/absent"\n')
    after = cache.erclint_package_digests(tmp_path, ["pkg_a", "pkg_c"], "")
    assert after["pkg_a"] == before["pkg_a"] and after["pkg_c"] != before["pkg_c"]


def test_erclint_digest_covers_a_locally_replaced_module(tmp_path):
    _needs_go()
    _make_go_repo(tmp_path)
    (tmp_path / "go.mod").write_text(_GO_MOD_DIGEST + "\nrequire lib v0.0.0\n\nreplace lib => ./lib\n")
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "go.mod").write_text("module lib\n\ngo 1.24\n")
    (tmp_path / "lib" / "lib.go").write_text("package lib\n\nfunc Do() int { return 1 }\n")
    (tmp_path / "pkg_a" / "lib.go").write_text('package pkg_a\n\nimport _ "lib"\n')
    before = cache.erclint_package_digests(tmp_path, ["pkg_a", "pkg_b"], "")
    (tmp_path / "lib" / "lib.go").write_text('package lib\n\nfunc Do() string { return "" }\n')
    after = cache.erclint_package_digests(tmp_path, ["pkg_a", "pkg_b"], "")
    assert before["pkg_a"] != after["pkg_a"] and before["pkg_b"] == after["pkg_b"]


def test_erclint_digest_changes_when_go_mod_changes(tmp_path):
    _needs_go()
    _make_go_repo(tmp_path)
    before = cache.erclint_package_digests(tmp_path, ["pkg_a"], "")["pkg_a"]
    (tmp_path / "go.mod").write_text(_GO_MOD_DIGEST + "\n// tail\n")
    after = cache.erclint_package_digests(tmp_path, ["pkg_a"], "")["pkg_a"]
    assert before != after


# -- nested / multi-module repos

_GOMOD_NESTED = """module cachenested

go 1.24
"""

_GOMOD_OTHER = """module cacheother

go 1.24
"""

_PKG_C_OTHER = """package pkg_c

func Pong() int { return 7 }
"""


def _make_nested_go_repo(root: Path) -> None:
    """Two Go modules in subdirs, no go.mod at the repo root."""
    (root / "gomod").mkdir()
    (root / "gomod" / "go.mod").write_text(_GOMOD_NESTED)
    (root / "gomod" / "pkg_b").mkdir()
    (root / "gomod" / "pkg_b" / "b.go").write_text(_PKG_B_ADD2)
    (root / "gomod" / "pkg_a").mkdir()
    (root / "gomod" / "pkg_a" / "a.go").write_text(
        _PKG_A_USES_B.replace("cachefixture", "cachenested")
    )
    (root / "other").mkdir()
    (root / "other" / "go.mod").write_text(_GOMOD_OTHER)
    (root / "other" / "pkg_c").mkdir()
    (root / "other" / "pkg_c" / "c.go").write_text(_PKG_C_OTHER)
    _init_repo(root)


def test_erclint_digest_nested_modules_all_packages_digested(tmp_path):
    _needs_go()
    _make_nested_go_repo(tmp_path)
    digests = cache.erclint_package_digests(
        tmp_path, ["gomod/pkg_a", "gomod/pkg_b", "other/pkg_c"], ""
    )
    assert set(digests) == {"gomod/pkg_a", "gomod/pkg_b", "other/pkg_c"}


def test_erclint_digest_does_not_cross_module_boundary(tmp_path):
    _needs_go()
    _make_nested_go_repo(tmp_path)
    args = ["gomod/pkg_a", "gomod/pkg_b", "other/pkg_c"]
    before = cache.erclint_package_digests(tmp_path, args, "")
    (tmp_path / "other" / "pkg_c" / "c.go").write_text(
        _PKG_C_OTHER + "\n// tail\n"
    )
    after = cache.erclint_package_digests(tmp_path, args, "")
    assert before["other/pkg_c"] != after["other/pkg_c"]
    assert before["gomod/pkg_a"] == after["gomod/pkg_a"]
    assert before["gomod/pkg_b"] == after["gomod/pkg_b"]


def test_erclint_digest_module_go_mod_scoped_to_its_module(tmp_path):
    _needs_go()
    _make_nested_go_repo(tmp_path)
    args = ["gomod/pkg_a", "other/pkg_c"]
    before = cache.erclint_package_digests(tmp_path, args, "")
    (tmp_path / "gomod" / "go.mod").write_text(_GOMOD_NESTED + "\n// tail\n")
    after = cache.erclint_package_digests(tmp_path, args, "")
    assert before["gomod/pkg_a"] != after["gomod/pkg_a"]
    assert before["other/pkg_c"] == after["other/pkg_c"]


def test_erclint_import_paths_nested_modules(tmp_path):
    _needs_go()
    _make_nested_go_repo(tmp_path)
    ips = cache.erclint_import_paths(
        tmp_path, ["gomod/pkg_a", "other/pkg_c"]
    )
    assert ips == {
        "gomod/pkg_a": "cachenested/pkg_a",
        "other/pkg_c": "cacheother/pkg_c",
    }


def test_erclint_digest_broken_go_mod_raises_clean_error(tmp_path):
    _needs_go()
    _make_nested_go_repo(tmp_path)
    (tmp_path / "gomod" / "go.mod").write_text("garbage directive\n")
    with pytest.raises(cache.GoListError) as exc:
        cache.erclint_package_digests(tmp_path, ["gomod/pkg_a"], "")
    assert "gomod" in str(exc.value)


# -- A1: policy digest + non-Go path/policy folding + _test.go inclusion

_PKG_WITH_TEST_SRC = """package pkg_a

func Add(a, b int) int { return a + b }
"""

_PKG_WITH_TEST_CLEAN = """package pkg_a

import "testing"

func TestAdd(t *testing.T) {
\tif Add(1, 1) != 2 {
\t\tt.Fatal("bad sum")
\t}
}
"""


def _make_go_repo_with_test(root: Path) -> None:
    (root / "go.mod").write_text(_GO_MOD_DIGEST)
    (root / "pkg_a").mkdir()
    (root / "pkg_a" / "a.go").write_text(_PKG_WITH_TEST_SRC)
    (root / "pkg_a" / "a_test.go").write_text(_PKG_WITH_TEST_CLEAN)
    _init_repo(root)


def test_erclint_digest_changes_when_test_go_changes(tmp_path):
    """ERC008/skiptest runs on _test.go, so a _test.go edit must move the package
    digest (TestGoFiles are in the analyzed set)."""
    _needs_go()
    _make_go_repo_with_test(tmp_path)
    before = cache.erclint_package_digests(tmp_path, ["pkg_a"], "")["pkg_a"]
    (tmp_path / "pkg_a" / "a_test.go").write_text(
        _PKG_WITH_TEST_CLEAN + "\n// tail\n"
    )
    after = cache.erclint_package_digests(tmp_path, ["pkg_a"], "")["pkg_a"]
    assert before != after, "a _test.go edit must invalidate the package digest"


def test_non_go_unit_digest_differs_by_path():
    sha, policy = "deadbeef", cache.policy_digest(Path(), ())
    assert cache.non_go_unit_digest(
        "src/app.py", sha, policy
    ) != cache.non_go_unit_digest("tests/app.py", sha, policy), (
        "identical content at two paths must digest apart"
    )


def test_non_go_unit_digest_stable_for_same_inputs():
    assert cache.non_go_unit_digest("a.py", "s", "p") == cache.non_go_unit_digest(
        "a.py", "s", "p"
    )


def test_policy_digest_stable_with_no_pairs():
    d = cache.policy_digest(Path(), ())
    assert d == cache.policy_digest(Path(), ())
    assert isinstance(d, str) and len(d) == 64


def test_policy_digest_ignores_reason_text(tmp_path):
    """reporters.pairs drops the reason, so a reason-only .tackbox/reporters edit
    yields the same policy digest and never churns the cache."""
    (tmp_path / "rep.py").write_text("def f(): ...\n")
    a = reporters.pairs(reporters.parse("rep.py#f: original reason text\n"))
    b = reporters.pairs(reporters.parse("rep.py#f: reworded reason entirely\n"))
    assert cache.policy_digest(tmp_path, a) == cache.policy_digest(tmp_path, b)


def test_policy_digest_follows_the_module_of_a_go_reporter(tmp_path):
    _needs_go()
    _make_nested_go_repo(tmp_path)
    declared = (("other/pkg_c/c.go", "Pong", "capture"),)
    before = cache.policy_digest(tmp_path, declared)
    (tmp_path / "other" / "go.mod").write_text("module renamed\n\ngo 1.24\n")
    assert cache.policy_digest(tmp_path, declared) != before
    (tmp_path / "other" / "go.mod").write_text("garbage directive\n")
    with pytest.raises(cache.GoListError, match="go list failed in other"):
        cache.policy_digest(tmp_path, declared)


def test_policy_change_moves_non_go_digest(tmp_path):
    (tmp_path / "a.py").write_text("def f(): ...\n")
    p0 = cache.policy_digest(tmp_path, ())
    p1 = cache.policy_digest(tmp_path, (("a.py", "f", "capture"),))
    assert cache.non_go_unit_digest("a.py", "s", p0) != cache.non_go_unit_digest(
        "a.py", "s", p1
    )


def test_policy_change_moves_erclint_digest(tmp_path):
    _needs_go()
    _make_go_repo_with_test(tmp_path)
    p0 = cache.policy_digest(tmp_path, ())
    p1 = cache.policy_digest(tmp_path, (("pkg_a/a.go", "Add", "capture"),))
    d0 = cache.erclint_package_digests(tmp_path, ["pkg_a"], p0)["pkg_a"]
    d1 = cache.erclint_package_digests(tmp_path, ["pkg_a"], p1)["pkg_a"]
    assert d0 != d1, "a reporter-policy change must invalidate the package digest"
