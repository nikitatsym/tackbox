from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from conftest import commit_all, init_repo, run_lint
from test_cli_fixture import REDUNDANT_DUP_MARKER, callable_header_pair
from test_cli_hook_protocol import _decide, _edit_target, _event

from tackbox import cli
from tackbox.approvals import FILENAME

REASON = "the caller handles this failure"
PY_USED = f"try:\n    work()\nexcept ValueError:\n    # no-report: {REASON}\n    pass\n"
PY_UNUSED = f"# no-report: {REASON}\nvalue = 1\n"
CLONE = "def total():\n" + "".join(f"    add(first, second, {i})\n" for i in range(12))


def _repo(root: Path, files: dict[str, str], approved: tuple[str, ...] = ()) -> Path:
    for name, text in {**files, FILENAME: "".join(f"{line}\n" for line in approved)}.items():
        path = root / "repo" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    init_repo(root / "repo", commit=True)
    return root / "repo"


def _unused(result: subprocess.CompletedProcess) -> list[str]:
    assert "Traceback" not in result.stderr, result.stderr
    return re.findall(r"^(\S+:\d+): MARK001: ", result.stdout, re.M)


def test_approved_unused_markers_fail_every_lint_until_removed(tmp_path):
    used = {
        "used.go": f"package app\n\nfunc Find() []int {{\n\t// nil-return: {REASON}\n\treturn nil\n}}\n",
        "Used.java": f"// check-skip: {REASON}\n@SuppressWarnings(\"unchecked\")\nclass Used {{}}\n",
        "used.py": PY_USED,
        "used.ts": f"// test-skip: {REASON}\ntest.skip('later')\n",
        "Used.svelte": f"<!-- no-report: {REASON} -->\n<button onclick={{() => {{ try {{ f() }} catch {{}} }}}}>go</button>\n",
        "used.rs": f"fn read() {{\n    // parse-skip: {REASON}\n    text.parse::<u8>().unwrap_or(0);\n}}\n",
    }
    unused = {
        "unused.go": f"package app\n\n// parse-skip: {REASON}\nconst Limit = 1\n",
        "Unused.java": f"record Unused(int size) {{\n    // no-report: {REASON}\n}}\n",
        "unused.py": f"# test-skip: {REASON}\nvalue = 1\n",
        "unused.ts": f"// check-skip: {REASON}\nexport const value = 1\n",
        "Unused.svelte": f"<!-- check-skip: {REASON} -->\n<p>text</p>\n",
        "unused.rs": f"// no-report: {REASON}\npub fn run() {{}}\n",
        "unused.md": f"# Title\n\n<!-- no-report: {REASON} -->\n",
        "clone.py": f"# dup-ok: {REASON}\nother = 2\n",
        "long.py": f"# long-comment: {REASON}\nthird = 3\n",
    }
    root = _repo(tmp_path, {"go.mod": "module app\n\ngo 1.24\n", **used, **unused}, (
        f"used.go#Find: nil-return: {REASON}", f"Used.java: check-skip: {REASON}",
        f"used.py: no-report: {REASON}", f"used.ts: test-skip: {REASON}",
        f"Used.svelte: no-report: {REASON} -->", f"used.rs#read: parse-skip: {REASON}",
        f"unused.go: parse-skip: {REASON}", f"Unused.java#Unused: no-report: {REASON}",
        f"unused.py: test-skip: {REASON}", f"unused.ts: check-skip: {REASON}",
        f"Unused.svelte: check-skip: {REASON} -->", f"unused.rs: no-report: {REASON}",
        f"unused.md#Title: no-report: {REASON} -->", f"clone.py: dup-ok: {REASON}",
        f"long.py: long-comment: {REASON}",
    ))
    expected = ["Unused.java:2", "Unused.svelte:1", "clone.py:1", "unused.go:3", "unused.md:3",
                "unused.py:1", "unused.rs:1", "unused.ts:1"]
    for _run in ("cold", "warm"):
        result = run_lint(root, tmp_path / "cache")
        assert _unused(result) == expected, result.stdout + result.stderr
        assert result.returncode == 1 and "approvals (whole tree)" not in result.stdout

    manifest = root / FILENAME
    manifest.write_text("".join(line for line in manifest.read_text().splitlines(keepends=True)
                                if line.lower().startswith(("used.", "long."))))
    for name in unused.keys() - {"long.py"}:
        (root / name).write_text("package app\n" if name.endswith(".go") else "")
    for sections in (True, False):
        clean = run_lint(root, tmp_path / "cache")
        assert clean.returncode == 0, clean.stdout + clean.stderr
        assert ("== pyrules ==" in clean.stdout) is sections, "a file whose markers are all used is cached"


