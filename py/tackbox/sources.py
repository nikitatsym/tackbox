"""Classify worktree files and Git blobs from the same bounded prefix."""

from __future__ import annotations

import codecs
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path

BASH = "bash"
POSIX = "posix"
POWERSHELL = "powershell"

# Rules that report a file no other rule could check.
SHELL_SYNTAX = "SH001"
PWSH_UNCHECKED = "PS000"

# Linux reads at most 256 bytes of a shebang line; UTF-16 doubles them.
HEAD_BYTES = 512

_SHELL_EXTS = frozenset({".sh", ".bash"})
_POWERSHELL_EXTS = frozenset({".ps1", ".psm1"})
_UTF16_BOMS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
_INTERPRETERS = {"bash": BASH, "sh": POSIX, "dash": POSIX}
_ENV_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")


@dataclass(frozen=True)
class Scope:
    """A half-open byte range in the UTF-8 encoding of the decoded text."""

    start: int
    end: int
    name: str | None  # None: an anonymous body


@dataclass(frozen=True)
class Comment:
    start: int
    line: int
    text: str


@dataclass(frozen=True)
class Outline:
    scopes: tuple[Scope, ...]
    comments: tuple[Comment, ...]


def _suffix(rel: str) -> str:
    return posixpath.splitext(rel.replace("\\", "/"))[1]


def reads_head(rel: str) -> bool:
    suffix = _suffix(rel)
    return suffix == "" or suffix in _SHELL_EXTS


def language(rel: str, head: bytes) -> str | None:
    """Pass at least HEAD_BYTES or the whole file if shorter. None means no script checks."""
    suffix = _suffix(rel)
    if suffix.lower() in _POWERSHELL_EXTS:
        return POWERSHELL
    if not reads_head(rel):
        return None
    line = _first_line(head)
    if line.startswith("#!"):
        return _interpreter_language(line[2:])
    return BASH if suffix else None


def file_language(root: Path, rel: str) -> str | None:
    if not reads_head(rel):
        return language(rel, b"")
    path = root / rel
    if not path.is_file():
        return language(rel, b"")
    with path.open("rb") as file:
        return language(rel, file.read(HEAD_BYTES))


def _first_line(head: bytes) -> str:
    text = head[:HEAD_BYTES].decode(encoding(head, POWERSHELL), errors="replace")
    return text.split("\n", 1)[0]


def _interpreter_language(command: str) -> str | None:
    words = command.split()
    if words and _basename(words[0]) == "env":
        words = [word for word in words[1:] if word != "-S" and not _ENV_ASSIGNMENT.match(word)]
    if not words:
        return None
    name = _basename(words[0])
    return POWERSHELL if name.lower() == "pwsh" else _INTERPRETERS.get(name)


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def encoding(raw: bytes, language: str | None) -> str:
    if language != POWERSHELL:
        return "utf-8"
    return "utf-16" if raw.startswith(_UTF16_BOMS) else "utf-8-sig"


def decode(raw: bytes, language: str | None, errors: str = "replace") -> str | None:
    """Return None for binary data. UTF-16 PowerShell can contain NUL bytes even in plain text."""
    if language != POWERSHELL and b"\x00" in raw:
        return None
    return raw.decode(encoding(raw, language), errors=errors)
