from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from conftest import check_event, init_repo, lint_quality

from tackbox import cli, engines
from tackbox.approvals import FILENAME

REASON = "the caller handles this failure"
CLONE = "def total():\n" + "".join(f"    add(first, second, {i})\n" for i in range(12))
SWALLOW = "try:\n    work()\nexcept ValueError:\n    pass\n"
NATIVE_IGNORE = "# jscpd:" + "ignore-start\n"
PRIVATE = f"customer|total|marked|{REASON}"


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "customer"
    (root / ".tackbox").mkdir(parents=True)
    files = {"a.py": CLONE, "b.py": CLONE.replace("total", "count"), "native.py": NATIVE_IGNORE, "swallow.py": SWALLOW,
             "marked.py": f"# dup-ok: {REASON}\nvalue = 1\n", "plain.py": f"# no-report: {REASON}\nvalue = 1\n",
             FILENAME: f"marked.py: dup-ok: {REASON}\nplain.py: no-report: {REASON}\n"}
    for name, text in files.items():
        (root / name).write_text(text)
    init_repo(root, commit=True)
    monkeypatch.chdir(root)
    return root


def _rewrite(monkeypatch, name: str, broken) -> list[str]:
    """Corrupt one report and track all reports written by jscpd."""
    run = engines.proc.run_bytes
    written: list[str] = []

    def run_bytes(argv, **kwargs):
        completed = run(argv, **kwargs)
        if "--output" in argv:
            for report in Path(argv[argv.index("--output") + 1]).glob("jscpd-*.json"):
                written.append(report.name)
                if report.name == name:
                    report.write_bytes(broken(report.read_bytes()))
        return completed

    monkeypatch.setattr(engines.proc, "run_bytes", run_bytes)
    return written


def _with_a_nameless_clone(raw: bytes) -> bytes:
    report = json.loads(raw)
    report["duplicates"].insert(0, {"firstFile": {}, "secondFile": {}})
    return json.dumps(report).encode()


@pytest.mark.parametrize(("broken", "reason", "clones"), [
    (lambda _raw: b"null", "missing duplicates array", False),
    (lambda _raw: b"{", "invalid JSON at byte 1", False),
    (lambda _raw: b'{"x":1}', "missing duplicates array", False),
    (lambda _raw: b'{"duplicates":{}}', "at byte", False),
    (lambda raw: raw.replace(b"total", b"\xff"), "not UTF-8", False),
    (_with_a_nameless_clone, "a clone lacks a file name", True),
], ids=["null", "cut off", "no array", "object", "encoding", "one clone"])
def test_a_broken_report_fails_lint_beside_every_other_finding(
        repo, events, monkeypatch, tmp_path, capsys, broken, reason, clones):
    written = _rewrite(monkeypatch, "jscpd-report.json", broken)
    code, out, err, issues = lint_quality(tmp_path, capsys)
    assert code == 2 and err.count("parse jscpd report") == 1, out + err
    assert written == ["jscpd-report.json"]
    assert "swallow.py:1:" in out and ("DUP001" in out) is clones, out
    assert re.search(r"DUP002 native\.py:1 ", out), out
    assert "plain.py:1: MARK001" in out and "marked.py:1: MARK001" not in out, out
    assert {("DUP002", "native.py"), ("MARK001", "plain.py")} <= set(issues)
    assert (("DUP001", "a.py") in issues) is clones and ("MARK001", "marked.py") not in issues
    check_event(events, "tackbox-jscpd", "jscpd-report", reason, PRIVATE)


@pytest.mark.parametrize(("broken", "reason"), [
    (lambda _raw: b"null", "missing files array"), (lambda _raw: b"{", "invalid JSON at byte 1"),
    (lambda _raw: b'{"summary":{"files":[{}]}}', "a file lacks its path"),
])
def test_a_broken_coverage_report_costs_only_the_dup_ok_verdict(
        repo, events, monkeypatch, tmp_path, capsys, broken, reason):
    (repo / "native.py").unlink()
    written = _rewrite(monkeypatch, "jscpd-complexity.json", broken)
    code, out, err, issues = lint_quality(tmp_path, capsys)
    assert code == 2 and err.count("parse jscpd coverage") == 1, out + err
    assert written == ["jscpd-report.json", "jscpd-complexity.json"]
    assert "DUP001" in out and "plain.py:1: MARK001" in out and "marked.py:1: MARK001" not in out, out
    assert {("DUP001", "a.py"), ("MARK001", "plain.py")} <= set(issues)
    assert ("MARK001", "marked.py") not in issues
    check_event(events, "tackbox-jscpd", "jscpd-coverage", reason, PRIVATE)


def test_every_scope_and_every_lint_reports_its_own_defect(repo, events, monkeypatch, tmp_path, capsys):
    _rewrite(monkeypatch, "jscpd-report.json", lambda _raw: b"{")
    for count in (1, 2):
        lint_quality(tmp_path, capsys)
        assert len(events) == count
    [engine] = [engine for engine in engines.active_engines() if engine.id == engines.DUPLICATION_ENGINE]
    shared: engines.SharedRuns = {}
    for files in (["a.py", "b.py"], ["a.py", "b.py"], ["a.py"]):
        engines.run_engines([(engine, files)], repo, cli._tackbox_root(), shared_runs=shared)
    assert len(events) == 4


def test_the_installed_jscpd_and_a_failed_start_stay_local(repo, events, monkeypatch, tmp_path, capsys):
    _rewrite(monkeypatch, "jscpd-report.json", lambda _raw: b"{")
    for name in ("jscpd", "ast-grep"):
        engines.tool(name)
    monkeypatch.setenv(engines.USE_INSTALLED_ENV, "1")
    code, _out, err, _issues = lint_quality(tmp_path, capsys)
    assert code == 2 and "parse jscpd report" in err
    monkeypatch.delenv(engines.USE_INSTALLED_ENV)
    monkeypatch.setitem(engines._tools, "jscpd", engines.Tool("jscpd", tmp_path / "absent", "5.4.4", "store"))
    code, out, err, issues = lint_quality(tmp_path, capsys)
    assert code == 2 and "run jscpd" in err and "swallow.py" in out
    assert ("MARK001", "plain.py") in issues and ("MARK001", "marked.py") not in issues
    assert events == []
