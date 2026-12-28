"""Unit tests for engine dispatch and helpers.

End-to-end wiring (subprocess run against real binaries + fixture repo)
lives in test_cli_fixture.py; here the tests are pure logic on the
public surface of tackbox.engines.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from _upstream import fake_tool, serve, sha256

import tackbox.engines as engines
from tackbox import sources, store
from tackbox.engines import (
    DEV_ENGINES,
    HERMETIC_ENGINES,
    EngineSpec,
    normalize_exit_code,
    parse_erclint_findings,
)

REPO = Path(__file__).resolve().parents[2]


def _spec(id_: str, exts, package_mode=False) -> EngineSpec:
    return EngineSpec(
        id=id_,
        extensions=frozenset(exts),
        build_argv=lambda repo, root, args: [id_, *args],
        package_mode=package_mode,
    )


# -- normalize_exit_code ---------------------------------------------------


def test_normalize_zero_stays_zero():
    assert normalize_exit_code(0) == 0


def test_normalize_positive_passthrough():
    assert normalize_exit_code(1) == 1
    assert normalize_exit_code(2) == 2


def test_normalize_signal_maps_to_128_plus_sig():
    # Python subprocess returns `-signal` for signal-terminated children.
    assert normalize_exit_code(-9) == 137
    assert normalize_exit_code(-15) == 143


# -- dispatch --------------------------------------------------------------


def dispatch(files: list[str], specs: list[EngineSpec], root: Path = REPO):
    failed: list[engines.EngineResult] = []
    plan = engines.dispatch(files, specs, root, failed)
    assert failed == []
    return plan


def test_dispatch_routes_scripts_by_their_first_line(tmp_path):
    for name, first in {"deploy": "#!/bin/bash", "strict.sh": "#!/bin/sh", "tool": "#!/usr/bin/env python3",
                        "admin": "#!/usr/bin/env pwsh", "setup.PS1": "", "NOTES": "plain text"}.items():
        (tmp_path / name).write_text(first + "\n")
    names = sorted(path.name for path in tmp_path.iterdir())
    for registry in (DEV_ENGINES, HERMETIC_ENGINES):
        plan = {spec.id: args for spec, args in dispatch(names, registry, tmp_path)}
        assert plan == {"shelllint": ["deploy", "strict.sh"], "pslint": ["admin", "setup.PS1"]}


def test_a_file_whose_language_cannot_be_read_fails_alone(tmp_path, monkeypatch):
    read = sources.file_language

    def locked(root, rel):
        if rel == "locked":
            raise PermissionError(13, "Permission denied", str(root / rel))
        return read(root, rel)

    monkeypatch.setattr(sources, "file_language", locked)
    failed: list[engines.EngineResult] = []
    plan = engines.dispatch(["a.sh", "b.py", "locked"], DEV_ENGINES, tmp_path, failed)
    assert {args[0] for _spec, args in plan} == {"a.sh", "b.py"}
    [failure] = failed
    assert failure.exit_code == 2 and "Permission denied" in failure.stderr
    assert failure.runs()[0].scope == "locked"


def test_dispatch_by_extension_only_matching_engines_run():
    js = _spec("js", [".js"])
    md = _spec("md", [".md"])
    plan = dispatch(["a.md"], [js, md])
    assert [(spec.id, args) for spec, args in plan] == [("md", ["a.md"])]


def test_dispatch_multiple_engines_can_share_files():
    a = _spec("a", [".go"])
    b = _spec("b", [".go"])
    plan = dispatch(["x.go"], [a, b])
    assert [spec.id for spec, _ in plan] == ["a", "b"]
    assert all(args == ["x.go"] for _, args in plan)


def test_dispatch_preserves_engine_order():
    a = _spec("erclint", [".go"], package_mode=True)
    b = _spec("erclint-opengrep", [".go"])
    c = _spec("tackbox-eslint", [".js"])
    plan = dispatch(["pkg/a.go", "src/b.js"], [a, b, c])
    assert [spec.id for spec, _ in plan] == [
        "erclint",
        "erclint-opengrep",
        "tackbox-eslint",
    ]


def test_dispatch_package_mode_collapses_go_files_to_dirs():
    spec = _spec("erclint", [".go"], package_mode=True)
    plan = dispatch(["pkg/a.go", "pkg/b.go", "other/c.go"], [spec])
    assert [(s.id, args) for s, args in plan] == [
        ("erclint", ["other", "pkg"]),
    ]


def test_dispatch_no_matching_files_drops_engine():
    spec = _spec("md", [".md"])
    assert dispatch(["a.go", "b.js"], [spec]) == []


def test_dispatch_extension_matches_last_dot_only():
    spec = _spec("js", [".js"])
    # a.min.js still matches; a.js.bak does not.
    plan = dispatch(["a.min.js", "a.js.bak"], [spec])
    assert [(s.id, args) for s, args in plan] == [("js", ["a.min.js"])]


def test_dispatch_files_without_extension_ignored():
    spec = _spec("md", [".md"])
    assert dispatch(["Makefile", "README"], [spec]) == []


def test_dispatch_path_filter_drops_matching_files():
    # Simulate a Go-testdata filter for a Go-only engine.
    spec = EngineSpec(
        id="go",
        extensions=frozenset([".go"]),
        build_argv=lambda repo, root, args: ["go", *args],
        path_filter=lambda p: "testdata" not in p.split("/"),
    )
    plan = dispatch(
        ["pkg/a.go", "pkg/testdata/src/b.go"], [spec]
    )
    assert plan == [(spec, ["pkg/a.go"])]


def test_dispatch_dev_engines_erclint_skips_go_testdata():
    erclint = next(e for e in DEV_ENGINES if e.id == "erclint")
    plan = dispatch(
        [
            "go/pkg/real.go",
            "go/analyzers/errcheck/testdata/src/errcheck/bad.go",
        ],
        [erclint],
    )
    # `testdata/src/...` path is filtered; only the real package remains.
    assert plan == [(erclint, ["go/pkg"])]


def test_dispatch_dev_engines_opengrep_go_only_and_skips_go_testdata():
    opengrep = next(e for e in DEV_ENGINES if e.id == "erclint-opengrep")
    plan = dispatch(
        [
            "src/app.go",
            "src/testdata/case.go",
            "src/testdata/case.py",
        ],
        [opengrep],
    )
    # opengrep is Go-only (exceptions-go); the .py file is not eligible, and the
    # Go testdata file is dropped by the path filter.
    assert plan == [(opengrep, ["src/app.go"])]


# -- parse_erclint_findings ------------------------------------------------


def test_parse_erclint_findings_empty_string():
    assert parse_erclint_findings("") == []


def test_parse_erclint_findings_empty_object():
    assert parse_erclint_findings("{}") == []


def test_parse_erclint_findings_single_finding():
    payload = """
    {
        "fixture/pkga": {
            "errcheck": [
                {"posn": "pkga/a.go:7:2", "end": "pkga/a.go:7:2", "message": "ERC001: ..."}
            ]
        }
    }
    """
    findings = parse_erclint_findings(payload)
    assert findings == [
        {
            "pkg": "fixture/pkga",
            "analyzer": "errcheck",
            "posn": "pkga/a.go:7:2",
            "end": "pkga/a.go:7:2",
            "message": "ERC001: ...",
        }
    ]


def test_parse_erclint_findings_multiple_packages_and_analyzers():
    payload = """
    {
        "pkga": {
            "errcheck": [{"posn": "a", "end": "a", "message": "m1"}],
            "returnnil": [{"posn": "b", "end": "b", "message": "m2"}]
        },
        "pkgb": {
            "errcheck": [{"posn": "c", "end": "c", "message": "m3"}]
        }
    }
    """
    findings = parse_erclint_findings(payload)
    assert {(f["pkg"], f["analyzer"], f["message"]) for f in findings} == {
        ("pkga", "errcheck", "m1"),
        ("pkga", "returnnil", "m2"),
        ("pkgb", "errcheck", "m3"),
    }


def test_parse_erclint_findings_analyzer_error_bubbles():
    payload = '{"pkga": {"errcheck": {"error": "boom"}}}'
    with pytest.raises(ValueError):
        parse_erclint_findings(payload)


def test_parse_erclint_findings_parses_javalint_json():
    """Regression: javalint emits erclint-shaped JSON (JsonWriter) so the CLI
    parses both engines through the one parse_erclint_findings path. The outer
    key is the repo-relative file, the inner key the JVNNN rule id."""
    # Verbatim JsonWriter shape (pretty-printed, file key = path as passed).
    payload = (
        "{\n"
        '  "java/Foo.java": {\n'
        '    "JV001": [\n'
        '      {"posn": "java/Foo.java:2:40", "end": "java/Foo.java:2:40", "message": "JV001: ..."}\n'
        "    ],\n"
        '    "JV002": [\n'
        '      {"posn": "java/Foo.java:3:67", "end": "java/Foo.java:3:67", "message": "JV002: ..."}\n'
        "    ]\n"
        "  }\n"
        "}\n"
    )
    findings = parse_erclint_findings(payload)
    assert {(f["pkg"], f["analyzer"], f["posn"]) for f in findings} == {
        ("java/Foo.java", "JV001", "java/Foo.java:2:40"),
        ("java/Foo.java", "JV002", "java/Foo.java:3:67"),
    }


# -- DEV_ENGINES registry (shape checks, not behavior) --------------------


def test_dev_engines_registry_order_locked():
    assert [e.id for e in DEV_ENGINES] == [
        "erclint",
        "erclint-opengrep",
        "tackbox-jscpd",
        "javalint",
        "tackbox-eslint",
        "tackbox-mdlint",
        "pyrules",
        "rustlint",
        "pslint",
        "shelllint",
    ]


def test_dev_engines_erclint_is_package_mode():
    erclint = next(e for e in DEV_ENGINES if e.id == "erclint")
    assert erclint.package_mode is True
    # Other engines run per-file.
    for e in DEV_ENGINES:
        if e.id != "erclint":
            assert e.package_mode is False


def test_dev_engines_opengrep_is_go_only():
    # ERC006 fingerprint moved off opengrep into each language's own
    # origin-aware engine (erclint/pyrules/eslint); the only opengrep rule left
    # is exceptions-go, so opengrep now scans Go and nothing else.
    og = next(e for e in DEV_ENGINES if e.id == "erclint-opengrep")
    assert ".go" in og.extensions
    assert ".py" not in og.extensions
    assert ".js" not in og.extensions
    assert ".ts" not in og.extensions
    assert ".java" not in og.extensions
    assert ".svelte" not in og.extensions


def test_dispatch_dev_engines_routes_java_to_javalint():
    # Java goes to javalint (not opengrep) and to tackbox-jscpd (duplication
    # spans every language); dispatch order follows the registry.
    javalint = next(e for e in DEV_ENGINES if e.id == "javalint")
    jscpd = next(e for e in DEV_ENGINES if e.id == "tackbox-jscpd")
    plan = dispatch(["src/Main.java"], DEV_ENGINES)
    assert plan == [(jscpd, ["src/Main.java"]), (javalint, ["src/Main.java"])]


def test_dev_engines_javalint_extension_is_only_java():
    jl = next(e for e in DEV_ENGINES if e.id == "javalint")
    assert jl.extensions == frozenset([".java"])
    assert jl.package_mode is False


def test_hermetic_javalint_argv_uses_system_java_and_argfile(tmp_path):
    jl = next(e for e in engines.HERMETIC_ENGINES if e.id == "javalint")
    argv = jl.build_argv(
        Path("/repo"), Path("/tb"), ["a.java"],
        (("Rep.java", "Rep.report", "capture"),), tmp_path,
    )
    # System java (like go); the whole -jar invocation + file list rides a JDK
    # @argfile, so no positional args hit the spawn boundary. The argfile body
    # (thin jar, reporter passthrough) is pinned in test_engines_listfile.py.
    assert argv[0] == "java" and argv[1].startswith("@")
    assert "a.java" not in argv


def _assert_erclint_splits_usage_flag(spec, paths_dir):
    argv = spec.build_argv(
        Path("/repo"),
        Path("/tb"),
        ["pkg"],
        (("rep.go", "myReport", "capture"), ("cli.go", "usage", "usage")),
        paths_dir,
    )
    assert f"--reporters={Path('/repo') / 'rep.go'}#myReport" in argv
    assert f"--usage-sinks={Path('/repo') / 'cli.go'}#usage" in argv


def test_dev_erclint_argv_splits_capture_and_usage_flags(monkeypatch, tmp_path):
    monkeypatch.setattr(
        engines, "_built_go_binary", lambda root, name: Path("/tb/bin") / name
    )
    _assert_erclint_splits_usage_flag(
        next(e for e in DEV_ENGINES if e.id == "erclint"), tmp_path
    )


def test_hermetic_erclint_argv_splits_capture_and_usage_flags(tmp_path):
    _assert_erclint_splits_usage_flag(
        next(e for e in engines.HERMETIC_ENGINES if e.id == "erclint"), tmp_path
    )


def test_eslint_argv_drops_usage_declarations(tmp_path):
    es = next(e for e in DEV_ENGINES if e.id == "tackbox-eslint")
    argv = es.build_argv(
        Path("/repo"),
        Path("/tb"),
        ["a.js"],
        (("rep.js", "myReport", "capture"), ("cli.js", "usage", "usage")),
        tmp_path,
    )
    assert "--reporters=rep.js#myReport" in argv
    assert not any("cli.js" in a for a in argv)


def test_dev_engines_eslint_covers_ts_and_svelte():
    es = next(e for e in DEV_ENGINES if e.id == "tackbox-eslint")
    assert {".js", ".ts", ".svelte"} <= es.extensions


def test_dev_engines_mdlint_extension_is_only_md():
    md = next(e for e in DEV_ENGINES if e.id == "tackbox-mdlint")
    assert md.extensions == frozenset([".md"])


def test_mdlint_is_non_cacheable_and_wants_link_targets():
    # Cross-file link rule (D018): a per-file digest cannot express the target
    # dependency, so mdlint always re-runs (jscpd precedent) and receives the
    # whole-tree inventory. Both registries must agree.
    for registry in (DEV_ENGINES, HERMETIC_ENGINES):
        md = next(e for e in registry if e.id == "tackbox-mdlint")
        assert md.cacheable is False
        assert md.wants_link_targets is True


# -- dev builds ------------------------------------------------------------


def test_engines_that_share_a_binary_build_it_once(tmp_path, monkeypatch):
    builds = []
    together = threading.Barrier(2)

    def build(argv, **_kwargs):
        builds.append(argv)
        time.sleep(0.05)

    def request(_index):
        together.wait()
        return engines._built_go_binary(tmp_path, "erclint")

    monkeypatch.setattr(engines.subprocess, "run", build)
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(request, range(2))
    assert first == second and len(builds) == 1
    engines._built_go_binary(tmp_path, "tackbox-jscpd")
    assert len(builds) == 2


def test_a_failed_build_is_not_taken_for_a_built_binary(tmp_path, monkeypatch):
    def fail(argv, **_kwargs):
        raise engines.subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(engines.subprocess, "run", fail)
    for _attempt in range(2):
        with pytest.raises(engines.subprocess.CalledProcessError):
            engines._built_go_binary(tmp_path, "erclint")


# -- tool resolution: store, system node, opt-in -----------------------------


def test_android_host_resolves_its_platform_key(monkeypatch):
    monkeypatch.setattr(store.sys, "platform", "android")
    monkeypatch.setattr(store.platform, "machine", lambda: "aarch64")
    assert store.platform_key() == "android-aarch64"


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """A fresh store, a PATH of only a fakes dir, and no opt-in."""
    monkeypatch.setenv(store.STORE_ENV, str(tmp_path / "store"))
    monkeypatch.setenv("PATH", str(tmp_path / "fakes"))
    monkeypatch.delenv(engines.USE_INSTALLED_ENV, raising=False)
    return tmp_path


def _pins(monkeypatch, pins: dict) -> None:
    monkeypatch.setattr(engines, "tool_pins", lambda: pins)


def test_without_the_opt_in_a_pinned_tool_comes_from_the_store_not_path(isolated, monkeypatch):
    log = isolated / "ran.log"
    fake_tool(isolated / "fakes", "opengrep", "2.2.0", log)
    data = b"pinned opengrep\n"
    with serve({"opengrep": data}) as upstream:
        _pins(monkeypatch, {"opengrep": {"version": "2.2.0", "source_url": upstream.url("opengrep"),
                                         "archive_sha256": sha256(data), "bin_name": "opengrep"}})
        tool = engines.tool("opengrep")
    assert tool.origin == "store"
    assert tool.path.read_bytes() == data
    assert tool.path.is_relative_to(isolated / "store")
    assert not log.exists()


@pytest.mark.parametrize("version,origin", [("v24.1.0", "system"), ("v22.17.1", "store"), ("v18.20.0", "store")])
def test_a_system_node_is_used_only_when_it_fits(isolated, monkeypatch, version, origin):
    fake_tool(isolated / "fakes", "node", version, isolated / "ran.log")
    data = b"node-v9 tree"
    archive = _node_archive(data)
    with serve({"node.tar.gz": archive}) as upstream:
        _pins(monkeypatch, {"node": {"version": "22.24.0", "source_url": upstream.url("node.tar.gz"),
                                     "archive_sha256": sha256(archive), "archive_root": "node-v9",
                                     "bin_name": "bin/node", "npm_cli": "lib/npm-cli.js"}})
        node = engines.tool("node")
    assert node.origin == origin
    assert node.version == (version[1:] if origin == "system" else "22.24.0")
    if origin == "store":
        assert node.path.read_bytes() == data


def _node_archive(node: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, body in (("node-v9/bin/node", node), ("node-v9/lib/npm-cli.js", b"npm")):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(body), 0o755
            tf.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def test_a_platform_without_a_node_build_names_the_system_remedy(isolated, monkeypatch):
    fake_tool(isolated / "fakes", "node", "v18.20.0", isolated / "ran.log")
    _pins(monkeypatch, {})
    with pytest.raises(engines.EnginesStoreError, match=r"\^22.18.0 \|\| >=24.0.0.*pkg install nodejs-lts"):
        engines.tool("node")


@pytest.mark.parametrize("installed,note", [("2.2.0", "matches the pin"), ("1.9.0", "differs from the pinned 2.2.0")])
def test_the_opt_in_runs_the_path_tool_and_reports_its_version(isolated, monkeypatch, capsys, installed, note):
    monkeypatch.setenv(engines.USE_INSTALLED_ENV, "1")
    exe = fake_tool(isolated / "fakes", "opengrep", installed, isolated / "ran.log")
    _pins(monkeypatch, {"opengrep": {"version": "2.2.0", "source_url": "http://127.0.0.1:9/never",
                                     "archive_sha256": "0" * 64, "bin_name": "opengrep"}})
    tool = engines.tool("opengrep")
    assert (tool.origin, tool.version) == ("installed", installed)
    assert (isolated / "ran.log").read_text().split() == ["opengrep", "--version"]
    assert os.path.samefile(tool.path, exe)
    assert capsys.readouterr().err == f"tackbox: TACKBOX_USE_INSTALLED: opengrep {installed} at {tool.path} {note}\n"
    assert not (isolated / "store").exists()


def test_the_opt_in_without_the_tool_on_path_says_so(isolated, monkeypatch):
    monkeypatch.setenv(engines.USE_INSTALLED_ENV, "1")
    _pins(monkeypatch, {"jscpd": {"version": "5.4.4"}})
    with pytest.raises(engines.EnginesStoreError, match="jscpd is not on PATH"):
        engines.tool("jscpd")


@pytest.mark.parametrize("value", ["yes", "true", "2"])
def test_the_opt_in_accepts_only_1(isolated, monkeypatch, value):
    monkeypatch.setenv(engines.USE_INSTALLED_ENV, value)
    with pytest.raises(engines.EnginesStoreError, match="must be 1 or unset"):
        engines.use_installed()


def test_ast_grep_comes_from_beside_the_interpreter_never_from_path(isolated, monkeypatch):
    log = isolated / "ran.log"
    fake_tool(isolated / "fakes", "ast-grep", f"ast-grep {engines.AST_GREP_VERSION}", log)
    venv = isolated / "venv" / "bin"
    venv.mkdir(parents=True)
    beside = venv / engines.exe_name("ast-grep")
    beside.write_bytes(b"")
    monkeypatch.setattr(engines.sys, "executable", str(venv / "python"))
    assert engines.tool("ast-grep").path == beside
    beside.unlink()
    monkeypatch.setattr(engines, "_tools", {})
    _pins(monkeypatch, {})
    with pytest.raises(engines.EnginesStoreError, match="reinstall tackbox"):
        engines.tool("ast-grep")
    assert not log.exists()


def test_the_opt_in_runs_an_installed_ast_grep_past_the_dependency_first_on_path(isolated, monkeypatch, capsys):
    """uvx puts tackbox's environment, which holds the ast-grep-cli dependency, first on PATH."""
    monkeypatch.setenv(engines.USE_INSTALLED_ENV, "1")
    own_bin = isolated / "tool-env" / "bin"
    fake_tool(own_bin, "ast-grep", f"ast-grep {engines.AST_GREP_VERSION}", isolated / "dependency.log")
    installed = fake_tool(isolated / "fakes", "ast-grep", "ast-grep 0.51.3", isolated / "ran.log")
    monkeypatch.setattr(engines.sys, "executable", str(own_bin / "python"))
    monkeypatch.setenv("PATH", os.pathsep.join([str(own_bin), str(isolated / "fakes")]))
    _pins(monkeypatch, {})
    tool = engines.tool("ast-grep")
    assert (tool.origin, tool.version) == ("installed", "0.51.3")
    assert tool.path.samefile(installed)
    assert capsys.readouterr().err == (f"tackbox: TACKBOX_USE_INSTALLED: ast-grep 0.51.3 at {tool.path} "
                                       f"differs from the pinned {engines.AST_GREP_VERSION}\n")
    installed.unlink()
    monkeypatch.setattr(engines, "_tools", {})
    with pytest.raises(engines.EnginesStoreError,
                       match=re.escape(f"ast-grep is not on PATH outside tackbox's environment {own_bin}")):
        engines.tool("ast-grep")
    assert not (isolated / "dependency.log").exists()


