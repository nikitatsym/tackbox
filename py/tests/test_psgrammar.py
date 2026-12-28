from __future__ import annotations

import io
import json
import os
import runpy
import subprocess
import sys
import tarfile
import types
import zipfile
from pathlib import Path

import pytest
from _upstream import serve, sha256

from tackbox import doctor, engines, psgrammar, store

PY_DIR = Path(__file__).resolve().parents[1]
MANIFEST = PY_DIR.parent / "engines" / "manifest.json"

# Stands in for setuptools: refuses the caller's PYTHON* settings and writes the package.
_BACKEND = """
import os, pathlib, sys

def build(module, text):
    leaked = [name for name in os.environ if name.startswith("PYTHON") and name != "PYTHONPATH"]
    if leaked:
        sys.exit(f"leaked into the build: {leaked}")
    target = pathlib.Path(sys.argv[sys.argv.index("--build-lib") + 1], module)
    target.mkdir(parents=True)
    (target / "__init__.py").write_text(text)
"""
_RUNTIME = "class Language:\n    def __init__(self, pointer):\n        self.pointer = pointer\n"
_GRAMMAR = "def language():\n    return 'pwsh'\n"


def _source(setup: str) -> bytes:
    data = setup.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("source/setup.py")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _package(module: str, text: str) -> bytes:
    return _source(f"import setuptools\nsetuptools.build({module!r}, {text!r})\n")


def _backend() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("setuptools/__init__.py", _BACKEND)
    return buf.getvalue()


@pytest.fixture
def parser(tmp_path, monkeypatch):
    """A platform whose pin builds the parser, on an empty store: (upstream, pin)."""
    monkeypatch.setenv(store.STORE_ENV, str(tmp_path / "store"))
    files = {"setuptools.whl": _backend(), "runtime.tar.gz": _package("tree_sitter", _RUNTIME),
             "grammar.tar.gz": _package("tree_sitter_pwsh", _GRAMMAR)}
    with serve(files) as upstream:
        def source(name: str, version: str, **extra) -> dict:
            return {"version": version, "source_url": upstream.url(name),
                    "archive_sha256": sha256(files[name]), **extra}

        pin = source("grammar.tar.gz", "0.38.1", python_package="tree_sitter_pwsh",
                     runtime=source("runtime.tar.gz", "0.27.0", python_package="tree_sitter"),
                     setuptools=source("setuptools.whl", "84.2.1"))
        monkeypatch.setattr(engines, "tool_pins", lambda: {psgrammar.NAME: pin})
        yield upstream, pin


def test_the_build_runs_on_pinned_sources_alone(parser, monkeypatch):
    upstream, pin = parser
    monkeypatch.setenv("PYTHONOPTIMIZE", "1")
    entry = store.ensure_tool(psgrammar.NAME, pin)
    assert upstream.hits == {"setuptools.whl": 1, "runtime.tar.gz": 1, "grammar.tar.gz": 1}
    assert sorted(p.name for p in entry.iterdir()) == [store.RECORD, "tree_sitter", "tree_sitter_pwsh"]
    assert store.verify(entry) is None


@pytest.mark.parametrize("substituted", ["setuptools.whl", "runtime.tar.gz", "grammar.tar.gz"])
def test_every_source_is_held_to_its_sha256(parser, substituted):
    upstream, pin = parser
    upstream.files[substituted] += b"x"
    with pytest.raises(store.EnginesStoreError, match="is not the pinned file"):
        store.ensure_tool(psgrammar.NAME, pin)
    assert not store.tool_entry(psgrammar.NAME, pin).exists()


def test_a_failed_build_shows_its_output_and_the_toolchain_to_install(parser):
    upstream, pin = parser
    broken = _source("import sys\nsys.exit('fatal error: Python.h: No such file or directory')\n")
    upstream.files["runtime.tar.gz"] = broken
    pin["runtime"]["archive_sha256"] = sha256(broken)
    with pytest.raises(store.EnginesStoreError) as error:
        store.ensure_tool(psgrammar.NAME, pin)
    assert "Python.h: No such file" in str(error.value) and "pkg install clang python" in str(error.value)
    assert not store.tool_entry(psgrammar.NAME, pin).exists()


def test_a_run_refuses_an_unbuilt_parser_instead_of_building_it(parser):
    upstream, _pin = parser
    with pytest.raises(store.EnginesStoreError, match="is not built for this Python; run `tackbox fetch`"):
        psgrammar.resolve()
    assert upstream.hits == {}


