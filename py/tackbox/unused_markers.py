"""MARK001: unused suppressions (D028)."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from . import scopes
from .engines import (
    DUPLICATION_ENGINE,
    EngineResult,
    Finding,
    SharedRuns,
    jscpd_coverage,
    located_findings,
    run_failed,
)
from .gitfiles import GitNames

RULE = "MARK001"
SECTION = "markers"
DUP_OK = "dup-ok"
_NATIVE_IGNORE_RULE = "DUP002"
DUP_OK_RE = re.compile("dup-ok:")
_FILE_RULE_RE = re.compile("(?:no-report|parse-skip|nil-return|test-skip|check-skip):")
MARKER_RE = re.compile(f"{_FILE_RULE_RE.pattern}|{DUP_OK_RE.pattern}")


def find(
    root: Path, results: list[EngineResult], names: GitNames, sources: frozenset[str],
    comparable: frozenset[str], failed: list[EngineResult], shared_runs: SharedRuns | None = None,
) -> list[Finding]:
    """`comparable` must include every possible clone target, even outside the lint scope.
    A coverage failure affects only `dup-ok`."""
    clones = [result for result in results if result.engine_id == DUPLICATION_ENGINE]
    others = [result for result in results if result.engine_id != DUPLICATION_ENGINE]
    checked = sources.intersection(names.of(path) for result in others for path in result.checked)
    return sorted([
        *_unused_dup_ok(root, clones, names, comparable, failed, shared_runs),
        *_unused(root, located(root, others, names), checked, _FILE_RULE_RE),
    ], key=lambda finding: (finding.file, finding.line))


def located(root: Path, results: list[EngineResult], names: GitNames) -> list[Finding]:
    """Use Git's spelling so findings match the marker inventory."""
    return [finding if finding.file is None or (name := names.of(finding.file)) == finding.file
            else replace(finding, file=name)
            for result in results
            for finding in located_findings(result.engine_id, result.stdout, root)]


def _unused_dup_ok(
    root: Path, clones: list[EngineResult], names: GitNames, comparable: frozenset[str],
    failed: list[EngineResult], shared_runs: SharedRuns | None,
) -> list[Finding]:
    requested = {file for result in clones for run in result.runs()
                 if not run_failed(result.engine_id, run) for file in run.targets}
    findings = located(root, clones, names)
    # Native ignore markers hide code from the comparison.
    if not comparable <= requested or any(finding.rule == _NATIVE_IGNORE_RULE for finding in findings):
        return []
    unused = _unused(root, findings, comparable, DUP_OK_RE)
    if not unused:
        return []
    coverage = jscpd_coverage(root, sorted(comparable), shared_runs)
    if coverage.exit_code:
        failed.append(coverage)
        return []
    return unused if comparable <= {names.of(path) for path in coverage.checked} else []


def _unused(
    root: Path, findings: list[Finding], checked: frozenset[str], marker_re: re.Pattern[str]
) -> list[Finding]:
    visible = set()
    used: dict[str | None, set[tuple[int | None, str | None]]] = {}
    for finding in findings:
        if finding.suppressed:
            used.setdefault(finding.file, set()).add((finding.marker_line, finding.marker_kind))
        else:
            visible.add(finding.file)
    unused = []
    # A visible finding may be the one that a misplaced marker was meant for.
    for file in sorted(checked - visible):
        if not scopes.has_marker_text(root, file, marker_re):
            continue
        markers = {(marker.line, marker.marker.split(":", 1)[0]): marker
                   for marker in scopes.resolve_file(root, file, marker_re).markers}
        if not markers.keys() >= used.get(file, set()):
            continue  # the engine and the inventory count lines differently
        unused.extend(
            Finding(RULE, file, line,
                    f"{kind} marker suppresses no finding; remove the marker and matching approval together",
                    marker_kind=kind, marker_line=line)
            for (line, kind), marker in markers.items()
            if not marker.textual and (line, kind) not in used.get(file, set())
        )
    return unused