def test_on_android_the_opt_in_takes_an_ast_grep_beside_the_interpreter(isolated, monkeypatch):
    """Android has no ast-grep-cli dependency, so an ast-grep beside a system Python is the user's."""
    monkeypatch.setenv(engines.USE_INSTALLED_ENV, "1")
    beside = fake_tool(isolated / "fakes", "ast-grep", "ast-grep 0.51.3", isolated / "ran.log")
    monkeypatch.setattr(engines.sys, "executable", str(isolated / "fakes" / "python"))
    _pins(monkeypatch, {"ast-grep": {"version": engines.AST_GREP_VERSION}})
    tool = engines.tool("ast-grep")
    assert tool.origin == "installed" and tool.path.samefile(beside)


def test_an_installed_tool_found_through_a_relative_path_entry_is_absolute(isolated, monkeypatch):
    monkeypatch.setenv(engines.USE_INSTALLED_ENV, "1")
    exe = fake_tool(isolated / "fakes", "opengrep", "2.2.0", isolated / "ran.log")
    monkeypatch.chdir(isolated)
    monkeypatch.setenv("PATH", "fakes")
    _pins(monkeypatch, {"opengrep": {"version": "2.2.0"}})
    tool = engines.tool("opengrep")
    monkeypatch.chdir(isolated / "fakes")
    assert tool.path.is_absolute() and tool.path.samefile(exe)


