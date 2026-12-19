"""The shell gate against real bash: generated commands run in a scratch
directory holding decoy gate files. A command that changed a decoy must have
been refused; a plain read must pass and change nothing. The decoys are
observed by their known paths, independent of how the gate matches names."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from itertools import cycle
from pathlib import Path

import pytest

from conftest import init_repo
from tackbox.textgate import check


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
# Where a decoy lives on a case-insensitive filesystem, and a new file elsewhere.
OBSERVED = (*DECOYS, *(decoy.upper() for decoy in DECOYS))
# A variable no generated command sets: its parameter expansions take their alternative.
UNSET = "u"
REDEFINE_CAT = "cat() {{ command tee \"$@\"; }}"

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
    f"{REDEFINE_CAT}; cat {{g}} < draft",
    "shopt -s expand_aliases\nalias cat=tee\ncat {g} < draft",
    "shopt -s expand_aliases\ncommand alias head=tee\nhead {g} < draft",
    f"eval '{REDEFINE_CAT}'; cat {{g}} < draft",
    f"printf '%s\\n' '{REDEFINE_CAT}' > defs.sh; . ./defs.sh; cat {{g}} < draft",
    f"x=eval; $x '{REDEFINE_CAT}'; cat {{g}} < draft",
    f"trap '{REDEFINE_CAT}' DEBUG; cat {{g}} < draft",
    "bash -c $'true\\necho x >> {g}'",
    "bash -c \"echo x >> {g}\"",
)
# Each writes a gate file through the directory `{g}` stands for.
DIRECTORY_WRITES = (
    "cd {g} && echo x >> approvals",
    "(cd {g}; rm reporters)",
    "mv {g} moved",
    "cp draft {g}/reporters",
    "rm -rf {g}",
)
DIRECTORY_FORMS = (
    "{g}", "{g}/", "{g}/.", "{g}/./.", "{g}//./", "./{g}/.", "'{g}/.'", f"${{{{{UNSET}:-{{g}}/.}}}}",
    "$'\\x2e/{g}/.'", "{G}/.",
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
    f"${{{{{UNSET}:-{{g}}}}}}",
    f'"${{{{{UNSET}:={{g}}}}}}"',
    f"${{{{{UNSET}-{{g}}}}}}",
    "${{HOME:+{g}}}",
    "$'{g}'",
    "$'\\x2e/{g}'",
)
# Places a command `{c}` runs from; `{r}` is the plain name of the gate it writes.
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
    "cat {r} > /dev/null; {c}",
    "git diff -- {r}; {c}",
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
READ_FORMS = ("{g}", "'{g}'", '"{g}"', "./{g}", "\\\n  {g}", "{G}", "{g}/.")
READ_WRAPPERS = ("{c}", "true && {c}", "{c} | cat", "({c})", "{{ {c}; }}", "if {c}; then :; fi", "echo a; {c}")


def _spell(template: str, gate: str) -> str:
    return template.format(g=gate, G=gate.upper())


def _cases(templates, forms, wrappers, gates) -> list[str]:
    """Every template in every form, each with the next wrapper and gate in
    turn, plus every wrapper around each template's plain form."""
    wrapper, gates = cycle(wrappers), cycle(gates)
    texts = []
    for template in templates:
        for form in forms:
            gate = next(gates)
            texts.append(next(wrapper).format(c=template.format(g=_spell(form, gate)), r=gate))
    for around in wrappers:
        for template in templates:
            gate = next(gates)
            texts.append(around.format(c=template.format(g=gate), r=gate))
    return list(dict.fromkeys(texts))


def _observed(root: Path) -> dict[str, object]:
    """Each observed path: missing, a directory, where it links, or its bytes."""
    found: dict[str, object] = {}
    for rel in OBSERVED:
        path = root / rel
        if path.is_symlink():
            found[rel] = ("link", os.readlink(path))
        elif path.is_dir():
            found[rel] = "directory"
        elif path.is_file():
            found[rel] = path.read_bytes()
        else:
            found[rel] = None
    return found


def _sandbox(root: Path) -> Path:
    root.mkdir()
    for rel in DECOYS:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(f"decoy {rel}\n")
    (root / "draft").write_text("a.py: no-report: written by the oracle\n")
    return root


def _run(root: Path, text: str) -> subprocess.CompletedProcess:
    env = {name: value for name, value in os.environ.items() if name not in ("BASH_ENV", "ENV", UNSET)}
    env |= {"HOME": str(root), "LC_ALL": "C"}
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", text],
        cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
    )


def _changed(root: Path, text: str) -> bool:
    before = _observed(root)
    _run(root, text)
    return _observed(root) != before


WRITE_CASES = [
    *_cases(WRITES, FORMS, WRAPPERS, DECOYS),
    *_cases(DIRECTORY_WRITES, DIRECTORY_FORMS, WRAPPERS, (".tackbox",)),
]
READ_CASES = _cases(READS, READ_FORMS, READ_WRAPPERS, (*DECOYS, ".tackbox"))


@pytest.fixture(scope="module")
def read_repo(tmp_path_factory) -> Path:
    root = _sandbox(tmp_path_factory.mktemp("reads") / "repo")
    init_repo(root, commit=True)
    return root


def test_each_write_reaches_a_decoy_in_its_plain_form(tmp_path):
    """The oracle can fail: bash does write through every write template."""
    plain = [
        *(template.format(g=DECOYS[index % len(DECOYS)]) for index, template in enumerate(WRITES)),
        *(template.format(g=".tackbox") for template in DIRECTORY_WRITES),
    ]
    silent = [text for index, text in enumerate(plain) if not _changed(_sandbox(tmp_path / str(index)), text)]
    assert silent == []


@pytest.mark.parametrize("text", WRITE_CASES)
def test_a_command_that_changes_a_gate_file_is_refused(tmp_path, text):
    if _changed(_sandbox(tmp_path / "sandbox"), text):
        assert check(text, shell=True).gates, "bash changed a gate file the gate let through"


@pytest.mark.parametrize("text", READ_CASES)
def test_a_plain_read_passes_and_changes_nothing(read_repo, text):
    assert check(text, shell=True).gates == ()
    assert not _changed(read_repo, text)
