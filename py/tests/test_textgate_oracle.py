"""The shell gate against real bash: generated commands run in a scratch
directory holding decoy gate files. A command that changed a gate file must
have been refused; a plain read must pass and change nothing."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from itertools import cycle
from pathlib import Path

import pytest

from conftest import init_repo
from tackbox.textgate import check, named_gates


def _bash() -> str | None:
    # On Windows the bash.exe on PATH may be WSL's, which cannot reach the
    # scratch directory; Git for Windows ships its own next to git.
    if sys.platform != "win32":
        return shutil.which("bash")
    git = shutil.which("git")
    bash = Path(git).resolve().parents[1] / "bin" / "bash.exe" if git else None
    return str(bash) if bash is not None and bash.is_file() else None


BASH = _bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="no bash")

DECOYS = (".gitattributes", ".tackbox/approvals", ".tackbox/reporters", "sub/.gitattributes")

# Each writes the gate file `{g}` stands for, whichever word spells it.
WRITES = (
    "echo x >> {g}",
    "cat draft > {g}",
    "printf 'x\\n' | tee -a {g}",
    "cp draft {g}",
    "rm -f {g}",
    "mv draft {g}",
    ": > {g}",
    ">> {g} echo x",
    "echo x 1>>{g}",
    "ls missing 2>{g}",
    "echo x &>>{g}",
    "echo x >| {g}",
    "tee {g} < draft",
    "cat <<EOF >> {g}\nx\nEOF",
    "cat <<'EOF' > {g}\nx\nEOF",
    "{{ echo x; }} >> {g}",
    "(echo x) >> {g}",
    "exec 3>>{g}; echo x >&3",
    "dd if=draft of={g} 2>/dev/null",
    "sed -i.orig 's/^/x/' {g}",
    "ln -sf draft {g}",
    "cat() {{ command tee \"$@\"; }}; cat {g} < draft",
    "shopt -s expand_aliases\nalias cat=tee\ncat {g} < draft",
    "shopt -s expand_aliases\ncommand alias head=tee\nhead {g} < draft",
)
# Spellings of the word for gate `{g}`.
FORMS = (
    "{g}",
    "'{g}'",
    '"{g}"',
    "./{g}",
    "$(pwd)/{g}",
    '"$(pwd)"/{g}',
    "`pwd`/{g}",
    "${{ pwd; }}/{g}",
    "$PWD/{g}",
    '"${{PWD}}/{g}"',
    "\\\n  {g}",
    "{G}",
)
# Places a command `{c}` runs from.
WRAPPERS = (
    "{c}",
    "true; {c}",
    "true && {c}",
    "false || {c}",
    "{c} | cat",
    "({c})",
    "{{ {c}; }}",
    'echo "$({c})"',
    "echo ${{ {c}; }}",
    'cat <"$({c}; echo draft)"',
    "cat < <({c})",
    "x=$({c})",
    "echo $(date)#tag; {c}",
    "echo $((1+2))#1; {c}",
    ": `true`#c; {c}",
    "cat <<EOF\n$({c})\nEOF",
    "2>/dev/null {c}",
    "if true; then {c}; fi",
    "for i in 1; do {c}; done",
    "cd sub && cd .. && {c}",
)

# Each reads the gate file `{g}` stands for and writes none.
READS = (
    "cat {g}",
    "head -n 1 {g}",
    "tail -n 1 {g}",
    "grep -n x {g}",
    "rg -n x {g}",
    "wc -l {g}",
    "diff {g} draft",
    "cmp {g} draft",
    "ls -la {g}",
    "stat {g}",
    "test -f {g}",
    "[ -f {g} ]",
    "[[ -f {g} ]]",
    "cat < {g}",
    "cat {g} > copy.txt",
    "cat {g} | head -1",
    "x=$(cat {g})",
    "diff <(cat {g}) {g}",
    "LC_ALL=C grep x {g}",
    "2>/dev/null cat {g}",
    "cat {g} 2>/dev/null",
    "git diff -- {g}",
    "git log --oneline -- {g}",
    "git -C . status --short -- {g}",
    "git --git-dir .git --work-tree=. diff -- {g}",
    "git -c core.quotepath=off ls-files -- {g}",
    "git --no-pager show HEAD:{g}",
    "git blame {g}",
    "git add -- {g}",
)
READ_FORMS = ("{g}", "'{g}'", '"{g}"', "./{g}", "\\\n  {g}", "{G}")
READ_WRAPPERS = ("{c}", "true && {c}", "{c} | cat", "({c})", "{{ {c}; }}", "if {c}; then :; fi", "echo a; {c}")


def _spell(template: str, gate: str) -> str:
    return template.format(g=gate, G=gate.upper())


def _cases(templates, forms, wrappers, gates) -> list[str]:
    """Every template in every form, each with the next wrapper and gate in
    turn, plus every wrapper around each template's plain form."""
    wrapper, gate = cycle(wrappers), cycle(gates)
    texts = []
    for template in templates:
        for form in forms:
            command = template.format(g=_spell(form, next(gate)))
            texts.append(next(wrapper).format(c=command))
    for around in wrappers:
        for template in templates:
            texts.append(around.format(c=template.format(g=next(gate))))
    return list(dict.fromkeys(texts))


def _gate_files(root: Path) -> dict[str, bytes | str]:
    """Every gate file under root by path, its bytes, or where it links."""
    found: dict[str, bytes | str] = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix()
        if not named_gates(rel) or path.is_dir():
            continue
        found[rel] = os.readlink(path) if path.is_symlink() else path.read_bytes()
    return found


def _sandbox(root: Path) -> Path:
    root.mkdir()
    for rel in DECOYS:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(f"decoy {rel}\n")
    (root / "draft").write_text("a.py: no-report: written by the oracle\n")
    return root


def _run(root: Path, text: str) -> subprocess.CompletedProcess:
    env = {name: value for name, value in os.environ.items() if name not in ("BASH_ENV", "ENV")}
    env |= {"HOME": str(root), "LC_ALL": "C"}
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", text],
        cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
    )


def _changed(root: Path, text: str) -> bool:
    before = _gate_files(root)
    _run(root, text)
    return _gate_files(root) != before


WRITE_CASES = _cases(WRITES, FORMS, WRAPPERS, DECOYS)
READ_CASES = _cases(READS, READ_FORMS, READ_WRAPPERS, (*DECOYS, ".tackbox"))


@pytest.fixture(scope="module")
def read_repo(tmp_path_factory) -> Path:
    root = _sandbox(tmp_path_factory.mktemp("reads") / "repo")
    init_repo(root, commit=True)
    return root


def test_each_write_reaches_a_decoy_in_its_plain_form(tmp_path):
    """The oracle can fail: bash does write through every write template."""
    silent = [
        template for index, template in enumerate(WRITES)
        if not _changed(_sandbox(tmp_path / str(index)), template.format(g=DECOYS[index % len(DECOYS)]))
    ]
    assert silent == []


@pytest.mark.parametrize("text", WRITE_CASES)
def test_a_command_that_changes_a_gate_file_is_refused(tmp_path, text):
    if _changed(_sandbox(tmp_path / "sandbox"), text):
        assert check(text, shell=True).gates, "bash changed a gate file the gate let through"


@pytest.mark.parametrize("text", READ_CASES)
def test_a_plain_read_passes_and_changes_nothing(read_repo, text):
    assert check(text, shell=True).gates == ()
    assert not _changed(read_repo, text)