def test_a_narrow_lint_does_not_cache_away_a_neighbours_unused_marker(tmp_path):
    root = _repo(tmp_path, {
        "go.mod": "module app\n\ngo 1.24\n", "pkg/a.go": "package pkg\n",
        "pkg/b.go": f"package pkg\n\n// no-report: {REASON}\nconst Limit = 1\n",
    }, (f"pkg/b.go: no-report: {REASON}",))
    assert run_lint(root / "pkg", tmp_path / "cache", "--changed").returncode == 2
    (root / "pkg/a.go").write_text("package pkg\n\nconst Size = 2\n")
    assert run_lint(root, tmp_path / "cache", "--changed").returncode == 0
    assert _unused(run_lint(root, tmp_path / "cache")) == ["pkg/b.go:3"]


def test_dup_ok_is_judged_only_against_the_whole_source_set(tmp_path):
    root = _repo(tmp_path, {"a.py": f"# dup-ok: {REASON}\n{CLONE}", "b.py": CLONE.replace("total", "count")},
                 (f"a.py: dup-ok: {REASON}",))
    assert "MARK001" not in run_lint(root, tmp_path / "cache").stdout
    (root / "a.py").write_text((root / "a.py").read_text() + "\n")
    narrow = run_lint(root, tmp_path / "cache", "--changed")
    assert narrow.returncode == 0, narrow.stdout + narrow.stderr
    (root / "b.py").write_text("value = 1\n")
    assert _unused(run_lint(root, tmp_path / "cache")) == ["a.py:1"]


@pytest.mark.parametrize(("skipped", "code"), [
    (lambda text: f"{text}# {'x' * 1_050_000}\n".encode(), 0),
    (lambda text: f"# coding: latin-1\n{text}# caf\u00e9\n".encode("latin-1"), 0),
    (lambda text: f"# jscpd:{'ignore'}-start\n{text}# jscpd:{'ignore'}-end\n".encode(), 1),
], ids=["large", "latin-1", "natively ignored"])
def test_dup_ok_gets_no_verdict_while_jscpd_skips_a_file(tmp_path, skipped, code):
    marked = {"a.py": f"# dup-ok: {REASON}\n{CLONE}", "b.py": f"# dup-ok: {REASON}\n{CLONE.replace('total', 'count')}"}
    # jscpd reads both small files but leaves them out of its statistics.
    small = {"small.py": "".join(f"x{i} = {i}\n" for i in range(8)), "empty.py": ""}
    root = _repo(tmp_path, {**marked, **small}, (f"a.py: dup-ok: {REASON}", f"b.py: dup-ok: {REASON}"))
    used = run_lint(root, tmp_path / "cache")
    assert used.returncode == 0, used.stdout + used.stderr
    (root / "b.py").write_bytes(skipped(marked["b.py"]))
    result = run_lint(root, tmp_path / "cache")
    assert _unused(result) == [] and result.returncode == code, result.stdout + result.stderr
    (root / "b.py").write_text(f"# dup-ok: {REASON}\nvalue = 1\n")
    assert _unused(run_lint(root, tmp_path / "cache")) == ["a.py:1", "b.py:1"]


def test_a_verdict_survives_a_letter_case_rename_on_disk(tmp_path):
    go, py = f"package app\n\n// check-skip: {REASON}\n", f"# dup-ok: {REASON}\n"
    files = {
        "misplaced.go": f"{go}\n\n//nolint:unused\n", "unused.go": go, "used.go": f"{go}//nolint:unused\n",
        "unused.py": py, "used.py": py + CLONE, "unapproved.py": py + CLONE.replace("total", "count"),
    }
    root = _repo(tmp_path, {"go.mod": "module app\n\ngo 1.24\n", **files})
    for name in files:
        (root / name).rename(root / name.capitalize())
    # On a case-insensitive filesystem git keeps the indexed names.
    names = {name: name if (root / name).exists() else name.capitalize() for name in files}
    (root / FILENAME).write_text("".join(
        f"{name}: {'check-skip' if name.endswith('.go') else 'dup-ok'}: {REASON}\n"
        for file, name in names.items() if file != "unapproved.py"))
    result = run_lint(root, tmp_path / "cache", "--no-cache")
    assert _unused(result) == [f"{names['unused.go']}:3", f"{names['unused.py']}:1"], result.stdout + result.stderr
    assert "Misplaced.go:6:" in result.stdout, "a visible finding must block the verdict"
    assert f"{names['unapproved.py']}:1: DUP001" in result.stdout, result.stdout


def test_names_that_differ_only_in_letter_case_can_be_two_files(tmp_path):
    # On a case-insensitive filesystem the second text replaces the first.
    root = _repo(tmp_path, {"A.py": PY_USED, "a.py": PY_UNUSED},
                 (f"A.py: no-report: {REASON}", f"a.py: no-report: {REASON}"))
    assert [place.lower() for place in _unused(run_lint(root, tmp_path / "cache"))] == ["a.py:1"]