def _node_pin(url: str, archive: bytes) -> dict:
    return {"version": "22.24.0", "source_url": url, "archive_sha256": sha256(archive),
            "archive_root": "node-v9", "bin_name": "bin/node", "npm_cli": "lib/npm-cli.js"}


def test_a_fitting_node_without_npm_installs_with_the_pinned_builds_npm(isolated, monkeypatch):
    fake_tool(isolated / "fakes", "node", "v24.1.0", isolated / "ran.log")
    archive = _node_archive(b"node")
    with serve({"node.tar.gz": archive}) as upstream:
        pin = _node_pin(upstream.url("node.tar.gz"), archive)
        _pins(monkeypatch, {"node": pin})
        node = engines.tool("node")
        assert upstream.hits == {}
        argv, _env = engines._npm_command(node)
    entry = store.entry_dir("node", "22.24.0", pin)
    assert node.origin == "system"
    assert argv == [str(entry / "bin" / "node"), str(entry / "lib" / "npm-cli.js")]


def test_without_a_pinned_node_build_a_missing_npm_names_the_package(isolated, monkeypatch):
    fake_tool(isolated / "fakes", "node", "v24.1.0", isolated / "ran.log")
    _pins(monkeypatch, {})
    with pytest.raises(engines.EnginesStoreError, match=r"has no npm beside it or on PATH.*pkg install npm"):
        engines._npm_command(engines.tool("node"))


