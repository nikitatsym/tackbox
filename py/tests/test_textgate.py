"""The text gate: which gate files a bash or eval call's text may write."""

from __future__ import annotations

import pytest

from tackbox.textgate import written_gates

APPROVALS = (".tackbox/approvals",)


@pytest.mark.parametrize(
    "command",
    [
        "echo 'a.py: no-report: retried upstream' >> .tackbox/approvals",
        # An unquoted `#` inside a word is no comment: the redirection still counts.
        "printf '%s\\n' a.py#run: no-report: retried upstream >> .tackbox/approvals",
        "tackbox approvals --draft >> .tackbox/approvals",
        "tackbox approvals --draft | tee -a .tackbox/approvals",
        "cat >> .tackbox/approvals <<'EOF'\na.py: no-report: retried upstream\nEOF",
        "python3 - <<'EOF'\nopen('.tackbox/approvals', 'a').write(\"it's approved\\n\")\nEOF",
        "python3 -c \"open('.tackbox/approvals', 'a').write('x')\"",
        "sed -i '$a a.py: no-report: retried upstream' .tackbox/approvals",
        "cp /tmp/draft .tackbox/approvals",
        "rm .tackbox/approvals",
        "git checkout other -- .tackbox/approvals",
        "git diff --output .tackbox/approvals",
        'f=.tackbox/approvals; echo x >> "$f"',
        'echo "$(echo x >> .tackbox/approvals)"',
        "tee >(cat >> .tackbox/approvals) < /dev/null",
        "echo 'a quote left open >> .tackbox/approvals",
    ],
)
def test_a_shell_write_to_the_manifest_is_refused(command):
    assert written_gates(command, shell=True) == APPROVALS


def test_a_shell_write_names_each_gate_file_it_may_reach():
    assert written_gates("cd .tackbox && echo x >> approvals", shell=True) == (
        ".tackbox/approvals",
        ".tackbox/reporters",
    )
    assert written_gates("echo 'gen/** linguist-generated' >> gen/.gitattributes", shell=True) == (
        ".gitattributes",
    )


@pytest.mark.parametrize(
    "command",
    [
        "cat .tackbox/approvals",
        "git diff -- .tackbox/approvals .gitattributes",
        "git -C /repo log -p .tackbox/approvals | head -20",
        "git show HEAD:.tackbox/approvals > /tmp/before",
        "grep -n no-report .tackbox/approvals && wc -l .tackbox/reporters",
        "rg -n '\\.tackbox/approvals' py/",
        "x=$(cat .tackbox/approvals)",
        "if grep -q retried .tackbox/approvals; then echo yes; fi",
        "LC_ALL=C diff <(git show HEAD:.gitattributes) .gitattributes",
        "git add .tackbox/approvals && git commit -m 'Approve a marker in .tackbox/approvals'",
        "ls -la .tackbox",
    ],
)
def test_a_plain_shell_read_passes(command):
    assert written_gates(command, shell=True) == ()


@pytest.mark.parametrize(
    "command",
    ["tackbox approvals --draft", "git diff", "echo x > .tackbox-dev/out", "python3 dev.py check"],
)
def test_shell_text_that_names_no_gate_file_passes(command):
    assert written_gates(command, shell=True) == ()


def test_eval_code_that_names_a_gate_file_is_refused_whatever_it_does():
    write = "from pathlib import Path\nPath('.tackbox/approvals').write_text(entry)"
    assert written_gates(write, shell=False) == APPROVALS
    assert written_gates("print(open('.tackbox/approvals').read())", shell=False) == APPROVALS
    assert written_gates("x = 1", shell=False) == ()