def test_dup003_stays_the_only_report_on_its_marker(tmp_path):
    root = _repo(tmp_path, {"dup.py": callable_header_pair(REDUNDANT_DUP_MARKER)},
                 (f"dup.py: {REDUNDANT_DUP_MARKER[2:].strip()}",))
    result = run_lint(root, tmp_path / "cache")
    assert result.returncode == 1 and result.stdout.count("DUP003") == 1
    assert "MARK001" not in result.stdout


@pytest.mark.parametrize(("name", "text"), [
    ("misplaced.py", f"# no-report: {REASON}\ntry:\n    work()\nexcept ValueError:\n    pass\n"),
    ("tagged.go", f"//go:build plan9\n\npackage app\n\n// no-report: {REASON}\nconst Limit = 1\n"),
    ("gen.go", f"// Code generated by gen. DO NOT EDIT.\npackage app\n\n// no-report: {REASON}\nconst Size = 1\n"),
    ("Page.svelte", f"<pre>http://host no-report: {REASON}</pre>\n"),
    # Only ESLint counts U+2028 as a line break.
    ("lines.js", f"const s = '\u2028'\nf(s)\n// no-report: {REASON}\ntry {{ f() }} catch {{}}\n"),
])
def test_no_verdict_without_proof(tmp_path, name, text):
    root = _repo(tmp_path, {"go.mod": "module app\n\ngo 1.24\n", "app.go": "package app\n", name: text})
    result = run_lint(root, tmp_path / "cache")
    assert f"{name}:" in result.stdout and "unapproved no-report marker" in result.stdout, result.stdout
    assert "suppresses no finding" not in result.stdout


def test_an_uncovered_unused_marker_is_reported_once(tmp_path):
    root = _repo(tmp_path, {"a.py": PY_UNUSED})
    report = tmp_path / "quality.json"
    result = run_lint(root, tmp_path / "cache", "--codequality", str(report))
    assert result.returncode == 1 and "== markers ==" not in result.stdout
    line = "a.py:1: unapproved no-report marker suppresses no finding: remove it"
    assert line in result.stdout.splitlines()
    [issue] = json.loads(report.read_text())
    assert issue["check_name"] == "tackbox-approvals" and line in issue["description"]


def test_codequality_carries_an_approved_unused_marker_once(tmp_path):
    root = _repo(tmp_path, {"a.py": PY_UNUSED}, (f"a.py: no-report: {REASON}",))
    report = tmp_path / "quality.json"
    for _run in ("cold", "warm"):
        run_lint(root, tmp_path / "cache", "--codequality", str(report))
        [issue] = json.loads(report.read_text())
        assert (issue["check_name"], issue["location"]) == ("MARK001", {"path": "a.py", "lines": {"begin": 1}})


def test_hook_reports_an_unused_marker_on_an_added_line(tmp_path):
    root = _repo(tmp_path, {"dev.py": "", "a.py": "value = 1\n"}, (f"a.py: no-report: {REASON}",))
    (root / "a.py").write_text(PY_UNUSED)
    event = _event("post", "edit", [_edit_target(root, "a.py", [f"# no-report: {REASON}"])])
    decision = _decide(event)
    assert decision["decision"] == "block" and "a.py:1: MARK001: " in decision["reason"], decision
    (root / FILENAME).write_text("")
    commit_all(root)
    (root / "a.py").write_text(PY_UNUSED + "other = 2\n" + PY_UNUSED)
    [line] = _decide(event)["reason"].splitlines()[:1]
    assert line.startswith("a.py:4: unapproved no-report marker suppresses no finding")


def test_a_failed_go_module_proves_nothing_and_is_reported_once(go_modules, monkeypatch, capsys):
    for module in ("broken", "healthy"):
        (go_modules.root / module / "p.go").write_text(f"package {module}\n\n// no-report: {REASON}\nfunc Run() {{}}\n")
    (go_modules.root / FILENAME).parent.mkdir()
    (go_modules.root / FILENAME).write_text("".join(
        f"{module}/p.go: no-report: {REASON}\n" for module in ("broken", "healthy")))
    go_modules.dirty = ()
    go_modules.fail("exit")
    lint = go_modules.lint

    def lint_naming_checked_files(argv, module):
        completed = lint(argv, module)
        record = json.dumps({"checked": str(go_modules.root / module / "p.go")}) + "\n"
        return subprocess.CompletedProcess(argv, completed.returncode, record.encode() + completed.stdout,
                                           completed.stderr)

    monkeypatch.setattr(go_modules, "lint", lint_naming_checked_files)
    assert cli._run_lint(".", True, False, None) == 3
    console = capsys.readouterr()
    assert re.findall(r"^(\S+): MARK001", console.out, re.M) == ["healthy/p.go:3"]
    assert console.err.count("analyzer crashed") == 1, console.err
