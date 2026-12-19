"""Gate files a bash or eval call may write, read from the call's text.

The edit path sees a gate file's full new text before it lands; a shell command
or eval code writes unseen. The hook reads the call's text instead, a guardrail
on literal names, not a security boundary. A name counts as a whole path
component in any letter case: the approval manifest, the reporters file, the
`.tackbox` directory that holds them (as the last component, before a glob, or
followed by `.` components), and any `.gitattributes`. Other files inside
`.tackbox` are not gate files.

Eval code that names one is refused whatever it does. Shell text that names one
is parsed as Bash by erclint (mvdan.cc/sh) and passes only when every command
naming one is a plain read: a reader or a read-only git subcommand whose
arguments name it as static words, with no executable expansion in its
redirections, no output redirection, here-document, or here-string naming it,
in text that cannot give a reader another meaning. Text that does not parse
is refused.

A static word names a gate file by its value's components. A word with an
expansion names every gate file written in it, a parameter expansion's
alternative or an ANSI-C quote included: its value is not computed, so a name
it may expand to is never dropped.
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
PLAIN_READS = f"{', '.join(_READERS)}, [[ ]], and git {', '.join(_GIT_READERS)}"
# git options before the subcommand, with and without a value.
_GIT_VALUED = ("-C", "-c", "--git-dir", "--work-tree", "--namespace")
_GIT_FLAGS = frozenset({
    "--no-pager", "-P", "-p", "--paginate", "--bare", "--no-replace-objects", "--literal-pathspecs",
    "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs", "--no-optional-locks", "--no-advice",
})
# Variables a plain read may set before its command name.
_ENVIRONMENT = re.compile(r"LANG|LANGUAGE|LC_[A-Z]+|TZ|NO_COLOR|TERM|COLUMNS")

# Commands that can give a reader name another meaning for the rest of the text.
_REDEFINERS = frozenset({"alias", "eval", "source", ".", "trap", "hash"})


def _gate_pattern(before: str, after: str) -> re.Pattern[str]:
    """Gate names as whole path components, where `before` and `after` are the
    character classes a component continues through on each side; a `.`
    component after `.tackbox` is skipped."""
    dot = rf"[/\\]+\.(?![{after}])"
    return re.compile(
        rf"(?<![{before}])(?:(\.gitattributes)|\.tackbox(?:{dot})*[/\\]+(?:(approvals)|(reporters))"
        rf"|(\.tackbox)(?=(?:{dot})*[/\\]*(?![{after}]|[/\\])))(?![{after}])",
        re.IGNORECASE | re.ASCII,
    )


# In free text a component continues through name characters only, and leftward
# not through `-`, `+`, or `~`, which end a parameter expansion's operator
# (`${x:-.gitattributes}`). The same pattern, flags included, is GATE_NAME in
# js/omp/payload.js: that prefilter and this one agree on which text names a
# gate file.
_GATE_NAME = _gate_pattern(r"0-9A-Za-z_.", r"0-9A-Za-z_.~+\-")
# In a static word's value only what ends a path, a glob, a brace list, an
# option value, or a token of program text ends a component: `file@.gitattributes`
# is one file name. Every such character ends a free-text component too.
_SEPARATED = r"^\s/\\:=,;|&<>()\[\]{}*?'\"`$"
_STATIC_NAME = _gate_pattern(_SEPARATED, _SEPARATED)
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


def _word_names(word: dict) -> frozenset[str]:
    """The gate files a word names: a static word by its value; any other by
    every name in its value, each expansion there cut to `/`, or written in its
    source."""
    if word["static"]:
        return _names(_STATIC_NAME, word["text"])
    return named_gates(word["text"]) | named_gates(word["source"])


def check(text: str, *, shell: bool) -> Verdict:
    """The gate files a call's text may write: for eval every one it names, for
    shell text those a command names outside a plain read."""
    named = named_gates(text)
    if not named or not shell:
        return Verdict(tuple(sorted(named)))
    reply = _parse(text)
    if "error" in reply:
        return Verdict(tuple(sorted(named)), reply["error"])
    redefines = _redefines(reply)
    unread: set[str] = set()
    for command in reply["commands"]:
        gates = _command_gates(command)
        if gates and (redefines or not _plain_read(command)):
            unread |= gates
    return Verdict(tuple(sorted(unread)))


def _redefines(reply: dict) -> bool:
    """Whether the text can give a reader another meaning: it declares a
    function, runs a command that can define one or an alias, or runs a
    command whose name is not static."""
    if reply["functions"]:
        return True
    for command in reply["commands"]:
        words = command["words"] if command["kind"] == "call" else []
        while words and words[0]["static"] and words[0]["text"] in ("command", "builtin"):
            words = words[1:]
            while words and words[0]["static"] and words[0]["text"].startswith("-"):
                words = words[1:]
        if words and (not words[0]["static"] or words[0]["text"] in _REDEFINERS):
            return True
    return False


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


def _command_gates(command: dict) -> frozenset[str]:
    words = [*command["words"], *(word for assign in command["assigns"] for word in assign["words"])]
    # A here-document's delimiter is no path; its body is.
    words.extend(redirect.get("body") or redirect["word"] for redirect in command["redirs"])
    return frozenset().union(*map(_word_names, words))


def _plain_read(command: dict) -> bool:
    """Whether a command that names a gate file only reads it."""
    if command["kind"] == "other" or not _plain_redirections(command["redirs"]):
        return False
    words = command["words"]
    if command["kind"] == "test":
        return all(word["static"] for word in words if _word_names(word))
    if not words or not words[0]["static"] or not all(_plain_assignment(a) for a in command["assigns"]):
        return False
    name, args = words[0]["text"], words[1:]
    if name == "git":
        return _git_reads(args)
    if name not in _READERS:
        return False
    if name == "rg" and not all(
        word["static"] and word["text"] != "--pre" and not word["text"].startswith("--pre=") for word in args
    ):
        return False
    return all(word["static"] for word in args if _word_names(word))


def _plain_redirections(redirects: list[dict]) -> bool:
    """No redirection runs a command or names a gate file, except an input
    redirection from a static path."""
    for redirect in redirects:
        word, body = redirect["word"], redirect.get("body")
        if word["exec"] or (body is not None and body["exec"]):
            return False
        if redirect["op"] == "<":
            if not word["static"] and _word_names(word):
                return False
        elif _word_names(body or word):
            return False
    return True


def _plain_assignment(assign: dict) -> bool:
    return (
        assign["plain"]
        and _ENVIRONMENT.fullmatch(assign["name"]) is not None
        and all(word["static"] and not _word_names(word) for word in assign["words"])
    )


def _git_reads(args: list[dict]) -> bool:
    """Whether git arguments run a read-only subcommand: static words, known
    global options naming no gate file, and no `--output`."""
    if not all(word["static"] for word in args):
        return False
    texts = [word["text"] for word in args]
    index = 0
    while index < len(texts) and texts[index].startswith("-"):
        option = texts[index]
        valued = option in _GIT_VALUED
        if not valued and option not in _GIT_FLAGS and option.split("=", 1)[0] not in _GIT_VALUED[2:]:
            return False
        end = index + 2 if valued else index + 1
        if end > len(texts) or any(_word_names(word) for word in args[index:end]):
            return False
        index = end
    return (
        index < len(texts)
        and texts[index] in _GIT_READERS
        and not any(text == "--output" or text.startswith("--output=") for text in texts[index + 1 :])
    )