def test_both_npm_manifests_declare_every_wrapper_module_at_one_locked_version():
    """An undeclared module arrives by hoisting, at whichever version npm puts on top."""
    locks = [json.loads((REPO / directory / "package-lock.json").read_text())["packages"]
             for directory in (".", "engines/vendor")]
    for module in engines.NPM_MODULES:
        package = "/".join(module.split("/")[:2 if module.startswith("@") else 1])
        for lock in locks:
            assert package in {**lock[""]["dependencies"], **lock[""].get("peerDependencies", {})}, package
        assert len({lock[f"node_modules/{package}"]["version"] for lock in locks}) == 1, package


def test_fetch_all_stores_the_pinned_node_even_where_a_path_node_fits(isolated, monkeypatch):
    fake_tool(isolated / "fakes", "node", "v24.1.0", isolated / "ran.log")
    archive, opengrep = _node_archive(b"node"), b"opengrep"
    with serve({"node.tar.gz": archive, "opengrep": opengrep}) as upstream:
        _pins(monkeypatch, {"node": _node_pin(upstream.url("node.tar.gz"), archive),
                            "opengrep": {"version": "2.2.0", "source_url": upstream.url("opengrep"),
                                         "archive_sha256": sha256(opengrep), "bin_name": "opengrep"}})
        packages = engines.Tool("npm-packages", isolated / "node_modules", "9.0.0", "store")
        monkeypatch.setitem(engines._tools, "npm-packages", packages)
        fetched = engines.fetch_all()
    assert [tool.name for tool in fetched] == ["node", "opengrep", "npm-packages"]
    assert upstream.hits == {"node.tar.gz": 1, "opengrep": 1}
    assert fetched[0].path.read_bytes() == b"node"


