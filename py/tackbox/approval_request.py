"""Derive the proposed approval from the worktree, never from agent-supplied entry text."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import approvals, scopes, sources, unused_markers
from .approvals import Entry, Report, Uncovered
from .engines import EngineSpec, Finding, lintable
from .gitfiles import GitNames, collect_snapshot
from .source_set import Snapshot

_LINES_BEFORE = 3
_LINES_AFTER = 8

# Findings and any failure that prevents a verdict.
Lint = Callable[[Report, Snapshot], tuple[list[Finding], str | None]]


class RequestError(ValueError):
    """The request is malformed, or its facts cannot be established."""


@dataclass(frozen=True)
class Request:
    path: Path
    line: int
    finding: bool


def parse_request(raw: bytes) -> Request:
    try:
        value = json.loads(raw)
    except ValueError as e:
        raise RequestError(f"unreadable approval request: {e}") from e
    if not isinstance(value, dict) or value.keys() != {"path", "line", "finding"}:
        raise RequestError("an approval request has exactly the fields path, line and finding")
    path, line, finding = value["path"], value["line"], value["finding"]
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise RequestError(f"approval request path is not absolute: {path!r}")
    if type(line) is not int or line < 1:
        raise RequestError(f"approval request line is not a positive integer: {line!r}")
    if not isinstance(finding, bool):
        raise RequestError(f"approval request finding is not a boolean: {finding!r}")
    return Request(Path(path), line, finding)


def refusal(code: str, reason: str) -> dict:
    return {"refusal": {"code": code, "reason": f"tackbox: {reason}"}}


def answer(
    root: Path, rel: str, line: int, marker_re: re.Pattern[str], engines: list[EngineSpec], lint: Lint | None,
) -> dict:
    """Return a candidate or refusal. Omit `lint` only for the post-consent recheck."""
    if not (root / rel).is_file():
        return refusal("not-a-file", f"{rel} is not a file in {root}; pass the path of the marked source file")
    manifest = root / approvals.FILENAME
    if os.path.normcase(os.path.realpath(manifest)) != os.path.normcase(manifest):
        return refusal("linked-manifest", f"{approvals.FILENAME} is reached through a link; the owner edits it by hand")
    snapshot = collect_snapshot(root)
    file = GitNames(root, snapshot.candidate_files()).of(rel)
    if file in snapshot.excluded_files:
        return refusal("excluded", f"{file} is excluded by .gitattributes, so its markers need no approval")
    if file not in snapshot.included:
        return refusal("not-in-source-set", f"{file} is ignored by git, so its markers need no approval")

    source = _read(root / file)
    language = sources.language(file, source)
    if not lintable(file, engines, language):
        return refusal("not-checked", f"no tackbox engine checks {file}, so its markers need no approval")
    resolved = scopes.resolve_content(file, source, marker_re)
    if resolved.unresolvable:
        return refusal("unparsable", f"the parser rejects {file}; fix the syntax or rewrite the construct "
                                     "the parser does not support, then ask again")

    stored = _read(manifest) if manifest.exists() else None
    approved = _entries(stored)
    markers = [(Entry(marker.address, marker.marker), marker.line) for marker in resolved.markers]
    live = Counter(entry for entry, _line in markers)
    here = {entry for entry, at in markers if at == line}
    if not here:
        waiting = sorted({at for entry, at in markers if approved[entry] < live[entry]})
        found = f"its unapproved markers are on lines {', '.join(map(str, waiting))}" if waiting else (
            "the file has no unapproved marker")
        return refusal("no-marker", f"{file}:{line} has no suppression marker; {found}")
    if len(here) > 1:
        return refusal("several-markers", f"{file}:{line} has several markers; put each on its own line "
                                          "and ask for one at a time")
    [entry] = here
    if approved[entry] >= live[entry]:
        return refusal("already-approved", f"the marker at {file}:{line} is already approved; do not ask again")
    if not unused_markers.MARKER_RE.match(entry.marker):
        return refusal("no-rule", f"no tackbox rule reads the marker at {file}:{line}, so there is nothing to "
                                  "approve; write an ordinary comment instead")
    _check_storable(entry)

    finding = None
    if lint is not None:
        marker = Uncovered(entry, file, line)
        findings, failure = lint(Report(uncovered=[marker], marked=frozenset({file})), snapshot)
        if failure is not None:
            return refusal("unchecked", f"the check of {file} did not finish, so the owner cannot judge the marker; "
                                        f"fix the cause, then ask again: {failure}")
        finding = "; ".join(sorted(approvals.suppressed_texts(findings).get(marker.key(), ())))
        if not finding:
            useless = _useless(marker, findings)
            if useless is not None:
                return useless
            finding = "the finished check linked no finding to this marker"

    text = (sources.decode(source, language) or "").removesuffix("\n").split("\n")
    places = sorted((at for other, at in markers if other == entry), key=lambda at: (at != line, at))
    return {"candidate": {
        "root": str(root),
        "file": file,
        "line": line,
        "entry": entry.line_text(),
        "approved": approved[entry],
        "places": [{"line": at, "context": _context(text, at)} for at in places],
        "finding": finding,
        "source": hashlib.sha256(source).hexdigest(),
        "manifest": None if stored is None else hashlib.sha256(stored).hexdigest(),
    }}


def _useless(marker: Uncovered, findings: list[Finding]) -> dict | None:
    where = f"the marker at {marker.file}:{marker.line} suppresses no finding"
    if any(f.rule == unused_markers.RULE and f.marker_key() == marker.key() for f in findings):
        return refusal("unused-marker", f"{where}; remove it")
    # As in MARK001, only a clone finding can be the one a dup-ok marker was meant for.
    clones = marker.key()[2] == unused_markers.DUP_OK
    visible = [f"{f.line}: {f.rule}" for f in findings
               if f.file == marker.file and not f.suppressed and f.rule != unused_markers.RULE
               and f.rule.startswith("DUP") == clones]
    if not visible:
        return None
    return refusal("misplaced-marker", f"{where}, and the file still has findings on lines {', '.join(visible)}; "
                                       "move the marker to the code it excuses or fix the finding, then ask again")


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as e:
        raise RequestError(f"cannot read {path}: {e}") from e


def _entries(stored: bytes | None) -> Counter[Entry]:
    try:
        text = "" if stored is None else stored.decode("utf-8")
    except UnicodeDecodeError as e:
        raise RequestError(f"{approvals.FILENAME} is not UTF-8: {e}") from e
    return Counter(entry for entry, _line in approvals.parse(text))


def _check_storable(entry: Entry) -> None:
    # A separator such as U+2028 inside a marker can split a manifest entry.
    text = entry.line_text()
    try:
        read_back = approvals.parse(text)
    except approvals.ApprovalsError as e:
        raise RequestError(f"{approvals.FILENAME} cannot hold the line {text!r}: {e}") from e
    if read_back != [(entry, 1)]:
        raise RequestError(f"{approvals.FILENAME} cannot hold the line {text!r}: it reads back as other entries")


def _context(text: list[str], line: int) -> list[dict]:
    first = max(1, line - _LINES_BEFORE)
    return [{"line": number, "text": row.rstrip()}
            for number, row in enumerate(text[first - 1: line + _LINES_AFTER], start=first)]