def test_an_entry_serves_only_the_python_abi_it_was_built_for(parser, monkeypatch):
    _upstream, pin = parser
    entry = store.ensure_tool(psgrammar.NAME, pin)
    assert psgrammar.resolve().entry == entry
    monkeypatch.setattr(store.sysconfig, "get_config_var", lambda _name: ".cpython-399-other.so")
    with pytest.raises(store.EnginesStoreError, match="is not built for this Python"):
        psgrammar.resolve()


_LOAD = (
    "import json, sys\n"
    "from tackbox import engines, psgrammar\n"
    "engines.tool_pins = lambda: {psgrammar.NAME: json.loads(sys.argv[1])}\n"
    "engines.tool = lambda _name: psgrammar.resolve()\n"
    "runtime, language = psgrammar.load()\n"
    "print(json.dumps([runtime.__file__, language.pointer]))\n"
)


def _load_process(pin: dict) -> subprocess.CompletedProcess:
    env = {name: value for name, value in os.environ.items() if name != "PYTHONDONTWRITEBYTECODE"}
    return subprocess.run([sys.executable, "-c", _LOAD, json.dumps(pin)], env={**env, "PYTHONPATH": str(PY_DIR)},
                          capture_output=True, text=True)


def test_loading_takes_the_entry_over_an_installed_package_and_leaves_it_intact(parser):
    _upstream, pin = parser
    entry = store.ensure_tool(psgrammar.NAME, pin)
    loaded = _load_process(pin)
    assert loaded.returncode == 0, loaded.stderr
    assert json.loads(loaded.stdout) == [str(entry / "tree_sitter" / "__init__.py"), "pwsh"]
    assert store.verify(entry) is None


def test_an_entry_that_does_not_import_names_itself_and_the_remedy(parser):
    _upstream, pin = parser
    entry = store.ensure_tool(psgrammar.NAME, pin)
    (entry / "tree_sitter_pwsh" / "__init__.py").write_text("from ._binding import language\n")
    loaded = _load_process(pin)
    assert loaded.returncode != 0
    assert "EnginesStoreError: cannot load the PowerShell parser" in loaded.stderr
    assert f"remove {entry} and run `tackbox fetch`" in loaded.stderr


@pytest.fixture
def doctored(parser, monkeypatch):
    monkeypatch.setattr(engines, "is_hermetic", lambda: True)
    monkeypatch.setattr(psgrammar, "load", lambda: None)
    return lambda: doctor._check_store(psgrammar.NAME)


def test_doctor_builds_an_absent_parser(parser, doctored):
    upstream, pin = parser
    result = doctored()
    entry = store.tool_entry(psgrammar.NAME, pin)
    assert result.ok, result.detail
    assert result.detail == f"{psgrammar.VERSION} at {entry} (from {upstream.url('grammar.tar.gz')})"


def test_doctor_fails_a_built_parser_changed_after_install(parser, doctored):
    entry = store.ensure_tool(psgrammar.NAME, parser[1])
    (entry / "tree_sitter" / "__init__.py").write_text("patched\n")
    result = doctored()
    assert not result.ok and f"{entry} changed after install" in result.detail


def test_doctor_fails_a_parser_of_another_version(parser, doctored):
    parser[1]["version"] = "0.39.0"
    result = doctored()
    assert not result.ok and "0.39.0" in result.detail and psgrammar.VERSION in result.detail


def test_the_published_wheels_read_powershell(monkeypatch):
    monkeypatch.setattr(engines, "tool_pins", lambda: {})
    monkeypatch.setattr(engines, "tool", lambda _name: psgrammar.resolve())
    psgrammar.load.cache_clear()
    tree_sitter, language = psgrammar.load()
    tree = tree_sitter.Parser(language).parse(b"try { Get-Item x } catch { }\n")
    assert not tree.root_node.has_error
    assert psgrammar.resolve().version == psgrammar.VERSION


def test_wheels_and_sources_are_pinned_to_one_version(monkeypatch):
    declared: dict = {}
    stub = types.ModuleType("setuptools")
    stub.setup = lambda **kwargs: declared.update(kwargs)
    monkeypatch.setitem(sys.modules, "setuptools", stub)
    runpy.run_path(str(PY_DIR / "setup.py"))
    pin = json.loads(MANIFEST.read_text(encoding="utf-8"))["platforms"]["android-aarch64"]["tools"][psgrammar.NAME]
    store.validate_pin(psgrammar.NAME, pin)
    grammar, runtime = pin["version"], pin["runtime"]["version"]
    assert psgrammar.VERSION == f"{grammar} with tree-sitter {runtime}"
    not_android = 'sys_platform != "android"'
    assert {f"tree-sitter=={runtime}; {not_android}", f"tree-sitter-pwsh=={grammar}; {not_android}"} <= set(
        declared["install_requires"])
