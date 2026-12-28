"""The approval manifest: parse, provider seam, the consistency predicate, the
draft generator, canonical texts, and the CLI surfaces (standalone + lint).

Marker-bearing source is generated inline into tmp repos (never tracked
fixtures), so tackbox self-lint never scans it. The canonical block/section
texts below are the plan's fixed verbatim strings - the fixture is the spec.
"""

from __future__ import annotations

import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
from conftest import init_repo, tackbox_env

from tackbox import approvals, scopes
from tackbox.approvals import Entry
from tackbox.cli import _MARKER_RE
from tackbox.engines import Finding

HEADER = "approvals (whole tree):"


def build(tmp_path: Path, files: dict[str, str], manifest: str | None = None) -> Path:
    root = tmp_path
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    if manifest is not None:
        (root / ".tackbox").mkdir(parents=True, exist_ok=True)
        (root / approvals.FILENAME).write_text(manifest, encoding="utf-8")
    return root


def check(root: Path) -> approvals.Report:
    files = [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]
    return approvals.check(root, files, _MARKER_RE, lambda rel, _language: scopes.language_for(rel) is not None)


# -- parse + escaping-aware split

def test_parse_file_and_chain_scope():
    entries = approvals.parse(
        "app/svc.py: no-report: module level\n"
        "app/svc.py#Handler.process: no-report: legacy path\n"
    )
    assert [e.address for e, _ in entries] == ["app/svc.py", "app/svc.py#Handler.process"]
    assert [e.marker for e, _ in entries] == ["no-report: module level", "no-report: legacy path"]


def test_parse_ignores_empty_lines_and_tracks_linenos():
    entries = approvals.parse("\na.py: no-report: x\n\n\nb.py: no-report: y\n")
    assert [(e.address, ln) for e, ln in entries] == [("a.py", 2), ("b.py", 5)]


def test_parse_separator_is_first_unescaped_colon_space():
    # The marker text itself carries `: `; the split must be the FIRST unescaped
    # `: `, which sits between address and the keyword.
    [(entry, _ln)] = approvals.parse("a.py#f: parse-skip: reason: with colons\n")
    assert entry.address == "a.py#f"
    assert entry.marker == "parse-skip: reason: with colons"


def test_parse_escaped_colon_in_address_is_not_the_separator():
    # A heading titled `Foo: Bar` serializes its colon as `\:`; that escaped
    # colon-space must not be mistaken for the address/marker separator.
    [(entry, _ln)] = approvals.parse(r"d.md#Foo\: Bar: no-report: r" + "\n")
    assert entry.address == r"d.md#Foo\: Bar"
    assert entry.marker == "no-report: r"
    assert approvals.split_address(entry.address) == ("d.md", r"Foo\: Bar")


def test_parse_escaped_hash_in_path():
    path, chain = approvals.split_address(r"docs/a\#b.md#Heading")
    assert path == "docs/a#b.md" and chain == "Heading"


@pytest.mark.parametrize("bad", ["no-separator-here", "a.py:no-space-after-colon", ": marker", "a.py#: m"])
def test_parse_errors_raise_loudly(bad):
    with pytest.raises(approvals.ApprovalsError):
        approvals.parse(bad + "\n")


def test_load_approvals_provider_seam(tmp_path):
    root = build(tmp_path, {}, manifest="a.py: no-report: x\na.py: no-report: x\nb.py: no-report: y\n")
    got = approvals.load_approvals(root)
    assert got == Counter({Entry("a.py", "no-report: x"): 2, Entry("b.py", "no-report: y"): 1})


def test_load_approvals_absent_is_empty(tmp_path):
    assert approvals.load_approvals(tmp_path) == Counter()


# -- the consistency predicate

def test_clean_tree_is_consistent(tmp_path):
    root = build(
        tmp_path,
        {"a.py": "def f():\n    x() # no-report: covered\n"},
        manifest="a.py#f: no-report: covered\n",
    )
    report = check(root)
    assert report.ok()
    assert approvals.render_blocks(report) == []


def test_redundant_dup_marker_can_be_approval_consistent(tmp_path):
    root = build(
        tmp_path,
        {
            "a.py": (
                "# dup-ok: shared public callable contract\n"
                "def shared_contract(value: str) -> str:\n"
                "    return value\n"
            )
        },
        manifest="a.py: dup-ok: shared public callable contract\n",
    )
    assert check(root).ok()


