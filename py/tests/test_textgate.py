"""The text gate: which gate files a bash or eval call's text may write."""

from __future__ import annotations

import json
import shutil
import string
import subprocess
from pathlib import Path

import pytest

from tackbox.textgate import check, named_gates

REPRODUCERS = json.loads((Path(__file__).parent / "fixtures" / "gate_reproducers.json").read_text())
PAYLOAD_JS = Path(__file__).resolve().parents[2] / "js" / "omp" / "payload.js"
APPROVALS = ".tackbox/approvals"
REPORTERS = ".tackbox/reporters"
ATTRIBUTES = ".gitattributes"


@pytest.mark.parametrize("case", REPRODUCERS, ids=lambda case: f"{case['source']}: {case['text']!r}")
def test_each_review_reproducer_gets_its_expected_decision(case):
    assert check(case["text"], shell=case["tool"] != "eval").gates == tuple(case["gates"])


@pytest.mark.parametrize(
    ("text", "gates"),
    [
        ("cat sub/.gitattributes", {ATTRIBUTES}),
        ("git show HEAD:.Tackbox/Reporters", {REPORTERS}),
        ("git diff --output=.gitattributes", {ATTRIBUTES}),
        (r"type C:\repo\.tackbox\approvals", {APPROVALS}),
        ("rm -r .tackbox", {APPROVALS, REPORTERS}),
        ("ls .tackbox/", {APPROVALS, REPORTERS}),
        ("rm .tackbox/*", {APPROVALS, REPORTERS}),
        ("cat .tackbox/./approvals", {APPROVALS}),
        ("rm -r .tackbox/./", {APPROVALS, REPORTERS}),
        ("cd .tackbox/.", {APPROVALS, REPORTERS}),
        ("cd .TACKBOX/./.", {APPROVALS, REPORTERS}),
        (r"cd .tackbox\.\.", {APPROVALS, REPORTERS}),
        ("ls .tackbox/..", set()),
        ("cat .tackbox/.x", set()),
        ("echo x >> ${x:-.gitattributes}", {ATTRIBUTES}),
        ("echo x >> ${x+.tackbox/approvals}", {APPROVALS}),
        ("cp x .gitattributes{,.orig}", {ATTRIBUTES}),
        ("echo x > .tackbox-dev/out", set()),
        ("cp .gitattributes.orig x", set()),
        ("vim .tackbox/../x", set()),
    ],
)
def test_a_gate_name_is_a_whole_path_component_in_any_case(text, gates):
    assert named_gates(text) == gates


@pytest.mark.parametrize(
    ("text", "gates"),
    [
        ("echo x > file@.gitattributes", ()),
        ("echo x > a-.gitattributes", ()),
        ("echo x > x%.tackbox/approvals", ()),
        ("echo x > \u00e9.gitattributes", ()),
        ("echo x > .gitattributes@x", ()),
        ("echo x > .tackbox/@x", ()),
        ("cp x .gitattributes{,.orig}", (ATTRIBUTES,)),
        ("dd if=x of=.gitattributes", (ATTRIBUTES,)),
        ("echo x > @(.gitattributes)", (ATTRIBUTES,)),
        ("rm -rf .tackbox*", (APPROVALS, REPORTERS)),
        ("sh -c 'echo x >.gitattributes'", (ATTRIBUTES,)),
    ],
)
def test_a_static_word_names_a_gate_file_by_its_value_components(text, gates):
    # The prefilter matches each of these; the core clears a longer file name.
    assert named_gates(text)
    assert check(text, shell=True).gates == gates


def _boundary_corpus() -> list[str]:
    """Each gate spelling with every printable ASCII character and a few
    case-folding letters on either side, in two letter cases."""
    neighbours = [*string.printable, "\u017f", "\u212a", "\u00e9"]
    corpus = []
    for spelling in (
        ".gitattributes", ".tackbox", ".tackbox/approvals", ".tackbox\\reporters", ".tackbox/x",
        ".tackbox/./approvals", ".tackbox/.", ".tackbox//./", ".tackbox/./.", ".tackbox/..", "${x:-.gitattributes}",
    ):
        for shown in (spelling, spelling.upper()):
            for neighbour in neighbours:
                corpus += [f"{neighbour}{shown}", f"{shown}{neighbour}", f"a {shown}{neighbour}x"]
    return corpus


@pytest.mark.skipif(shutil.which("node") is None, reason="no node on PATH")
def test_the_js_prefilter_finds_a_gate_name_exactly_where_the_core_does():
    corpus = [case["text"] for case in REPRODUCERS] + _boundary_corpus()
    script = (
        "const { namesGate } = require(process.argv[1]); let input = '';"
        " process.stdin.on('data', chunk => { input += chunk });"
        " process.stdin.on('end', () => process.stdout.write(JSON.stringify(JSON.parse(input).map(namesGate))))"
    )
    result = subprocess.run(
        ["node", "-e", script, str(PAYLOAD_JS)],
        input=json.dumps(corpus), capture_output=True, text=True, encoding="utf-8", check=True,
    )
    mismatches = [
        (text, js) for text, js in zip(corpus, json.loads(result.stdout)) if js != bool(named_gates(text))
    ]
    assert mismatches == []


def test_shell_text_that_does_not_parse_is_refused_with_the_parser_error():
    verdict = check("echo 'a quote left open >> .tackbox/approvals", shell=True)
    assert verdict.gates == (APPROVALS,)
    assert "reached EOF without closing quote" in verdict.unparsed


def test_a_gate_name_only_in_a_comment_or_in_another_name_passes():
    assert check("git status # then edit .gitattributes by hand", shell=True).gates == ()
    assert check('echo x > "notes".gitattributes', shell=True).gates == ()


def test_eval_code_that_names_a_gate_file_is_refused_whatever_it_does():
    assert check(f"print(open('{APPROVALS}').read())", shell=False).gates == (APPROVALS,)
    assert check("x = 1", shell=False).gates == ()