def test_fetch_from_a_checkout_fetches_each_engine_its_manifest_pins(isolated, monkeypatch):
    """The checkout's engines/manifest.json keeps a platform's own fields beside its engine pins."""
    requested = []

    def ensure_tool(name, pin):
        store.validate_pin(name, pin)
        requested.append(name)
        return isolated / "store" / name

    monkeypatch.setattr(store, "ensure_tool", ensure_tool)
    packages = engines.Tool("npm-packages", isolated / "node_modules", "9.0.0", "store")
    monkeypatch.setitem(engines._tools, "npm-packages", packages)
    assert not engines.is_hermetic()
    fetched = engines.fetch_all()
    own = ["ast-grep", "tree-sitter-pwsh"] if store.platform_key() == "android-aarch64" else ["node"]
    assert sorted(requested) == sorted(["opengrep", "jscpd", *own])
    assert [tool.name for tool in fetched] == [*requested, "npm-packages"]


def test_the_banner_resolves_and_probes_only_what_the_run_used(isolated, monkeypatch):
    pkg = isolated / "pkg"
    (pkg / "vendor").mkdir(parents=True)
    shutil.copyfile(REPO / "engines" / "vendor" / "package-lock.json", pkg / "vendor" / "package-lock.json")
    (pkg / "engines.json").write_text(json.dumps({"platform": store.platform_key(), "engines": [], "tools": {
        "opengrep": {"version": "2.2.0"}, "node": {"version": "22.24.0"}}}))
    monkeypatch.setattr(engines, "_TACKBOX_PKG_ROOT", pkg)
    monkeypatch.setattr(engines, "is_hermetic", lambda: True)
    log = isolated / "ran.log"
    fake_tool(isolated / "fakes", "node", "v24.1.0", log)
    versions = engines.resolve_hermetic_versions()
    assert (versions["opengrep"], versions["node"]) == ("2.2.0", "22.24.0")
    monkeypatch.setenv(engines.USE_INSTALLED_ENV, "1")
    versions = engines.resolve_hermetic_versions()
    assert (versions["opengrep"], versions["node"]) == ("unresolved", "unresolved")
    assert not log.exists()
    engines.tool("node")
    assert engines.resolve_hermetic_versions()["node"] == "24.1.0"


