from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from conftest import check_event, init_repo, lint_quality

from tackbox import engines

EXIT = """package app

import "os"

func Secret() {
	defer func() {
		if r := recover(); r != nil {
			os.Exit(1)
		}
	}()
}
"""
FOUND = ("go-exit-in-recover", "app.go")
FAILED = ("tackbox-engine-error", ".")
NAMELESS = 'json.dumps({**json.loads(raw), "results": [{}, *json.loads(raw)["results"]]}).encode()'
REJECTED = 'pathlib.Path(args[args.index("--config") + 1], "broken.yaml").write_text("rules: [")'
PROXY = """import json, pathlib, subprocess, sys
args = sys.argv[1:]
{before}
done = subprocess.run([{real!r}, *args], stdout=subprocess.PIPE)
with open({runs!r}, "a") as log:
    log.write("run ")
raw = done.stdout
sys.stdout.buffer.write({answer})
sys.exit(done.returncode)
"""


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "customer"
    root.mkdir()
    files = {"go.mod": "module app\n\ngo 1.24\n", "app.go": EXIT, "clean.go": "package app\n",
             "swallow.py": "try:\n    work()\nexcept ValueError:\n    pass\n"}
    for name, text in files.items():
        (root / name).write_text(text)
    init_repo(root, commit=True)
    monkeypatch.chdir(root)
    monkeypatch.setenv("TACKBOX_CACHE_HOME", str(tmp_path / "cache"))
    return root


@pytest.fixture
def proxied(tmp_path, monkeypatch, events):
    def install(answer: str = "raw", before: str = "") -> Path:
        script, runs = tmp_path / "proxy.py", tmp_path / "runs"
        real = engines.tool("opengrep")
        script.write_text(PROXY.format(before=before, real=str(real.path), runs=str(runs), answer=answer))
        launcher = tmp_path / ("opengrep.cmd" if os.name == "nt" else "opengrep")
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n' if os.name == "nt"
                            else f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
        monkeypatch.setitem(engines._tools, "opengrep", engines.Tool("opengrep", launcher, real.version, "store"))
        return runs

    return install


@pytest.mark.parametrize(("change", "stage", "reason", "diagnosis", "text", "found"), [
    ({"answer": "raw[:-20]"}, "opengrep-output", "invalid JSON at byte", "malformed opengrep result", True, False),
    ({"answer": NAMELESS}, "opengrep-output", "a result lacks its rule", "malformed opengrep result", True, True),
    ({"before": REJECTED}, "opengrep-rules", "opengrep exit 7", "scan incomplete: Invalid YAML", False, False),
], ids=["cut off", "one nameless result", "rejected rules"])
def test_a_defect_is_one_event_beside_every_other_finding(
        repo, events, proxied, tmp_path, capsys, change, stage, reason, diagnosis, text, found):
    runs = proxied(**change)
    code, out, err, issues = lint_quality(tmp_path, capsys, no_cache=False)
    assert code >= 2 and err.count(diagnosis) == 1 and "tackbox: invalid" not in err, out + err
    assert runs.read_text() == "run "
    assert (FOUND[0] in out) is text and "swallow.py:1:" in out, out
    assert (FOUND in issues) is found and ("python-swallowed-exception", "swallow.py") in issues
    assert issues.count(FAILED) == 1
    check_event(events, "erclint-opengrep", stage, reason, r"customer|Secret|app\.go|swallow")


def test_one_healthy_run_gives_both_formats(repo, events, proxied, tmp_path, capsys):
    runs = proxied()
    code, out, _err, issues = lint_quality(tmp_path, capsys)
    assert code == 1 and runs.read_text() == "run " and events == []
    assert "os.Exit(1)" in out and '"rule"' not in out and issues.count(FOUND) == 1


def test_a_partial_parse_stays_local_and_uncached(repo, events, proxied, tmp_path, capsys):
    (repo / "app.go").write_text(EXIT + "\nfunc Broken( {\n\tx := := 3\n}\n")
    runs = proxied()
    for count in (1, 2):
        code, out, err, issues = lint_quality(tmp_path, capsys, no_cache=False)
        assert code == 2 and err.count("erclint-opengrep: scan incomplete: Syntax error") == 1, err
        assert FOUND[0] in out and FOUND in issues
        assert runs.read_text() == "run " * count
    assert events == []
