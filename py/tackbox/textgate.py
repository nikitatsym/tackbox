"""Gate files a bash or eval call may write, read from the call's text.

The edit path sees a gate file's full new text before it lands; a shell command
or eval code writes unseen. The hook reads the call's text instead. A call that
names a gate file - the approval manifest, the reporters file, any
`.gitattributes`, or the `.tackbox` directory that holds the first two - is
refused unless every shell command that names one is a plain read: a known
reader or a git subcommand that leaves the worktree alone, with no redirection
into the file, no command substitution around the name, and no heredoc or
here-string that carries it. Eval code is not classified: any naming refuses.

A guardrail on literal names: a write that reaches a gate file without naming
it (a glob, a recursive search-and-replace, a checkout, a script file, a name
built at run time, a path piped out of a read) is not seen.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import approvals, reporters
from .source_set import ATTRIBUTES_FILENAME

# Commands that read the files they name and write none: any word may name a gate file.
_READERS = ("cat", "head", "tail", "grep", "rg", "wc", "diff", "cmp", "ls", "stat", "test")
# git subcommands that leave the worktree's files alone, `--output` aside.
_GIT_READERS = ("diff", "log", "show", "blame", "status", "ls-files", "add", "commit")
PLAIN_READS = f"{', '.join(_READERS)}, and git {', '.join(_GIT_READERS)}"

# Words a command may start with before its name.
_RESERVED = frozenset({"!", "{", "if", "then", "elif", "else", "do", "while", "until", "time"})
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")

_OPERATORS = tuple(sorted(
    {"\n", ";", "&", "|", "(", ")", "<", ">", "&&", "||", ";;", ";&", "|&", ">>", ">|", ">&",
     "<&", "<>", "&>", "&>>", "<<", "<<-", "<<<", "<(", ">(", "$("},
    key=len,
    reverse=True,
))
_OPENERS = frozenset({"(", "$(", "<(", ">("})
_WRITES = frozenset({">", ">>", ">|", ">&", "&>", "&>>", "<>"})
_HEREDOCS = frozenset({"<<", "<<-"})
_HERE_STRING = "<<<"
_REDIRECTIONS = _WRITES | _HEREDOCS | {"<", "<&", _HERE_STRING}
_WORD_END = frozenset(" \t\r\n;&|()<>")
_DOUBLE_QUOTED_ESCAPE = re.compile(r'\\([$`"\\\n])')


def _gate_spellings() -> dict[str, frozenset[str]]:
    """Each spelling that names gate files, with the files it names: a gate file
    itself, or a directory above one, which names every gate file inside."""
    spellings: dict[str, set[str]] = {ATTRIBUTES_FILENAME: {ATTRIBUTES_FILENAME}}
    for gate in (approvals.FILENAME, reporters.FILENAME):
        parts = gate.split("/")
        for depth in range(1, len(parts) + 1):
            spellings.setdefault("/".join(parts[:depth]), set()).add(gate)
    return {spelling: frozenset(gates) for spelling, gates in spellings.items()}


_SPELLINGS = _gate_spellings()
# Longest spelling first, so a file wins over its directory; a name character
# after it spells another name (`.tackbox-dev`, `.gitattributes.orig`).
_NAMED = re.compile(
    "(" + "|".join(map(re.escape, sorted(_SPELLINGS, key=len, reverse=True))) + r")(?![\w.-])"
)


def written_gates(text: str, *, shell: bool) -> tuple[str, ...]:
    """The gate files a call's text may write, sorted: every one it names, or for
    shell text only those named outside a plain read. Shell text that cannot be
    split (a quote left open) counts every name."""
    named = _named(text)
    if named and shell:
        tokens = _tokens(text)
        if tokens is not None:
            named = _unread(tokens)
    return tuple(sorted(named))


def _named(text: str) -> frozenset[str]:
    return frozenset().union(*(_SPELLINGS[match.group(1)] for match in _NAMED.finditer(text)))


# -- splitting shell text ---------------------------------------------------


@dataclass(frozen=True)
class _Word:
    text: str  # quoting removed
    live: bool = False  # holds a command substitution the shell runs
    stdin: bool = False  # a heredoc body: the command's input, not an argument


def _tokens(text: str) -> list[str | _Word] | None:
    """Shell operators and words in order, each heredoc body as a word after its
    delimiter; None when a quote is left open."""
    tokens: list[str | _Word] = []
    heredocs: list[tuple[int, str, bool, bool]] = []  # body index, delimiter, strip tabs, quoted
    i = 0
    while i < len(text):
        char = text[i]
        if char in " \t\r":
            i += 1
        elif char == "#":
            newline = text.find("\n", i)
            i = len(text) if newline < 0 else newline
        elif (operator := next((op for op in _OPERATORS if text.startswith(op, i)), None)) is not None:
            tokens.append(operator)
            i += len(operator)
            if operator == "\n" and heredocs:
                i = _heredoc_bodies(text, i, heredocs, tokens)
        else:
            read = _word(text, i)
            if read is None:
                return None
            word, end = read
            if tokens and tokens[-1] in _HEREDOCS:
                quoted = any(mark in text[i:end] for mark in "'\"\\")
                heredocs.append((len(tokens) + 1, word.text, tokens[-1] == "<<-", quoted))
            tokens.append(word)
            i = end
    return tokens


def _word(text: str, i: int) -> tuple[_Word, int] | None:
    """One word from `i` with its quoting removed, and the index after it; None
    when a quote is left open."""
    out: list[str] = []
    live = False
    while i < len(text) and text[i] not in _WORD_END and not text.startswith("$(", i):
        char = text[i]
        if char == "\\":
            out.append(text[i + 1 : i + 2].replace("\n", ""))
            i += 2
            continue
        if char not in "'\"`":
            out.append(char)
            i += 1
            continue
        end = _closing(text, i)
        if end < 0:
            return None
        inner = text[i + 1 : end]
        if char == "'":
            out.append(inner)
        elif char == '"':
            live = live or "$(" in inner or "`" in inner
            out.append(_DOUBLE_QUOTED_ESCAPE.sub(lambda m: m.group(1).replace("\n", ""), inner))
        else:
            live = True
            out.append(text[i : end + 1])
        i = end + 1
    return _Word("".join(out), live), i


def _closing(text: str, start: int) -> int:
    """The index of the quote closing the one at `start`, or -1. Single quotes
    take no escapes; double quotes and backquotes skip a backslashed character."""
    quote = text[start]
    i = start + 1
    while i < len(text):
        if text[i] == "\\" and quote != "'":
            i += 2
        elif text[i] == quote:
            return i
        else:
            i += 1
    return -1


def _heredoc_bodies(
    text: str, i: int, heredocs: list[tuple[int, str, bool, bool]], tokens: list[str | _Word]
) -> int:
    """Insert the pending heredocs' bodies, read from line start `i`, after their
    delimiters; return the index after the last body."""
    for inserted, (index, delimiter, strip_tabs, quoted) in enumerate(heredocs):
        lines: list[str] = []
        while i < len(text):
            newline = text.find("\n", i)
            end = len(text) if newline < 0 else newline
            line, i = text[i:end], end + 1
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
            lines.append(line)
        body = "\n".join(lines)
        live = not quoted and ("$(" in body or "`" in body)
        tokens.insert(index + inserted, _Word(body, live, stdin=True))
    heredocs.clear()
    return i


# -- reading the commands ---------------------------------------------------


@dataclass
class _Command:
    """One simple command: its words, write-redirection targets, and input text."""

    words: list[_Word] = field(default_factory=list)
    written: list[_Word] = field(default_factory=list)
    stdin: list[_Word] = field(default_factory=list)


def _unread(tokens: list[str | _Word]) -> frozenset[str]:
    """The gate files named outside a plain read, over every simple command,
    those inside a substitution or subshell included."""
    gates: set[str] = set()
    enclosing: list[_Command] = []
    command = _Command()
    redirection: str | None = None
    for token in tokens:
        if isinstance(token, _Word):
            if token.stdin or redirection == _HERE_STRING:
                command.stdin.append(token)
            elif redirection in _WRITES:
                command.written.append(token)
            elif redirection is None:
                command.words.append(token)
            redirection = None
        elif token in _REDIRECTIONS:
            redirection = token
        elif token in _OPENERS:
            redirection = None
            enclosing.append(command)
            command = _Command()
        else:
            redirection = None
            gates |= _unread_in(command)
            command = enclosing.pop() if token == ")" and enclosing else _Command()
    for rest in (command, *enclosing):
        gates |= _unread_in(rest)
    return frozenset(gates)


def _unread_in(command: _Command) -> set[str]:
    """The gate files one simple command names, unless it reads them plainly."""
    named = [_named(word.text) for word in command.words]
    elsewhere = [_named(word.text) for word in (*command.written, *command.stdin)]
    gates = set().union(*named, *elsewhere)
    if not gates:
        return set()
    plain = (
        not any(elsewhere)
        and not any(word.live and names for word, names in zip(command.words, named))
        and _reads(command.words)
    )
    return set() if plain else gates


def _reads(words: list[_Word]) -> bool:
    """Whether a command is a reader or a git subcommand that leaves the worktree
    alone, after leading reserved words and variable assignments; an assignment
    that names a gate file is not a read."""
    args = [word.text for word in words]
    start = 0
    while start < len(args) and (args[start] in _RESERVED or _ASSIGNMENT.match(args[start])):
        if _named(args[start]):
            return False
        start += 1
    if start == len(args):
        return False
    if args[start] in _READERS:
        return True
    return args[start] == "git" and _git_reads(args[start + 1 :])


def _git_reads(args: list[str]) -> bool:
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in ("-C", "-c") else 1
    return (
        index < len(args)
        and args[index] in _GIT_READERS
        and not any(arg == "--output" or arg.startswith("--output=") for arg in args[index + 1 :])
    )