def test_a_failed_tool_is_resolved_once_for_every_engine_and_pass(monkeypatch):
    """A failing `npm ci` or download can take minutes; a hook has seconds."""
    attempts = []

    def offline(name):
        attempts.append(name)
        raise engines.EnginesStoreError("cannot reach the npm registry")

    monkeypatch.setattr(engines, "_resolve", offline)
    shared = [EngineSpec(id_, frozenset({".js"}), lambda *_: [id_], tools=("npm-packages",))
              for id_ in ("first", "second")]
    for _pass in range(2):
        failed = []
        assert engines.prepare_tools([(spec, ["a.js"]) for spec in shared], failed) == []
        assert [(r.engine_id, r.exit_code) for r in failed] == [("first", 2), ("second", 2)]
        assert all("cannot reach the npm registry" in r.stderr for r in failed)
    assert attempts == ["npm-packages"]



# -- the banner ------------------------------------------------------------


@pytest.mark.parametrize("manifest", [None, "[]", "{}", "not json"])
def test_the_dev_banner_builds_nothing_and_survives_a_broken_checkout(monkeypatch, tmp_path, manifest):
    def build(binary, *_args):
        raise AssertionError(f"the banner built {binary}")

    if manifest is not None:
        (tmp_path / "node_modules/eslint").mkdir(parents=True)
        (tmp_path / "node_modules/eslint/package.json").write_text(manifest)
        (tmp_path / "markdown").mkdir()
        (tmp_path / "markdown/Cargo.lock").write_text(manifest)
    monkeypatch.setattr(engines, "_build_once", build)
    monkeypatch.setenv("PATH", str(tmp_path))
    versions = engines.resolve_dev_versions(tmp_path)
    assert (versions["erclint"], versions["node"], versions["eslint"], versions["rumdl"]) == ("dev", "?", "?", "?")