def test_uncovered_marker_is_reported(tmp_path):
    root = build(tmp_path, {"a.py": "def f():\n    x() # no-report: unapproved\n"}, manifest="")
    report = check(root)
    assert not report.ok()
    assert [(u.entry.address, u.file, u.line) for u in report.uncovered] == [("a.py#f", "a.py", 2)]
    assert report.orphans == [] and report.unresolvable == []


def test_orphan_entry_is_reported(tmp_path):
    root = build(tmp_path, {"a.py": "x = 1\n"}, manifest="a.py#gone: no-report: no such marker\n")
    report = check(root)
    assert [(o.entry.address, o.line) for o in report.orphans] == [("a.py#gone", 1)]
    assert report.uncovered == []


def test_multiplicity_pairs_by_count(tmp_path):
    # Two identical markers, one entry -> one uncovered (the tail); flip -> orphan.
    two_markers = "def f():\n    a() # dup-ok: same\n    b() # dup-ok: same\n"
    root = build(tmp_path, {"a.py": two_markers}, manifest="a.py#f: dup-ok: same\n")
    report = check(root)
    assert len(report.uncovered) == 1 and report.uncovered[0].line == 3
    assert report.orphans == []

    root2 = build(tmp_path, {"a.py": two_markers},
                  manifest="a.py#f: dup-ok: same\na.py#f: dup-ok: same\na.py#f: dup-ok: same\n")
    report2 = check(root2)
    assert report2.uncovered == [] and len(report2.orphans) == 1
    assert report2.orphans[0].line == 3  # the third manifest line is the orphaned tail


# A mid-body missing brace yields grammar ERROR nodes (an unclosed class at EOF
# is recovered without one); trailing `void b()` forces the error.
BROKEN_JAVA = (
    "class C {\n  void a() {\n    if (true) {\n      x(); // no-report: broken\n"
    "  }\n  void b() { y(); }\n}\n"
)


def test_unresolvable_file_reported_not_orphaned(tmp_path):
    # A file that does not parse and carries a marker: its markers/entries are
    # unverified -> reported as unresolvable, never as orphan/uncovered.
    root = build(tmp_path, {"C.java": BROKEN_JAVA}, manifest="C.java#C.a(): no-report: broken\n")
    report = check(root)
    assert report.unresolvable == ["C.java"]
    assert report.uncovered == [] and report.orphans == []


def test_manifest_named_broken_file_unresolvable(tmp_path):
    # An entry naming a file that does not parse and no longer carries marker
    # text: the file reports unresolvable ("...or named in entries"), and the
    # entry does not double-report as an orphan.
    broken = (
        "class C {\n"
        "  void a() {\n"
        "    if (true) {\n"
        "      x();\n"
        "    // MISSING closing brace\n"
        "  }\n"
        "  void b() { y(); }\n"
        "}\n"
    )
    root = build(
        tmp_path, {"C.java": broken}, manifest="C.java#C.a(): no-report: marker was removed\n"
    )
    report = check(root)
    assert report.unresolvable == ["C.java"]
    assert report.uncovered == [] and report.orphans == []


def test_deterministic_order(tmp_path):
    files = {
        "b.py": "y = 1 # no-report: b-file\n",
        "a.py": "def g():\n    x() # no-report: a-g\ndef f():\n    x() # no-report: a-f\n",
    }
    root = build(tmp_path, files, manifest="")
    report = check(root)
    # sorted by (path, chain, text): a.py#f, a.py#g, then b.py (file scope).
    assert [u.entry.address for u in report.uncovered] == ["a.py#f", "a.py#g", "b.py"]


def test_at_escape_adversarial_matching(tmp_path):
    # Manifest covers only the literal-titled `A@2` heading; the second sibling
    # `A` (serialized `A@2`) stays uncovered - the escape distinguishes them.
    md = (
        "# A@2\n\n<!-- no-report: literal -->\n\n"
        "# A\n\n<!-- no-report: first -->\n\n"
        "# A\n\n<!-- no-report: second -->\n"
    )
    # HTML-comment marker text runs to end of line (unchanged _markers), so it
    # carries the trailing ` -->`; the entry must match it exactly.
    root = build(tmp_path, {"d.md": md}, manifest="d.md#A\\@2: no-report: literal -->\n")
    report = check(root)
    uncovered = {u.entry.address for u in report.uncovered}
    assert uncovered == {"d.md#A", "d.md#A@2"}
    assert report.orphans == []  # the `A\@2` entry matched its own marker, not spuriously


