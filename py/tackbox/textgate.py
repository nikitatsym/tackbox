"""Gate files a bash or eval call may write, read from the call's text.

The edit path sees a gate file's full new text before it lands; a shell command
or eval code writes unseen. The hook reads the call's text instead, a hint on
literal names, not a security boundary. A name counts as a whole path
component in any letter case: the approval manifest, the reporters file, the
`.tackbox` directory that holds them (as the last component, before a glob, or
followed by `.` components), and any `.gitattributes`. Other files inside
`.tackbox` are not gate files.

Eval code that names one is refused whatever it does. Shell text that names one
is parsed as Bash by erclint (mvdan.cc/sh) and passes only when it is plainly
reads: simple commands in lists and pipes, each a reader or a read-only git
subcommand, with no parameter or arithmetic expansion, command or process
substitution, extended glob, or here-document, and no redirection but `<`
naming a gate file; plain globs, tildes and braces pass. Anything else that
names one is refused, text that does not parse included.
"""

from __future__ import annotations

import functools
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import approvals, engines, proc, reporters
from .source_set import ATTRIBUTES_FILENAME

# Commands that read the files they name and write none.
_READERS = ("cat", "head", "tail", "grep", "rg", "wc", "diff", "cmp", "ls", "stat", "test", "[")
# git subcommands that leave the worktree's files alone, `--output` aside.
_GIT_READERS = ("diff", "log", "show", "blame", "status", "ls-files", "add", "commit")
PLAIN_READS = f"{', '.join(_READERS)}, and git {', '.join(_GIT_READERS)}"
# git options before the subcommand that take the next word as their value.
_GIT_VALUED = ("-C", "-c", "--git-dir", "--work-tree", "--namespace")


def _gate_pattern(continues: str) -> re.Pattern[str]:
    """Gate names as whole path components, where `continues` is the character
    class a component continues through; a `.` component after `.tackbox` is
    skipped."""
    dot = rf"[/\\]+\.(?![{continues}])"
    return re.compile(
        rf"(?<![{continues}])(?:(\.gitattributes)|\.tackbox(?:{dot})*[/\\]+(?:(approvals)|(reporters))"
        rf"|(\.tackbox)(?=(?:{dot})*[/\\]*(?![{continues}]|[/\\])))(?![{continues}])",
        re.IGNORECASE | re.ASCII,
    )


# In free text a component continues through name characters only. The same
# pattern, flags included, is GATE_NAME in js/omp/payload.js: that prefilter and
# this one agree on which text names a gate file.
_GATE_NAME = _gate_pattern(r"0-9A-Za-z_.~+\-")
# In a static word's value only what ends a path, a glob, a brace list, an
# option value, or a token of program text ends a component: `file@.gitattributes`
# is one file name. Every such character ends a free-text component too.
_STATIC_NAME = _gate_pattern(r"^\s/\\:=,;|&<>()\[\]{}*?'\"`$")
_GROUP_GATES = (
    frozenset({ATTRIBUTES_FILENAME}),
    frozenset({approvals.FILENAME}),
    frozenset({reporters.FILENAME}),
    frozenset({approvals.FILENAME, reporters.FILENAME}),
)
_TACKBOX_ROOT = Path(__file__).resolve().parents[2]


class ShellParserError(RuntimeError):
    """erclint could not run or answer for shell text."""


@dataclass(frozen=True)
class Verdict:
    """The gate files a call may write, sorted; the call is refused when any.
    ``unparsed`` is the parser's error when the text is not Bash."""

    gates: tuple[str, ...] = ()
    unparsed: str = ""


def named_gates(text: str) -> frozenset[str]:
    """Every gate file the text names."""
    return _names(_GATE_NAME, text)


def _names(pattern: re.Pattern[str], text: str) -> frozenset[str]:
    return frozenset().union(*(_GROUP_GATES[match.lastindex - 1] for match in pattern.finditer(text)))


def check(text: str, *, shell: bool) -> Verdict:
    """The gate files a call's text may write: for eval every one it names; for
    shell text that is not plainly reads every one it names, which simple
    commands do by their words' path components."""
    named = named_gates(text)
    if not named or not shell:
        return Verdict(tuple(sorted(named)))
    reply = _parse(text)
    if "error" in reply:
        return Verdict(tuple(sorted(named)), reply["error"])
    if not reply["simple"]:
        return Verdict(tuple(sorted(named)))
    commands = reply["commands"]
    if all(map(_reads, commands)):
        return Verdict()
    words = (word for command in commands for word in command["words"] + [r["word"] for r in command["redirs"]])
    return Verdict(tuple(sorted(frozenset().union(*(_names(_STATIC_NAME, word) for word in words)))))


def _reads(command: dict) -> bool:
    """Whether a simple command is a reader or a read-only git subcommand and
    no redirection but `<` names a gate file."""
    words = command["words"]
    if not words or any(r["op"] != "<" and _names(_STATIC_NAME, r["word"]) for r in command["redirs"]):
        return False
    return _git_reads(words[1:]) if words[0] == "git" else words[0] in _READERS


def _git_reads(args: list[str]) -> bool:
    """Whether git arguments run a read-only subcommand, after any global
    options, without `--output`."""
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in _GIT_VALUED else 1
    return (
        index < len(args)
        and args[index] in _GIT_READERS
        and not any(arg == "--output" or arg.startswith("--output=") for arg in args[index + 1 :])
    )


def _parse(text: str) -> dict:
    """erclint's -shell-syntax reply for the text: its commands or its parse error."""
    binary = _parser()
    try:
        # JSON lets a host send a lone surrogate; the parser takes it as bytes.
        result = proc.run_bytes(
            [str(binary), "-shell-syntax"],
            input=text.encode(proc.ENCODING, errors="surrogatepass"),
            capture_output=True,
        )
    except (OSError, subprocess.SubprocessError, proc.ChildStreamError) as e:
        raise ShellParserError(f"cannot run {binary}: {e}") from e
    stderr = proc.decode(result.stderr).strip()
    if result.returncode != 0:
        raise ShellParserError(f"{binary} -shell-syntax exited {result.returncode}: {stderr}")
    try:
        reply = json.loads(proc.decode(result.stdout))
    except json.JSONDecodeError as e:
        raise ShellParserError(f"{binary} -shell-syntax wrote no JSON: {e}") from e
    if not isinstance(reply, dict):
        raise ShellParserError(f"{binary} -shell-syntax wrote {type(reply).__name__}, not an object")
    return reply


def _parser() -> Path:
    if engines.is_hermetic():
        return engines._hermetic_erclint_bin("erclint")
    return _built_parser()


@functools.cache
def _built_parser() -> Path:
    try:
        return engines._built_go_binary(_TACKBOX_ROOT, "erclint")
    except (OSError, subprocess.CalledProcessError) as e:
        raise ShellParserError(f"cannot build erclint: {e}") from e