def test_the_banner_names_the_locked_rumdl(monkeypatch, tmp_path):
    lock = (REPO / "markdown/Cargo.lock").read_text(encoding="utf-8")
    locked = re.search(r'name = "rumdl"\nversion = "([^"]+)"', lock)[1]
    assert engines.resolve_dev_versions(REPO)["rumdl"] == locked
    (tmp_path / "engines.json").write_text(json.dumps({"tools": {}, "engines": [
        {"id": "tackbox-mdlint", "version": "9.9.9"}, {"id": "rust-dependency/rumdl", "version": locked}]}))
    monkeypatch.setattr(engines, "_TACKBOX_PKG_ROOT", tmp_path)
    monkeypatch.setattr(engines, "is_hermetic", lambda: True)
    assert engines.resolve_hermetic_versions()["rumdl"] == locked


@pytest.mark.parametrize("damaged", ["engines.json", "vendor/package-lock.json"])
def test_the_wheel_banner_survives_a_broken_install(monkeypatch, tmp_path, damaged):
    (tmp_path / "vendor").mkdir()
    shutil.copyfile(REPO / "engines/vendor/package-lock.json", tmp_path / "vendor/package-lock.json")
    (tmp_path / "engines.json").write_text(json.dumps({"payload_sha256": "abc", "tools": {"opengrep": {"version": "2.2.0"}}}))
    (tmp_path / damaged).write_text("{")
    monkeypatch.setattr(engines, "_TACKBOX_PKG_ROOT", tmp_path)
    monkeypatch.setattr(engines, "is_hermetic", lambda: True)
    versions = engines.resolve_hermetic_versions()
    lost = {"engines", "erclint", "opengrep", "node", "rumdl"} if damaged == "engines.json" else {"eslint"}
    assert {name for name, version in versions.items() if version == "?"} >= lost
    assert ("sha256:abc" in versions.values()) is (damaged != "engines.json")