# -- canonical texts + draft



def test_draft_lines_are_entries_for_uncovered(tmp_path):
    root = build(tmp_path, {"a.py": "def f():\n    x() # no-report: needs approval\n"}, manifest="")
    report = check(root)
    assert report.draft_lines() == ["a.py#f: no-report: needs approval"]


def test_draft_roundtrips_into_consistency(tmp_path):
    # Drafting then approving every line makes the tree consistent.
    root = build(tmp_path, {"a.py": "def f():\n    x() # no-report: r\n"}, manifest="")
    draft = "\n".join(check(root).draft_lines()) + "\n"
    (root / approvals.FILENAME).write_text(draft, encoding="utf-8")
    assert check(root).ok()


# -- CLI: standalone approvals + lint verdict

def _run(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "tackbox.cli", *args],
        cwd=root, env=tackbox_env(), capture_output=True, text=True,
    )


@pytest.fixture()
def repo(tmp_path) -> Path:
    (tmp_path / "dev.py").write_text("# marker\n")
    (tmp_path / "a.py").write_text("def f():\n    x() # no-report: unapproved marker\n")
    init_repo(tmp_path, commit=True)
    return tmp_path


def test_cli_approvals_inconsistent_exits_2(repo):
    r = _run(repo, "approvals")
    assert r.returncode == 2, r.stderr
    assert "a.py:2:" in r.stdout
    assert "a.py#f:" not in r.stdout


def test_cli_approvals_draft_exits_0_and_bootstraps(repo):
    draft = _run(repo, "approvals", "--draft")
    assert draft.returncode == 0, draft.stderr
    assert draft.stdout.strip() == "a.py#f: no-report: unapproved marker"
    (repo / ".tackbox").mkdir()
    (repo / approvals.FILENAME).write_text(draft.stdout)
    ok = _run(repo, "approvals")
    assert ok.returncode == 0, ok.stdout + ok.stderr


def test_cli_approvals_draft_incomplete_on_unresolvable_exits_2(tmp_path):
    (tmp_path / "dev.py").write_text("# marker\n")
    (tmp_path / "B.java").write_text(BROKEN_JAVA)
    init_repo(tmp_path, commit=True)
    draft = _run(tmp_path, "approvals", "--draft")
    assert draft.returncode == 2  # an unresolvable file makes the draft incomplete
    assert "unresolvable" in draft.stderr.lower()


def test_cli_lint_prints_whole_tree_header_and_fails(repo):
    r = _run(repo, "lint", ".")
    assert HEADER in r.stdout
    assert "a.py:2:" in r.stdout
    assert r.returncode == 1  # approvals inconsistency counts as a finding


def test_cli_lint_approvals_is_whole_tree_even_when_scope_is_clean(tmp_path):
    # Scope `clean/` has no markers, but the tree is red outside it: the
    # approvals check must still cover the whole tree and fail.
    (tmp_path / "dev.py").write_text("# marker\n")
    (tmp_path / "clean").mkdir()
    (tmp_path / "clean" / "ok.py").write_text("x = 1\n")
    (tmp_path / "dirty.py").write_text("def f():\n    x() # no-report: outside scope\n")
    init_repo(tmp_path, commit=True)
    r = _run(tmp_path, "lint", "clean")
    assert HEADER in r.stdout, r.stdout + r.stderr
    assert "dirty.py:2:" in r.stdout
    assert r.returncode == 1


def test_frontend_directives_and_skips_require_individual_approvals(tmp_path):
    root = build(tmp_path, {
        "tests/types/schema.mts": "// check-skip: assert the input is bytes only\n"
                                  "// @ts-expect-error a path must be rejected\ncreateSchema('file')\n",
        "spec.cts": "// test-skip: browser bug under investigation\ntest.fail()\n",
        "App.svelte": "<!-- check-skip: focus handled by parent -->\n"
                      "<!-- svelte-ignore a11y_autofocus -->\n<input autofocus />\n",
    }, manifest="")
    init_repo(root, commit=True)
    lint = _run(root, "lint", ".")
    assert lint.returncode == 1, lint.stdout + lint.stderr
    assert HEADER in lint.stdout
    assert "schema.mts:1: tackbox/no-check-suppression" in lint.stdout
    assert "spec.cts:1: tackbox/no-skipped-test" in lint.stdout
    assert "App.svelte:1: tackbox/no-check-suppression" in lint.stdout
    (root / approvals.FILENAME).write_text(
        "tests/types/schema.mts: check-skip: assert the input is bytes only\n"
        "spec.cts: test-skip: browser bug under investigation\n"
        "App.svelte: check-skip: focus handled by parent -->\n"
    )
    approved = _run(root, "lint", ".")
    assert approved.returncode == 0, approved.stdout + approved.stderr


