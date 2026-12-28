"""Machine-output plumbing: every engine emits the internal {file, line, rule}
contract and the CLI parses it into located Findings.

Unit tests pin the parsers; per-engine integration fixtures plant one violation
on a known line and assert its parsed location. Fixture sources are inline (not
on-disk trees) so tackbox self-lint never sees them.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tackbox import approvals
from tackbox.cli import _MARKER_RE
from tackbox.engines import (
    Finding,
    active_engines,
    dispatch,
    erclint_located_findings,
    located_findings,
    parse_machine_findings,
    run_engines,
)

TACKBOX_ROOT = Path(__file__).resolve().parents[2]


# ---- unit: parsers -------------------------------------------------------


def test_parse_machine_findings_ndjson():
    out = '{"file": "a.py", "line": 4, "rule": "python-swallowed-exception"}\n'
    assert parse_machine_findings(out) == [
        Finding(rule="python-swallowed-exception", file="a.py", line=4)
    ]


def test_parse_machine_findings_carries_message():
    out = '{"file": "a.py", "line": 4, "rule": "r", "message": "why it is wrong"}\n'
    assert parse_machine_findings(out) == [
        Finding(rule="r", file="a.py", line=4, message="why it is wrong")
    ]


def test_parse_machine_findings_missing_location_is_none():
    # location-unknown: reported, not dropped.
    out = '{"rule": "go-exit-in-recover"}\n'
    assert parse_machine_findings(out) == [
        Finding(rule="go-exit-in-recover", file=None, line=None)
    ]


def test_parse_machine_findings_skips_blank_lines():
    assert parse_machine_findings("\n  \n") == []


def test_erclint_located_findings_relativizes_posn():
    raw = '{"pkg": {"errcheck": [{"posn": "/repo/pkg/a.go:7:2", "message": "ERC001: x"}]}}'
    assert erclint_located_findings(raw, Path("/repo")) == [
        Finding(rule="errcheck", file="pkg/a.go", line=7, message="ERC001: x")
    ]


def test_erclint_malformed_posn_is_location_unknown():
    raw = '{"pkg": {"errcheck": [{"posn": "weird", "message": "x"}]}}'
    assert erclint_located_findings(raw, Path("/repo")) == [
        Finding(rule="errcheck", file=None, line=None, message="x")
    ]


def test_erclint_package_test_variant_repeat_collapses():
    """go analysis loads a package with its test variants, so a non-test file's
    diagnostic arrives under both `pkg` and `pkg [pkg.test]` - one physical
    finding, reported once."""
    item = '{"posn": "/repo/pkg/a.go:9:3", "message": "ERC004: bare `return nil`"}'
    raw = (
        '{"m/pkg": {"returnnil": [' + item + ']},'
        ' "m/pkg [m/pkg.test]": {"returnnil": [' + item + "]}}"
    )
    assert erclint_located_findings(raw, Path("/repo")) == [
        Finding(rule="returnnil", file="pkg/a.go", line=9, message="ERC004: bare `return nil`")
    ]


def test_erclint_test_variant_only_finding_survives():
    """The `[pkg.test]` key is the ONLY carrier of a _test.go finding (ERC008),
    so the variant collapse must key on the location, not drop the variant."""
    raw = (
        '{"m/pkg": {"returnnil": [{"posn": "/repo/pkg/a.go:9:3", "message": "ERC004: x"}]},'
        ' "m/pkg [m/pkg.test]": {"skiptest": '
        '[{"posn": "/repo/pkg/a_test.go:6:2", "message": "ERC008: y"}]}}'
    )
    assert erclint_located_findings(raw, Path("/repo")) == [
        Finding(rule="returnnil", file="pkg/a.go", line=9, message="ERC004: x"),
        Finding(rule="skiptest", file="pkg/a_test.go", line=6, message="ERC008: y"),
    ]


def test_located_findings_dispatches_erclint_vs_machine():
    erc = '{"p": {"errcheck": [{"posn": "/r/a.go:3:1", "message": "m"}]}}'
    assert located_findings("erclint", erc, Path("/r")) == [
        Finding(rule="errcheck", file="a.go", line=3, message="m")
    ]
    nd = '{"file": "b.js", "line": 9, "rule": "tackbox/no-swallow-catch"}\n'
    assert located_findings("tackbox-eslint", nd, Path("/r")) == [
        Finding(rule="tackbox/no-swallow-catch", file="b.js", line=9)
    ]


def test_located_findings_javalint_keeps_repo_relative_file():
    """javalint emits repo-relative file keys (unlike erclint's absolute posn),
    so its located file must be the key verbatim - no relpath. The repo_root here
    is deliberately unrelated: an erclint-style relpath would mangle the path."""
    jl = (
        '{\n  "java/Foo.java": {\n    "JV001": [\n'
        '      {"posn": "java/Foo.java:5:9", "end": "java/Foo.java:5:9", "message": "m"}\n'
        "    ]\n  }\n}\n"
    )
    assert located_findings("javalint", jl, Path("/some/unrelated/root")) == [
        Finding(rule="JV001", file="java/Foo.java", line=5, message="m")
    ]


def test_pyrules_located_findings_strips_rule_id_echo():
    out = "a.py:4:9: TBX001 python-swallowed-exception: `except` block has no `raise`\n"
    assert located_findings("pyrules", out, Path("/r")) == [
        Finding(
            rule="python-swallowed-exception",
            file="a.py",
            line=4,
            message="`except` block has no `raise`",
        )
    ]


# ---- integration: each engine reports the planted line -------------------

GO_MOD = "module mf\n\ngo 1.24\n"
# ERC001 fires on the `if err != nil` line (line 7).
GO_BAD = (
    'package pkg\n\nimport "errors"\n\n'
    'func F() error {\n\terr := errors.New("x")\n\tif err != nil {\n'
    '\t\t_ = "swallow"\n\t}\n\treturn errors.New("noop")\n}\n'
)
# go-exit-in-recover (opengrep) fires on the `if r := recover()` line (line 7).
GO_RECOVER = (
    'package pkg\n\nimport "os"\n\n'
    "func Recover() {\n\tdefer func() {\n\t\tif r := recover(); r != nil {\n"
    "\t\t\tos.Exit(1)\n\t\t}\n\t}()\n}\n"
)
# python-swallowed-exception matches the try block (line 2).
PY_BAD = "def h():\n    try:\n        work()\n    except ValueError as e:\n        pass\n"
# no-swallow-catch fires on line 1.
JS_BAD = "try { f() } catch (e) {}\n"
# declared-chars fires on the em-dash line (line 4) under a chars=ascii carrier.
MD_BAD = "<!-- tackbox: chars=ascii -->\n# T\n\nem dash \u2014 here\n"
# DUP001 needs a >50-token clone in two files, built rather than pasted so this
# test file is not itself a duplicate.
_DUP_BODY = "\n".join(f"    total = total + step_{i} * {i}" for i in range(20))
PY_DUP_A = f"def compute():\n    total = 0\n{_DUP_BODY}\n    return total\n"
PY_DUP_B = f"def compute_two():\n    total = 0\n{_DUP_BODY}\n    return total\n"

# Every fixture sits in a subdirectory: the machine contract is a repo-relative
# POSIX path, and only a path with a separator can catch a Windows `\` leak.
FIXTURE_FILES = {
    "pkg/bad.go": GO_BAD,
    "pkg/recover.go": GO_RECOVER,
    "sub/bad.py": PY_BAD,
    "sub/bad.js": JS_BAD,
    "sub/bad.md": MD_BAD,
    "sub/dup_a.py": PY_DUP_A,
    "sub/dup_b.py": PY_DUP_B,
}


@pytest.fixture(scope="module")
def machine_findings(tmp_path_factory):
    repo = tmp_path_factory.mktemp("mfrepo")
    (repo / "go.mod").write_text(GO_MOD)
    for rel, source in FIXTURE_FILES.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    plan = dispatch(list(FIXTURE_FILES), active_engines(), repo, [])
    results = run_engines(plan, repo, TACKBOX_ROOT, machine=True)
    return [f for r in results for f in located_findings(r.engine_id, r.stdout, repo)]


def _hit(findings, rule_substr, file):
    return [f for f in findings if rule_substr in f.rule and f.file == file]


def test_erclint_machine_location(machine_findings):
    hits = _hit(machine_findings, "errcheck", "pkg/bad.go")
    assert hits and hits[0].line == 7, machine_findings
    assert hits[0].message and "ERC001" in hits[0].message, hits


def test_erclint_opengrep_machine_location(machine_findings):
    hits = _hit(machine_findings, "go-exit-in-recover", "pkg/recover.go")
    assert hits and hits[0].line == 7, machine_findings
    assert hits[0].message, hits


def test_pyrules_machine_location(machine_findings):
    hits = _hit(machine_findings, "python-swallowed-exception", "sub/bad.py")
    assert hits and hits[0].line == 2, machine_findings
    assert hits[0].message and not hits[0].message.startswith(hits[0].rule), hits


def test_eslint_machine_location(machine_findings):
    hits = _hit(machine_findings, "no-swallow-catch", "sub/bad.js")
    assert hits and hits[0].line == 1, machine_findings
    assert hits[0].message and "every catch path" in hits[0].message, hits


def test_mdlint_machine_location(machine_findings):
    hits = _hit(machine_findings, "MD-CHARS", "sub/bad.md")
    assert hits and hits[0].line == 4, machine_findings
    assert hits[0].message, hits


def test_jscpd_machine_location(machine_findings):
    for side in ("sub/dup_a.py", "sub/dup_b.py"):
        hits = _hit(machine_findings, "DUP001", side)
        assert hits and hits[0].line == 1, machine_findings
        assert hits[0].message and "clone of" in hits[0].message, hits


def _assignments(name, lines, terms):
    return "".join(
        f"{name}{i} = " + " + ".join(f"{name}_{i}_{j}" for j in range(terms)) + "\n"
        for i in range(lines)
    )


def test_real_jscpd_applies_both_clone_limits(tmp_path):
    copies = {
        "five": _assignments("five", lines=5, terms=6),
        "short": _assignments("short", lines=4, terms=10),
        "sparse": _assignments("sparse", lines=5, terms=4),
    }
    # Each copy ends its file: jscpd can count a line after the copy as its last line.
    sources = {}
    for name, copy in copies.items():
        sources[f"sub/{name}_a.py"] = f"import {name}\n" + copy
        sources[f"sub/{name}_b.py"] = f"import os\n\n\n{name} = 1\n" + copy
    (tmp_path / "sub").mkdir()
    for rel, source in sources.items():
        (tmp_path / rel).write_text(source)
    plan = dispatch(list(sources), [engine for engine in active_engines() if engine.id == "tackbox-jscpd"],
                    tmp_path, [])
    [result] = run_engines(plan, tmp_path, TACKBOX_ROOT, machine=True)
    findings = located_findings(result.engine_id, result.stdout, tmp_path)
    assert {(f.rule, f.file, f.line) for f in findings} == {
        ("DUP001", "sub/five_a.py", 2), ("DUP001", "sub/five_b.py", 5),
    }, findings
    assert {f.message.split(" (")[0] for f in findings} == {
        "duplicated block, clone of sub/five_a.py:2-6", "duplicated block, clone of sub/five_b.py:5-9",
    }


@pytest.mark.parametrize("engine_id,filename,source,rule,marker_line", [
    ("erclint", "marked.go",
     'package p\nimport "errors"\nfunc f() error {\nerr := errors.New("x")\n'
     '// no-report: caller tolerates this failure\nif err != nil { return nil }; return nil\n}\n',
     "errcheck", 5),
    ("pyrules", "marked.py",
     "try:\n    work()\nexcept ValueError:\n    # no-report: caller tolerates this failure\n    pass\n",
     "python-swallowed-exception", 4),
    ("javalint", "Marked.java",
     "class Marked { void f() {\ntry { work(); } catch (Exception e) {\n"
     "// no-report: caller tolerates this failure\nint _x = 1;\n}\n} }\n",
     "JV001", 3),
    ("tackbox-eslint", "marked.js",
     "// no-report: caller tolerates this failure\ntry { work() } catch {}\n",
     "tackbox/no-swallow-catch", 1),
    ("tackbox-eslint", "Marked.svelte",
     '<!-- no-report: caller tolerates this failure -->\n'
     '<button onclick={() => { try { work() } catch {} }}>go</button>\n',
     "tackbox/no-swallow-catch", 1),
    ("tackbox-eslint", "Multiline.svelte",
     '<!--\n  no-report: caller tolerates this failure\n-->\n'
     '<button onclick={() => { try { work() } catch {} }}>go</button>\n',
     "tackbox/no-swallow-catch", 2),
])
def test_machine_suppression_preserves_the_underlying_violation(
    tmp_path, engine_id, filename, source, rule, marker_line,
):
    (tmp_path / "go.mod").write_text(GO_MOD)
    target = tmp_path / filename
    target.write_text(source)
    plan = dispatch([filename], [engine for engine in active_engines() if engine.id == engine_id], tmp_path, [])
    [marked] = run_engines(plan, tmp_path, TACKBOX_ROOT, machine=True)
    [finding] = [f for f in located_findings(engine_id, marked.stdout, tmp_path) if f.rule == rule]
    assert finding.suppressed and finding.marker_kind == "no-report"
    assert finding.marker_line == marker_line
    assert marked.exit_code == 0
    report = approvals.check(tmp_path, [filename], _MARKER_RE, lambda rel, _language: rel == filename)
    [message] = approvals.render_blocks(report, [finding])
    assert finding.message in message
    assert "suppressed by an unapproved no-report marker" in message
    lines = source.splitlines()
    lines[marker_line - 1] = ""
    target.write_text("\n".join(lines) + "\n")
    [plain] = run_engines(plan, tmp_path, TACKBOX_ROOT, machine=True)
    [visible] = [f for f in located_findings(engine_id, plain.stdout, tmp_path) if f.rule == rule]
    assert not visible.suppressed
    assert (visible.file, visible.line, visible.message) == (finding.file, finding.line, finding.message)