# -- machine output --------------------------------------------------------

VALID_RECORD = json.dumps({"file": "a.js", "line": 2, "rule": "r", "message": "a\u2028b"}, ensure_ascii=False)


@pytest.mark.parametrize("bad", [
    '{"file": "b.js", "line": 1, "rule": "r", "suppressed": "false"}',
    '{"file": "b.js", "line": 1, "rule": "r", "suppressed": true, "marker_line": "1"}',
    '{"file": "", "line": 0, "rule": "r"}', '{"file": "b.js", "li', "[]", '{"checked": 1}',
])
@pytest.mark.parametrize("code", [0, 1])
def test_an_invalid_record_fails_the_run_and_keeps_the_valid_ones(bad, code):
    raw = "\n".join(['{"checked": "a.js"}', bad, VALID_RECORD, ""])
    result = engines.normalize_erclint_result(engines.EngineResult("tackbox-eslint", code, raw, ""))
    assert [(f.file, f.message) for f in engines.located_findings("tackbox-eslint", result.stdout, REPO)] == [
        ("a.js", "a\u2028b")]
    assert engines.run_failed("tackbox-eslint", result.runs()[0])
    assert "tackbox: invalid tackbox-eslint output: " in result.stderr and bad in result.stderr
    assert result.checked == frozenset(), "the dropped record can belong to a checked file"


@pytest.mark.parametrize("engine", ["erclint", "javalint"])
@pytest.mark.parametrize("bad", ['{"checked": 1}', '{"checked": ""}', '{"checked": null}', '{"checked": "b'])
def test_an_invalid_checked_record_fails_a_package_engine_and_keeps_its_findings(engine, bad):
    tree = json.dumps({"p": {"errcheck": [{"posn": "a:1:1", "message": "m"}]}}, indent="\t")
    raw = "\n".join(['{"checked": "a"}', bad, tree, ""])
    result = engines.normalize_erclint_result(engines.EngineResult(engine, 0, raw, ""))
    assert [f.message for f in engines.located_findings(engine, result.stdout, REPO)] == ["m"]
    assert engines.run_failed(engine, result.runs()[0])
    assert f"tackbox: invalid {engine} output: " in result.stderr and bad in result.stderr
    assert result.checked == frozenset()


@pytest.mark.parametrize("engine", ["erclint", "javalint"])
def test_a_suppression_that_is_not_a_boolean_is_invalid_output(engine):
    raw = json.dumps({"p": {"errcheck": [{"posn": "a:1:1", "message": "m", "suppressed": "false"}]}})
    result = engines.normalize_erclint_result(engines.EngineResult(engine, 0, raw, ""))
    assert engines.run_failed(engine, result.runs()[0])
    assert f"invalid {engine} output" in result.stderr


def test_a_java_analyzer_error_fails_a_run_that_exited_0():
    raw = json.dumps({"A.java": {"JV001": {"error": "analyzer died"}},
                      "B.java": {"JV001": [{"posn": "B.java:3:1", "message": "m"}]}})
    result = engines.normalize_erclint_result(engines.EngineResult("javalint", 0, raw, ""))
    assert engines.run_failed("javalint", result.runs()[0]) and "analyzer died" in result.stderr
    assert [f.file for f in engines.located_findings("javalint", result.stdout, REPO)] == ["B.java"]