def test_framework_reasons_do_not_replace_skip_approvals(tmp_path):
    marker = "test-skip: needs a hardware device"
    sources = {
        "device_test.go": 'package device\nimport "testing"\nfunc TestDevice(t *testing.T) {\n'
                          '    // MARKER\n    t.Skip("no device")\n}\n',
        "test_device.py": 'import pytest\ndef test_device():\n    # MARKER\n    pytest.skip("no device")\n',
        "Device.java": '// MARKER\n@org.junit.jupiter.api.Disabled("no device")\nclass Device {}\n',
        "device.rs": '// MARKER\n#[ignore = "no device"]\n#[test] fn device() {}\n',
        "device.ts": '// MARKER\ntest.skip(true, "no device")\n',
    }
    root = build(tmp_path, {"go.mod": "module example.org/device\n", **sources}, manifest="")
    init_repo(root, commit=True)
    lint = _run(root, "lint", ".")
    assert lint.returncode == 1, lint.stdout + lint.stderr
    for rule in ("ERC008", "python-test-skip", "JV007", "RS003", "tackbox/no-skipped-test"):
        assert rule in lint.stdout, lint.stdout
    assert lint.stdout.count("early return") == len(sources), lint.stdout

    build(root, {name: src.replace("MARKER", marker) for name, src in sources.items()})
    lint = _run(root, "lint", ".")
    assert lint.returncode == 1, lint.stdout + lint.stderr
    assert HEADER in lint.stdout
    assert lint.stdout.count("suppressed by an unapproved test-skip marker") == len(sources), lint.stdout
    (root / approvals.FILENAME).write_text("".join(
        f"{address}: {marker}\n" for address in (
            "device_test.go#TestDevice", "test_device.py#test_device", "Device.java", "device.rs", "device.ts"
        )
    ))
    approved = _run(root, "lint", ".")
    assert approved.returncode == 0, approved.stdout + approved.stderr


def test_wrapped_markers_use_the_keyword_line_for_approval(tmp_path):
    root = build(tmp_path, {
        "lib.rs": "// test-skip: needs a device\n// connected over USB\n#[ignore]\n#[test] fn probe() {}\n",
        "api.ts": "// check-skip: check invalid input\n// at the type boundary\n// @ts-expect-error\nf(1)\n",
    }, manifest="")
    init_repo(root, commit=True)
    lint = _run(root, "lint", ".")
    assert lint.returncode == 1, lint.stdout + lint.stderr
    assert "lib.rs:1: RS003" in lint.stdout and "api.ts:1: tackbox/no-check-suppression" in lint.stdout
    draft = _run(root, "approvals", "--draft")
    assert draft.stdout == "api.ts: check-skip: check invalid input\nlib.rs: test-skip: needs a device\n"
    (root / approvals.FILENAME).write_text(draft.stdout)
    approved = _run(root, "lint", ".")
    assert approved.returncode == 0, approved.stdout + approved.stderr


def test_render_matches_suppressed_findings_to_the_exact_marker(tmp_path):
    root = build(tmp_path, {"a.py": "# no-report: unused marker\n# parse-skip: another marker\n"},
                 manifest="missing.py: no-report: orphan marker\n")
    report = check(root)
    findings = [
        Finding("rule-one", "a.py", 20, "fix the real violation", True, "no-report", 1),
        Finding("other-file", "b.py", 20, "wrong file", True, "no-report", 1),
        Finding("other-line", "a.py", 20, "wrong marker", True, "no-report", 2),
        Finding("visible", "a.py", 20, "not suppressed"),
    ]
    lines = approvals.render_blocks(report, findings)
    assert len(lines) == 3
    assert any("a.py:1: rule-one: fix the real violation" in line for line in lines)
    assert any("a.py:2: unapproved parse-skip marker: check whether it is needed" in line for line in lines)
    assert any(".tackbox/approvals:1: approval has no matching marker" in line for line in lines)
    assert not any(text in "\n".join(lines) for text in ("wrong file", "wrong marker", "not suppressed", "unused marker"))


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
