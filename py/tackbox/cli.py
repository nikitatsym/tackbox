"""tackbox lint / doctor CLI entry point."""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from functools import partial
from itertools import groupby
from operator import attrgetter
from pathlib import Path

from . import (
    __version__,
    approval_request,
    approvals,
    cache,
    codequality,
    doctor,
    escapes,
    hookproto,
    proc,
    reporters,
    scopes,
    sources,
    textgate,
    unused_markers,
)
from .engines import (
    DUPLICATION_ENGINE,
    SYNTAX_ERRORS,
    EngineOutput,
    EngineResult,
    EnginesStoreError,
    EngineSpec,
    Finding,
    SharedRuns,
    active_engines,
    dispatch,
    engines_hash_hermetic,
    erclint_base_import_path,
    erclint_compile_broken_pkgs,
    fetch_all,
    is_hermetic,
    iter_json_objects,
    lintable,
    located_findings,
    merge_results,
    only_compile_breaks,
    parse_erclint_findings,
    prepare_tools,
    recorded_failure,
    resolve_dev_versions,
    resolve_hermetic_versions,
    run_engines,
    run_failed,
)
from .gitfiles import (
    GitError,
    GitNames,
    collect_link_targets,
    collect_snapshot,
    find_worktree,
    git,
    resolve_attributes,
)
from .source_set import (
    ATTRIBUTES_FILENAME,
    EXCLUSION_ATTRIBUTES,
    PathspecMagicError,
    Snapshot,
    files_to_go_packages,
    group_go_packages_by_module,
    is_exclusion_value,
    module_relative,
    narrow_files,
    parse_git_diff_names,
    parse_ls_files_untracked,
)


class ChangedScopeError(ValueError):
    """Raised when the git commands backing --changed / --since fail."""



class HookInfrastructureError(RuntimeError):
    """A recoverable dependency, process, or filesystem failure in the hook."""




class HookFileError(HookInfrastructureError):
    """A hook target could not be read or resolved safely."""


class HookRepositoryState(str, Enum):
    """The three states repository discovery can establish."""

    INACTIVE = "inactive"
    ACTIVE = "active"
    INFRASTRUCTURE_FAILURE = "infrastructure-failure"


@dataclass(frozen=True)
class HookRepository:
    """The repository root when known, plus its discovery state and detail."""

    state: HookRepositoryState
    root: Path | None = None
    reason: str = ""


@dataclass(frozen=True)
class HookPostScope:
    """`touched` includes deletions; `files` covers only surviving targets."""

    files: dict[str, set[int] | None]
    failures: tuple[str, ...] = ()
    touched: frozenset[str] = frozenset()

_BANNER_ORDER = ("engines", "erclint", "opengrep", "node", "eslint", "rumdl")


def _is_closed_stdout(error: OSError) -> bool:
    if isinstance(error, BrokenPipeError):
        return True
    # Windows reports a no-reader pipe write as EINVAL instead of BrokenPipeError.
    # A pipe-write EINVAL carries no filename; a filesystem EINVAL does - without
    # that discriminator any EINVAL under piped stdout becomes a silent exit 141.
    return (
        os.name == "nt"
        and error.errno == errno.EINVAL
        and error.filename is None
        and error.filename2 is None
        and stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode)
    )


def main(argv: list[str] | None = None) -> int:
    # cp1252 consoles (Windows default) cannot encode engine output glyphs;
    # a crashed print must never masquerade as a lint verdict.
    if os.name == "nt":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    try:
        try:
            return _dispatch(argv)
        except OSError as error:
            if _is_closed_stdout(error):
                raise BrokenPipeError from error
            raise
    except BrokenPipeError:
        # no-report: downstream pipe closed (lint | head) - exit 141, no traceback
        # dup2 to devnull so the interpreter's atexit flush does not re-raise.
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except OSError:
            # no-report: best-effort devnull redirect for the atexit flush; nothing to report
            pass
        return 141


def _dispatch(argv: list[str] | None) -> int:
    args = _parse_argv(sys.argv[1:] if argv is None else argv)
    if args.command == "lint":
        try:
            return _run_lint(
                args.path,
                no_cache=args.no_cache,
                changed=args.changed,
                since=args.since,
                codequality_path=args.codequality,
            )
        except (
            PathspecMagicError,
            ChangedScopeError,
            reporters.ReportersError,
            approvals.ApprovalsError,
            scopes.ScopesError,
            GitError,
            EnginesStoreError,
        ) as e:
            # no-report: CLI boundary: surface as message + exit 2; a traceback here is the bug
            print(f"tackbox: {e}", file=sys.stderr)
            return 2
    if args.command in ("approvals", "approval-request"):
        try:
            if args.command == "approval-request":
                return _run_approval_request()
            return _run_approvals(draft=args.draft)
        except (
            HookInfrastructureError,
            approval_request.RequestError,
            PathspecMagicError,
            reporters.ReportersError,
            approvals.ApprovalsError,
            scopes.ScopesError,
            GitError,
        ) as e:
            # no-report: standalone approvals infra failure -> exit 1 (as everywhere)
            print(f"tackbox: {e}", file=sys.stderr)
            return 1
    if args.command == "escapes":
        # Inventory, not a gate (D013): exit 0 with entries or not; a bad --since
        # rev is exit 1 + one stderr line (handled inside run). _MARKER_RE is
        # injected so escapes stays a leaf (no cli<->escapes import cycle).
        try:
            return escapes.run(
                _find_repo_root(),
                since=args.since,
                context=args.context,
                marker_re=_MARKER_RE,
                out=sys.stdout,
                err=sys.stderr,
            )
        except GitError as e:
            # no-report: CLI boundary: a resolution failure is loud (exit 1), never a traceback
            print(f"tackbox: {e}", file=sys.stderr)
            return 1
    if args.command in ("doctor", "fetch"):
        try:
            if args.command == "fetch":
                for fetched in fetch_all():
                    print(f"{fetched.name}: {fetched.entry}")
                return 0
            _print_banner(_tackbox_root())
            return doctor.run(sys.stdout)
        except (GitError, EnginesStoreError) as e:
            # no-report: CLI boundary: a resolution failure is loud (exit 1), never a traceback
            print(f"tackbox: {e}", file=sys.stderr)
            return 1
    if args.command == "hook":
        return _run_hook()
    if args.command == "hook-protocol":
        return _run_hook_protocol()
    print(f"tackbox: unknown command {args.command!r}", file=sys.stderr)
    return 2


def _parse_argv(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="tackbox")
    sub = parser.add_subparsers(dest="command", required=True)
    lint = sub.add_parser("lint", help="lint the source set")
    lint.add_argument("path", nargs="?", default=".", help="scope path (default: .)")
    lint.add_argument(
        "--no-cache",
        action="store_true",
        help="ignore and do not write the (unit, engine) cache",
    )
    lint.add_argument(
        "--changed",
        action="store_true",
        help="restrict to dirty tree (staged + unstaged + untracked)",
    )
    lint.add_argument(
        "--since",
        metavar="<ref>",
        default=None,
        help="restrict to three-dot diff <ref>...HEAD unioned with dirty tree",
    )
    lint.add_argument(
        "--codequality",
        metavar="<path>",
        default=None,
        help="also write a CodeClimate JSON report of all findings to <path>",
    )
    esc = sub.add_parser(
        "escapes", help="print the repo's bypass surface (markers, decls, lanes) as JSON"
    )
    esc.add_argument(
        "--since",
        metavar="<rev>",
        default=None,
        help="only entries new against <rev> by content identity (kind, file, text)",
    )
    esc.add_argument(
        "--context",
        metavar="N",
        type=int,
        default=3,
        help="source lines of context each side of an entry (default 3)",
    )
    appr = sub.add_parser(
        "approvals",
        help="check the suppression-marker approval manifest against the tree",
    )
    appr.add_argument(
        "--draft",
        action="store_true",
        help="emit draft manifest lines for uncovered markers (generator, not a gate)",
    )
    sub.add_parser(
        "approval-request",
        help="internal to the OMP extension: facts about one unapproved marker, "
        "one JSON request on stdin, one JSON answer on stdout; writes nothing",
    )
    sub.add_parser("doctor", help="verify the hermetic install is functional")
    sub.add_parser(
        "fetch",
        help="fetch every engine this platform pins into the store, the Node.js build "
        "included, to copy the store to an offline machine",
    )
    sub.add_parser(
        "hook",
        help="Claude Code hook: PostToolUse lint + approvals consistency, "
        "PreToolUse manifest gate",
    )
    sub.add_parser(
        "hook-protocol",
        help="host-neutral agent hook protocol: one JSON event on stdin, "
        "one JSON decision on stdout",
    )
    return parser.parse_args(argv)


def _tackbox_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _lint_results(
    repo_root: Path,
    tackbox_root: Path,
    scope: str,
    no_cache: bool,
    changed_scope: set[str] | None,
    snapshot: Snapshot | None = None,
    machine: bool = False,
    compared: list[str] | None = None,
    shared_runs: SharedRuns | None = None,
):
    """Run the lint pipeline for `scope`; return (results, warnings, orphans).

    results is None when the scope matched no candidates (nothing to lint), []
    when candidates matched but no engine applies (an all-excluded scope lands
    here too), else the EngineResult list. An engine whose dependency is
    unavailable gets a failing result there; the others run. `snapshot` is the
    whole-tree inventory; when omitted one is resolved. Prints nothing - callers
    own the banner / warning / findings output. Infra failures of the whole run
    (PathspecMagicError, ReportersError, GitError) propagate.

    Machine mode reports unused markers separately. Passing `compared` selects
    only marker checks and sets the duplication scope.
    """
    if snapshot is None:
        snapshot = collect_snapshot(repo_root)
    names = GitNames(repo_root, snapshot.candidate_files())
    reporter_pairs = reporters.pairs(reporters.load(repo_root))

    # Narrow the whole-tree snapshot to this scope. Exit-2 ("matched no files")
    # is decided on the pre-exclusion candidate set, so a scope whose candidates
    # exist but are all attribute-excluded is a success (empty dispatch), not an
    # error; excluded files then leave the per-file engines' argv here.
    scope_candidates = narrow_files(snapshot.candidate_files(), scope, changed_scope)
    if not scope_candidates:
        return None, snapshot.warnings, []
    excluded = snapshot.excluded_files
    files = [f for f in scope_candidates if f not in excluded]

    failed: list[EngineResult] = []
    engines = active_engines()
    if compared is None:
        plan = dispatch(files, engines, repo_root, failed)
    else:
        judging = [engine for engine in engines if engine.judges_markers]
        plan = [
            *dispatch(files, [e for e in judging if e.id != DUPLICATION_ENGINE], repo_root, failed),
            *dispatch(compared, [e for e in judging if e.id == DUPLICATION_ENGINE], repo_root, failed),
        ]
    plan, go_orphans = _drop_go_orphans(plan, repo_root, failed)
    plan = prepare_tools(plan, failed)
    if not plan:
        return _merged_by_engine(failed), snapshot.warnings, go_orphans

    # The Markdown link rule needs the whole-tree target inventory (built from the
    # raw git listing before source-set filtering, since that drops the symlinks /
    # gitlinks the inventory must record). Built only when mdlint is dispatched, so
    # a non-Markdown run pays no extra `git ls-files`.
    link_targets: tuple[tuple[str, str], ...] = ()
    if any(engine.wants_link_targets for engine, _ in plan):
        link_targets = tuple(collect_link_targets(repo_root))

    # Self-lint: tackbox never self-caches its own bugs.
    if tackbox_root.resolve() == repo_root.resolve():
        no_cache = True

    if no_cache:
        results = run_engines(plan, repo_root, tackbox_root, reporter_pairs, machine, link_targets, shared_runs)
        unused = _unused_markers(repo_root, results, names, snapshot, engines, failed, shared_runs) if machine else None
    else:
        cache_root = cache.default_cache_root()
        engines_hash = engines_hash_hermetic() if is_hermetic() else cache.engines_hash_dev(tackbox_root)
        cache.gc_stale_engines(engines_hash, cache_root)

        filtered_plan, pending = _apply_cache(
            plan, repo_root, tackbox_root, engines_hash, cache_root, reporter_pairs, snapshot.included, failed
        )
        results = run_engines(filtered_plan, repo_root, tackbox_root, reporter_pairs, machine, link_targets,
                              shared_runs, cache_root / engines_hash)
        unused = _unused_markers(repo_root, results, names, snapshot, engines, failed, shared_runs) if machine else None
        _withhold_marked_units(filtered_plan, pending, repo_root, snapshot, unused)
        # Cache attribution reads RAW erclint truth, BEFORE the exclusion filter:
        # a mixed package whose only findings sit in excluded files is not marked
        # clean, so removing the attribute (content untouched) brings them back.
        _mark_clean_units(results, pending, engines_hash, cache_root)
        cache.gc_soft_cap(engines_hash, cache.SOFT_CAP, cache_root)

    # Pinned order: raw erclint result -> cache attribution (above) -> exclusion
    # filter -> console/codequality verdict. erclint compiles whole Go packages,
    # so a dispatched mixed package's excluded file is analyzed; its findings drop
    # here. A compile/type error is not filtered (the package cannot build without
    # the file) - it stays loud.
    with recorded_failure("erclint", ["."], failed):
        results = _filter_excluded_findings(results, names, excluded)
    if unused:
        records = "".join(json.dumps(vars(finding)) + "\n" for finding in unused)
        results.append(EngineResult(unused_markers.SECTION, 1, records, ""))
    return _merged_by_engine([*failed, *results]), snapshot.warnings, go_orphans


def _unused_markers(
    repo_root: Path, results: list[EngineResult], names: GitNames, snapshot: Snapshot,
    engines: list[EngineSpec], failed: list[EngineResult], shared_runs: SharedRuns | None,
) -> list[Finding] | None:
    """Return None on a read failure, not an empty verdict."""
    duplication = [engine for engine in engines if engine.id == DUPLICATION_ENGINE]
    comparable = [file for _engine, args in dispatch(snapshot.included, duplication, repo_root, failed)
                  for file in args]
    with recorded_failure(unused_markers.SECTION, ["."], failed):
        return unused_markers.find(
            repo_root, results, names, frozenset(snapshot.included), frozenset(comparable), failed, shared_runs)
    return None


def _withhold_marked_units(
    plan: list[tuple[EngineSpec, list[str]]], pending: dict[str, dict], repo_root: Path,
    snapshot: Snapshot, unused: list[Finding] | None,
) -> None:
    """A cache hit must not hide unused or unchecked markers."""
    judging = [pending[engine.id] for engine, _args in plan if engine.judges_markers and engine.id in pending]
    if unused is None:
        units = {arg for info in judging for arg, _digest in info["arg_digest"]}
        files = [file for file in snapshot.included if units.intersection((file, *files_to_go_packages([file])))
                 and scopes.has_marker_text(repo_root, file, unused_markers.MARKER_RE)]
    else:
        files = [finding.file for finding in unused if finding.marker_kind != unused_markers.DUP_OK]
    withheld = {*files, *files_to_go_packages(files)}
    for info in judging:
        info["arg_digest"] = [(arg, digest) for arg, digest in info["arg_digest"] if arg not in withheld]


def _merged_by_engine(results: list[EngineResult]) -> list[EngineResult]:
    """One result per engine, by id: erclint can fail for one Go module before
    the run that checks the others."""
    ordered = sorted(results, key=attrgetter("engine_id"))
    return [merge_results(engine_id, list(parts))
            for engine_id, parts in groupby(ordered, key=attrgetter("engine_id"))]


def _print_result(r: EngineResult) -> None:
    sys.stdout.write(f"== {r.engine_id} ==\n")
    for stream, text in ((sys.stdout, r.stdout), (sys.stderr, r.stderr)):
        if text:
            stream.write(text if text.endswith("\n") else text + "\n")


def _run_lint(
    scope: str,
    no_cache: bool,
    changed: bool,
    since: str | None,
    codequality_path: str | None = None,
) -> int:
    repo_root = _find_repo_root()
    tackbox_root = _tackbox_root()

    changed_scope: set[str] | None = None
    if changed or since is not None:
        changed_scope = _compute_changed_scope(repo_root, since)

    # One inventory snapshot per command: lint (scope-narrowed) and the
    # whole-tree approvals predicate share it, so a scoped run performs ONE
    # attribute resolution, never a second check-attr.
    snapshot = collect_snapshot(repo_root)

    shared_runs: SharedRuns = {}
    results, warnings, go_orphans = _lint_results(
        repo_root, tackbox_root, scope, no_cache, changed_scope, snapshot=snapshot, shared_runs=shared_runs
    )
    for w in warnings:
        print(f"tackbox: warning: {w.reason}: {w.path}", file=sys.stderr)
    if results is None:
        print(
            f"tackbox: scope {scope!r} matched no files in the source set",
            file=sys.stderr,
        )
        return 2

    _print_banner(tackbox_root)
    for pkg in go_orphans:
        print(
            f"tackbox: warning: no enclosing go.mod, skipped: {pkg}",
            file=sys.stderr,
        )

    exit_code = 0
    if results:
        for r in results:
            if r.engine_id in _JSON_FINDING_ENGINES:
                r = _filter_erclint_result(r, GitNames(repo_root, ()), frozenset(), drop_suppressed=True)
            _print_result(r)

        # Flush inside the guarded region so a closed downstream pipe surfaces as
        # a caught BrokenPipeError (exit 141), not an interpreter-shutdown crash.
        sys.stdout.flush()
        exit_code = _aggregate_exit(results)

    # Scope-local, stateless: count excluded files the current scope touches, so
    # routine scoped runs are not wallpapered with a global constant. Absent when
    # the scope count is zero; the full inventory lives in `tackbox escapes`.
    excluded_in_scope = _excluded_in_scope(snapshot, scope, changed_scope)
    if excluded_in_scope:
        sys.stdout.write(
            f"excluded by attributes: {len(excluded_in_scope)} files in scope "
            "(tackbox escapes lists all)\n"
        )
        sys.stdout.flush()

    # The approvals predicate always covers the whole tree, regardless of lint
    # scope - a scope-following check would be a bypass for scoped CI. Its
    # inconsistencies count as findings (nonzero exit), same wall as the engines.
    report = approvals.Report()
    unfinished: list[EngineResult] = []
    with recorded_failure("approvals", ["."], unfinished, also=(approvals.ApprovalsError,)):
        report = _approvals_report(repo_root, snapshot=snapshot)
    details, unjudged = _marker_findings(
        repo_root, report, snapshot, narrow_files(snapshot.included, scope, changed_scope), no_cache, shared_runs
    )
    known = {_failure_key(engine_id, run) for engine_id, run in _failed_runs(results)}
    unfinished.extend(r for r in unjudged if _failure_key(r.engine_id, r.runs()[0]) not in known)
    for failure in unfinished:
        _print_result(failure)
        exit_code = max(exit_code, failure.exit_code)
    unused = [f for f in _beside_uncovered(details, report) if f.rule == unused_markers.RULE]
    if unused:
        lines = "".join(_finding_line(finding) + "\n" for finding in unused)
        _print_result(EngineResult(unused_markers.SECTION, 1, lines, ""))
        exit_code = max(exit_code, 1)
    if not report.ok():
        sys.stdout.write(approvals.HEADER + "\n")
    for line in approvals.render_blocks(report, details):
        sys.stdout.write(line + "\n")
    sys.stdout.flush()
    if not report.ok():
        exit_code = max(exit_code, 1)

    # The report is the flag's purpose, so it is written regardless of exit_code.
    # located_findings needs machine-mode output, hence a second pass; the
    # console pass above stays byte-identical.
    if codequality_path is not None:
        findings = _codequality_findings(
            repo_root, tackbox_root, scope, no_cache, changed_scope, snapshot, results, unfinished, shared_runs
        )
        appr_findings, fingerprints = _approvals_findings(report, details)
        codequality.write_report(
            Path(codequality_path), _beside_uncovered(findings, report) + appr_findings, fingerprints.get
        )
    return exit_code


def _approvals_report(repo_root: Path, snapshot: Snapshot | None = None) -> approvals.Report:
    """The whole-tree consistency report (D014/D015). Always whole-tree: runs
    over the snapshot's included files, so an attribute-excluded file's markers
    leave the inventory (D012 cascade) and a manifest entry addressing it
    orphans."""
    if snapshot is None:
        snapshot = collect_snapshot(repo_root)
    engines = active_engines()
    return approvals.check(
        repo_root, snapshot.included, _MARKER_RE, lambda rel, language: lintable(rel, engines, language)
    )


def _marker_findings(
    root: Path, report: approvals.Report, snapshot: Snapshot, scope_files: list[str], no_cache: bool,
    shared_runs: SharedRuns,
) -> tuple[list[Finding], list[EngineResult]]:
    """Rerun marked files in machine mode because console output omits suppressions."""
    files = {file for file in report.marked.intersection(scope_files)
             if scopes.has_marker_text(root, file, unused_markers.MARKER_RE)}
    if not files:
        return [], []
    duplicates = any(scopes.has_marker_text(root, file, unused_markers.DUP_OK_RE) for file in files)
    # The cache stores no rule text for the approval message.
    no_cache = no_cache or any(uncovered.file in files for uncovered in report.uncovered)
    results, _warnings, _orphans = _lint_results(
        root, _tackbox_root(), ".", no_cache=no_cache, changed_scope=files,
        snapshot=snapshot, machine=True, compared=scope_files if duplicates else [], shared_runs=shared_runs,
    )
    results = results or []
    unfinished = [EngineResult(r.engine_id, run.exit_code, "", run.stderr, (run,))
                  for r in results for run in r.runs() if run_failed(r.engine_id, run)]
    details: list[Finding] = []
    with recorded_failure(unused_markers.SECTION, ["."], unfinished):
        details = unused_markers.located(root, results, GitNames(root, snapshot.candidate_files()))
    return details, unfinished


def _beside_uncovered(findings: list[Finding], report: approvals.Report) -> list[Finding]:
    """Avoid reporting MARK001 twice for an unapproved marker."""
    named = {uncovered.key() for uncovered in report.uncovered}
    return [f for f in findings if f.rule != unused_markers.RULE or f.marker_key() not in named]


def _failed_runs(console: list[EngineResult]) -> list[tuple[str, EngineOutput]]:
    return [(r.engine_id, run) for r in console for run in r.runs()
            if run.exit_code > 1 or (run.exit_code and r.engine_id in _JSON_FINDING_ENGINES)]


def _failure_key(engine_id: str, run: EngineOutput) -> tuple[str, str]:
    return engine_id, run.scope if engine_id == "erclint" else ""


def _excluded_in_scope(
    snapshot: Snapshot, scope: str, changed_scope: set[str] | None
) -> list[str]:
    """Unique attribute-excluded files the current scope's candidates touch. The
    same narrow the lint uses, so the summary count and the excluded dispatch
    agree on the scope."""
    scope_candidates = narrow_files(snapshot.candidate_files(), scope, changed_scope)
    return sorted(set(scope_candidates) & snapshot.excluded_files)


def _approvals_findings(report: approvals.Report, details=()):
    """(findings, fingerprint map) for the codequality report. check_name is
    tackbox-approvals; location is the marker for uncovered / the manifest for
    orphans; fingerprint (via the override map) is the serialized entry address."""
    findings: list = []
    fingerprints: dict = {}
    rendered = iter(approvals.render_blocks(report, details))
    for u in report.uncovered:
        f = Finding("tackbox-approvals", u.file, u.line, next(rendered))
        findings.append(f)
        fingerprints[f] = u.entry.address
    for o in report.orphans:
        f = Finding("tackbox-approvals", approvals.FILENAME, o.line, next(rendered))
        findings.append(f)
        fingerprints[f] = o.entry.address
    for path in report.unresolvable:
        f = Finding("tackbox-approvals", path, 1, next(rendered))
        findings.append(f)
        fingerprints[f] = path
    return findings, fingerprints


def _run_approvals(draft: bool) -> int:
    """`tackbox approvals`: a thin consistency gate (0 consistent / 2
    inconsistent / 1 infra) that runs only the outline engine, not the lint
    engines. `--draft` is a generator, not a gate: it prints entry lines for
    uncovered markers and exits 0 unless unresolvable files make the draft
    incomplete (then 2)."""
    repo_root = _find_repo_root()
    report = _approvals_report(repo_root)
    if draft:
        for line in report.draft_lines():
            print(line)
        for o in report.orphans:
            print(f"orphan (no matching marker; remove?): {o.entry.line_text()}", file=sys.stderr)
        for path in report.unresolvable:
            print(f"unresolvable (the parser rejects it): {path}", file=sys.stderr)
        return 2 if report.unresolvable else 0
    for line in approvals.render_blocks(report):
        print(line)
    return 0 if report.ok() else 2


def _run_approval_request() -> int:
    request = approval_request.parse_request(sys.stdin.buffer.read())
    repository = _hook_repository(str(request.path), target=True)
    if repository.state is HookRepositoryState.INFRASTRUCTURE_FAILURE:
        raise HookInfrastructureError(repository.reason)
    if repository.state is HookRepositoryState.INACTIVE:
        answer = approval_request.refusal(
            "inactive", f"{request.path} is not in a git worktree with a root dev.py, where markers need approval")
    else:
        rel = _hook_rel_strict(request.path, repository.root)
        answer = approval_request.answer(
            repository.root, rel, request.line, _MARKER_RE, active_engines(),
            partial(_marker_details, repository.root) if request.finding else None)
    print(json.dumps(answer))
    return 0


def _marker_details(
    root: Path, report: approvals.Report, snapshot: Snapshot
) -> tuple[list[Finding], str | None]:
    gaps: list[str] = []
    details: list[Finding] = []
    with _recorded_gap(gaps, "check the marker"):
        details, unfinished = _marker_findings(root, report, snapshot, snapshot.included, True, SharedRuns())
        gaps.extend(f"{result.engine_id} did not finish: {result.stderr.strip()}" for result in unfinished)
    return details, "\n".join(gaps) or None


def _codequality_findings(
    repo_root: Path,
    tackbox_root: Path,
    scope: str,
    no_cache: bool,
    changed_scope: set[str] | None,
    snapshot: Snapshot,
    console: list[EngineResult],
    unfinished: list[EngineResult],
    shared_runs: SharedRuns,
) -> list[Finding]:
    machine = []
    unstarted: list[EngineResult] = []
    if console:
        with recorded_failure("codequality", ["."], unstarted):
            machine, _warnings, _orphans = _lint_results(
                repo_root, tackbox_root, scope, no_cache, changed_scope,
                snapshot=snapshot, machine=True, shared_runs=shared_runs,
            )
    findings = []
    failed = set()
    for result in [*(machine or ()), *unstarted]:
        findings.extend(f for f in codequality.engine_findings(result, repo_root) if not f.suppressed)
        failed.update((result.engine_id, run.scope) for run in result.runs()
                      if run_failed(result.engine_id, run))
    # Either pass can fail independently. Preserve diagnostics from both.
    failed_engines = {engine_id for engine_id, _scope in failed}
    for result in console:
        if (result.engine_id in (*_JSON_FINDING_ENGINES, "pyrules")
                and (unstarted or result.engine_id in failed_engines)):
            findings += [f for f in _located([result], repo_root) if not f.suppressed and f not in findings]
    for engine_id, run in _failed_runs(console):
        if (engine_id, run.scope) in failed:
            continue
        if engine_id not in _JSON_FINDING_ENGINES:
            run = replace(run, stdout="")  # The console text is not JSON.
        failure = EngineResult(engine_id, run.exit_code, "", run.stderr, (run,))
        findings.extend(codequality.engine_findings(failure, repo_root))
    # The marker pass covers a subset of files, so the same failure may have a narrower scope.
    if unfinished:
        known = {(f.rule, f.message) for f in findings}
        findings.extend(f for result in unfinished for f in codequality.engine_findings(result, repo_root)
                        if (f.rule, f.message) not in known)
    return findings


def _drop_go_orphans(
    plan: list[tuple[EngineSpec, list[str]]], repo_root: Path, failed: list[EngineResult]
) -> tuple[list[tuple[EngineSpec, list[str]]], list[str]]:
    """Drop orphan directories and erclint targets outside the current Go build.

    Filtering before cache attribution keeps excluded directories out of both
    go list digest queries and analyzer invocations. `failed` receives a result
    for each module whose packages the Go toolchain cannot list.
    """
    filtered: list[tuple[EngineSpec, list[str]]] = []
    orphans: set[str] = set()
    for engine, args in plan:
        if engine.package_mode:
            groups, orphan = group_go_packages_by_module(
                args, lambda d: (repo_root / d / "go.mod").is_file()
            )
            orphans.update(orphan)
            args = []
            for module, packages in groups.items():
                with recorded_failure(engine.id, packages, failed, module):
                    args += (_build_selected_go_dirs(repo_root, module, packages)
                             if engine.id == "erclint" else packages)
            if not args:
                continue
            args.sort()
        filtered.append((engine, args))
    return filtered, sorted(orphans)


def _build_selected_go_dirs(repo_root: Path, module: str, packages: list[str]) -> list[str]:
    args = [f"./{module_relative(module, package)}" for package in packages]
    completed = proc.run(
        ["go", "list", "-e", "-json", *args],
        cwd=repo_root / module,
        capture_output=True,
    )
    if completed.returncode != 0:
        raise cache.GoListError(f"go list failed in {module}: {completed.stderr.strip()}")
    excluded: set[Path] = set()
    for package in iter_json_objects(completed.stdout):
        error = package.get("Error", {}).get("Err", "")
        if (error.startswith(("build constraints exclude all Go files in ", "no Go files in "))
                and not any(package.get(kind) for kind in
                            ("GoFiles", "CgoFiles", "TestGoFiles", "XTestGoFiles"))):
            excluded.add(Path(package["Dir"]).resolve())
    return [package for package in packages if (repo_root / package).resolve() not in excluded]


# -- Cache wiring ---------------------------------------------------------


def _apply_cache(
    plan: list[tuple[EngineSpec, list[str]]],
    repo_root: Path,
    tackbox_root: Path,
    engines_hash: str,
    cache_root: Path,
    reporter_pairs: tuple[tuple[str, str, str], ...],
    included: list[str],
    failed: list[EngineResult],
) -> tuple[list[tuple[EngineSpec, list[str]]], dict[str, dict]]:
    """Filter cached units out of each engine's args. `failed` receives the result
    of an engine, or of one Go module of erclint, whose units have no key because
    the toolchain is unavailable or rejects them.

    Returns:
    - filtered_plan: engines that still have uncached args.
    - pending[engine_id] = {
        "arg_digest": [(arg, digest), ...],   # uncached args passed to engine
        "arg_ip": {arg: import_path, ...},     # erclint-only mapping
      }
      Used post-run to translate engine output into per-unit success and
      write markers for the clean units.
    """
    filtered_plan: list[tuple[EngineSpec, list[str]]] = []
    pending: dict[str, dict] = {}
    for engine, args in plan:
        if not engine.cacheable:
            # Cross-file engine: always run the full arg set, and stay out of
            # pending so _mark_clean_units never writes a clean marker for it.
            filtered_plan.append((engine, args))
            continue
        with recorded_failure(engine.id, args, failed):
            arg_digest, extras = _digests_for_engine(engine, args, repo_root, reporter_pairs, included, failed)
            runtime = cache.engine_runtime_version(engine.id, repo_root, tackbox_root)
            if runtime:
                arg_digest = [(arg, cache.with_runtime_digest(digest, runtime) if digest is not None else None)
                              for arg, digest in arg_digest]
            uncached: list[tuple[str, str]] = []
            for arg, digest in arg_digest:
                if digest is None:
                    uncached.append((arg, digest))
                    continue
                key = cache.CacheKey(engines_hash, digest, engine.id)
                if not cache.is_cached(key, cache_root):
                    uncached.append((arg, digest))
            pending[engine.id] = {"arg_digest": uncached, **extras}
            if uncached:
                filtered_plan.append((engine, [a for a, _ in uncached]))
    return filtered_plan, pending


def _digests_for_engine(
    engine: EngineSpec, args: list[str], repo_root: Path, reporter_pairs: tuple[tuple[str, str, str], ...],
    included: list[str], failed: list[EngineResult],
) -> tuple[list[tuple[str, str]], dict]:
    # Opengrep does not depend on reporter declarations.
    declared = () if engine.id == "erclint-opengrep" else tuple(
        pair for pair in reporter_pairs if pair[0].endswith(tuple(engine.extensions)))
    if engine.id == "erclint":
        groups, orphans = group_go_packages_by_module(
            args, lambda d: (repo_root / d / "go.mod").is_file()
        )
        # digest None = lint always, cache never; dropping the arg instead
        # would silently skip linting the package.
        arg_digest = [(a, None) for a in orphans]
        ip_map: dict[str, str] = {}
        policy = ""
        for module, packages in groups.items():
            with recorded_failure(engine.id, packages, failed, module):
                policy = policy or cache.policy_digest(repo_root, declared)
                digest_map = cache.erclint_package_digests(repo_root, packages, policy, included)
                ip_map |= cache.erclint_import_paths(repo_root, packages)
                arg_digest += [(a, digest_map.get(a)) for a in packages]
        return arg_digest, {"arg_ip": ip_map}
    policy = cache.policy_digest(repo_root, declared)
    arg_digest = []
    for a in args:
        with recorded_failure(engine.id, [a], failed):
            arg_digest.append((a, cache.non_go_unit_digest(a, cache.sha256_file(repo_root / a), policy)))
    return arg_digest, {}


def _mark_clean_units(
    results: list[EngineResult],
    pending: dict[str, dict],
    engines_hash: str,
    cache_root: Path,
) -> None:
    for r in results:
        info = pending.get(r.engine_id)
        if not info:
            # No pending entry: nothing ran uncached, or a non-cacheable engine
            # (_apply_cache keeps it out) - either way, write no clean marker.
            continue
        clean_args = _clean_args(r, info)
        digest_of = dict(info["arg_digest"])
        for arg in clean_args:
            digest = digest_of.get(arg)
            if digest is None:
                continue
            cache.mark_clean(
                cache.CacheKey(engines_hash, digest, r.engine_id), cache_root
            )


def _clean_args(r: EngineResult, info: dict) -> list[str]:
    args = [a for a, _ in info["arg_digest"]]
    if r.engine_id == "erclint":
        if r.exit_code != 0:
            # A crashed run prints no JSON, which would parse as clean.
            return []
        try:
            findings = parse_erclint_findings(r.stdout)
        except ValueError:
            # no-report: unparseable erclint json -> attribute nothing, never a false clean
            return []
        # erclint keys a test-file finding under a `.test` package variant
        # (`pkg [pkg.test]`, `pkg_test [pkg.test]`), while arg_ip holds bare
        # import paths - so normalize every finding key to its base package or a
        # test-file finding would never match and the package would cache clean.
        dirty_ips = {
            erclint_base_import_path(f.get("pkg", ""))
            for f in findings if not f.get("suppressed", False)
        }
        ip_map = info.get("arg_ip", {})
        # Unknown import path -> cannot attribute findings -> never clean.
        return [
            a for a in args
            if ip_map.get(a) is not None and ip_map[a] not in dirty_ips
        ]
    if r.engine_id == "javalint":
        if r.exit_code != 0:
            return []
        # attribute per file: each finding's outer JSON key is the repo-relative
        # file (the arg verbatim), so a file with a finding is never cached clean.
        try:
            findings = parse_erclint_findings(r.stdout)
        except ValueError:
            # no-report: unparseable javalint json -> attribute nothing, never a false clean
            return []
        dirty_files = {f.get("pkg") for f in findings if not f.get("suppressed", False)}
        return [a for a in args if a not in dirty_files]
    if r.exit_code == 0:
        return args
    return []


# -- attribute-exclusion post-filter (erclint only) -----------------------


def _filter_excluded_findings(
    results: list[EngineResult], names: GitNames, excluded: frozenset[str]
) -> list[EngineResult]:
    """Drop findings located in attribute-excluded files. Only erclint needs it:
    it is the sole package-mode engine, so it compiles a dispatched mixed
    package's excluded neighbor; every per-file engine already had the excluded
    files removed from its argv at dispatch. A compile/type error (payload
    `{"error": ...}`) is not a located finding and stays - an excluded file that
    breaks its dispatched package still fails loudly."""
    if not excluded:
        return results
    return [
        _filter_erclint_result(r, names, excluded) if r.engine_id == "erclint" else r
        for r in results
    ]


def _filter_erclint_result(
    r: EngineResult, names: GitNames, excluded: frozenset[str], drop_suppressed: bool = False
) -> EngineResult:
    """Remove excluded or suppressed findings from an engine's JSON tree."""
    if not drop_suppressed:
        folded = r.stdout.casefold()
        # JSON escapes Windows separators; inspect both serialized spellings.
        if not any(ef in folded or ef.replace("/", "\\\\") in folded for ef in map(str.casefold, excluded)):
            return r
    changed = False
    kept_objs: list[dict] = []
    for obj in iter_json_objects(r.stdout):
        kept_pkgs: dict = {}
        for pkg, analyzers in obj.items():
            kept_analyzers: dict = {}
            for analyzer, payload in analyzers.items():
                if not isinstance(payload, list):
                    kept_analyzers[analyzer] = payload  # {"error": ...} stays loud
                    continue
                kept = [
                    it for it in payload
                    if not _posn_excluded(it, names, excluded)
                    and not (drop_suppressed and it.get("suppressed", False))
                ]
                if len(kept) != len(payload):
                    changed = True
                if kept:
                    kept_analyzers[analyzer] = kept
            if kept_analyzers:
                kept_pkgs[pkg] = kept_analyzers
        if kept_pkgs:
            kept_objs.append(kept_pkgs)
    if not changed:
        return r
    stdout = "".join(json.dumps(o, indent="\t") + "\n" for o in kept_objs)
    return replace(r, stdout=stdout)


def _posn_excluded(item: dict, names: GitNames, excluded: frozenset[str]) -> bool:
    posn = item.get("posn") or ""
    # erclint posn is `abs/path:line:col`; rsplit keeps a Windows drive colon.
    path = posn.rsplit(":", 2)[0]
    return path != "" and names.of(path) in excluded


_JSON_FINDING_ENGINES = frozenset({"erclint", "javalint"})


def _aggregate_exit(results: list[EngineResult]) -> int:
    """Aggregate engine exit codes; promote erclint/javalint findings to nonzero.

    Both emit findings as JSON and exit 0 regardless (erclint's `-json` mode,
    handover #2; javalint mirrors it). tackbox is the layer that translates
    those findings into a failing aggregate exit.
    """
    max_code = 0
    for r in results:
        code = r.exit_code
        if (
            code == 0
            and r.engine_id in _JSON_FINDING_ENGINES
            and _erclint_has_findings(r.stdout)
        ):
            code = 1
        if code > max_code:
            max_code = code
    return max_code


def _erclint_has_findings(stdout: str) -> bool:
    try:
        return any(not finding.get("suppressed", False) for finding in parse_erclint_findings(stdout))
    except ValueError:
        # no-report: unparseable erclint output -> failing aggregate, never a false clean
        return True


def _compute_changed_scope(repo_root: Path, since: str | None) -> set[str]:
    """Union of dirty tree with (optional) three-dot diff against <since>.

    Dirty tree = files that differ from HEAD in the index or worktree,
    plus untracked. Three-dot diff = files changed on this branch since
    the merge-base with <since>; matches the PR-style question "what did
    I change on my branch." A two-dot diff would leak reverse-changes
    when <since> progresses after fork.
    """
    scope: set[str] = set()
    completed = proc.run_bytes(
        ["git", "diff", "--name-only", "-z", "HEAD"],
        cwd=repo_root,
        capture_output=True,
    )
    if completed.returncode != 0:
        # Fresh repo without any commits: HEAD does not resolve. Fail with a
        # clean tackbox message instead of a Python traceback on onboarding.
        err = proc.decode(completed.stderr).strip()
        raise ChangedScopeError(
            f"--changed / --since requires at least one commit ({err})"
        )
    scope.update(parse_git_diff_names(completed.stdout))
    scope.update(parse_ls_files_untracked(
        git(repo_root, "ls-files", "--others", "--exclude-standard", "-z").stdout))
    if since is not None:
        completed = proc.run_bytes(
            ["git", "diff", "--name-only", "-z", f"{since}...HEAD"],
            cwd=repo_root,
            capture_output=True,
        )
        if completed.returncode != 0:
            err = proc.decode(completed.stderr).strip()
            raise ChangedScopeError(f"--since={since}: {err or 'git diff failed'}")
        scope.update(parse_git_diff_names(completed.stdout))
    return scope


def _find_repo_root() -> Path:
    root = find_worktree()
    if root is None:
        raise GitError(f"not inside a git worktree: {Path.cwd()}")
    return root


def _print_banner(tackbox_root: Path) -> None:
    versions = resolve_hermetic_versions() if is_hermetic() else resolve_dev_versions(tackbox_root)
    parts = " ".join(f"{k}={versions[k]}" for k in _BANNER_ORDER)
    print(f"tackbox {__version__} {parts}", file=sys.stderr)


# -- Agent hook -----------------------------------------------------------
#
# Two hosts, one core. `tackbox hook` speaks Claude Code's event JSON and its
# exit-code contract; `tackbox hook-protocol` speaks the host-neutral
# protocol in hookproto. Both normalize into one `hookproto.Event`, run the same
# gates and lint arms, then render the closed semantic outcome for their host.

_HOOK_TOOLS = frozenset({"Edit", "Write", "MultiEdit"})
# Suppression markers: the pattern the approvals check (scopes / approvals)
# matches against the tree inventory. The markdown chars marker is not a
# suppression (D017), so it is deliberately absent here.
_MARKER_RE = re.compile(f"{unused_markers.MARKER_RE.pattern}|long-comment:")

# Pre: unverified must block before any ask; post: a policy result outranks a gap that only warns.
_PRE_PRECEDENCE = (
    hookproto.OutcomeKind.VIOLATION,
    hookproto.OutcomeKind.UNVERIFIED,
    hookproto.OutcomeKind.APPROVAL_REQUIRED,
)
_POST_PRECEDENCE = (
    hookproto.OutcomeKind.VIOLATION,
    hookproto.OutcomeKind.UNVERIFIED,
)
# The tool each host's agent replaces a whole file with; Codex has none.
_GATE_WRITERS = {
    "edit": "`write`",
    "write": "`write`",
    hookproto.BASH: "`write`",
    hookproto.EVAL: "`write`",
    "Edit": "Write",
    "MultiEdit": "Write",
    "Write": "Write",
    "Bash": "Write",
    "apply_patch": None,
    hookproto.SHELL: None,
}
# Only OMP's agent has the tool that asks the owner about one marker.
_MARKER_APPROVERS = frozenset({"edit", "write", hookproto.BASH, hookproto.EVAL})


def _run_hook() -> int:
    """Dispatch a Claude Code hook event read as JSON from stdin.

    Unknown / missing event -> exit 0 (forward-compat: never break another
    hook consumer). Unreadable stdin / bad JSON -> exit 1 + one stderr line
    (non-blocking). No version banner in hook mode.
    """
    event = _hook_stdin_payload()
    if event is None:
        return 1
    name = event.get("hook_event_name")
    if name == "PreToolUse":
        return _hook_pre(event)
    if name == "PostToolUse":
        return _hook_post(event)
    return 0


def _run_hook_protocol() -> int:
    """Dispatch one host-neutral protocol event and render one wire decision."""
    payload = _hook_stdin_payload()
    if payload is None:
        return 1
    try:
        event = hookproto.parse_request(payload)
    except hookproto.HookProtocolError as e:
        # no-report: malformed protocol has no safe phase to classify
        print(f"tackbox hook: {e}", file=sys.stderr)
        return 1
    outcome = _hook_outcome(event)
    print(hookproto.render_decision(outcome, event.phase))
    return 0


def _hook_stdin_payload() -> dict | None:
    """The hook event JSON object on stdin, or None after one stderr line."""
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            raise ValueError("hook event is not a JSON object")
    except (json.JSONDecodeError, ValueError, OSError) as e:
        # no-report: raw stdin boundary emits the documented one-line diagnostic
        print(f"tackbox hook: unreadable stdin: {e}", file=sys.stderr)
        return None
    return payload


def _hook_repository(location: str | None, *, target: bool = False) -> HookRepository:
    """Discover policy from a directory or a file's nearest existing parent."""
    directory: Path | None = None
    while True:
        try:
            if target:
                if directory is None:
                    directory = Path(location).resolve().parent
                if not stat.S_ISDIR(directory.stat().st_mode):
                    raise HookFileError(f"hook target parent is not a directory: {directory}")
                return _discover_hook_repository(str(directory))
            return _discover_hook_repository(location)
        except (HookInfrastructureError, OSError, ValueError, RuntimeError) as e:
            # no-report: repository discovery returns its explicit three-state result
            if (isinstance(e, FileNotFoundError) and directory is not None
                    and e.filename == str(directory) and directory.parent != directory):
                directory = directory.parent
                continue
            return HookRepository(HookRepositoryState.INFRASTRUCTURE_FAILURE, reason=str(e))


def _discover_hook_repository(cwd: str | None) -> HookRepository:
    """Discover a hook root, raising typed failures for the state boundary."""
    if not isinstance(cwd, str) or not cwd:
        raise HookInfrastructureError("event cwd is missing")
    cwd_path = Path(cwd)
    if not cwd_path.is_absolute():
        raise HookInfrastructureError(f"event cwd is not absolute: {cwd!r}")
    try:
        root = find_worktree(cwd)
    except (GitError, ValueError) as e:
        raise HookInfrastructureError(f"cannot discover hook repository: {e}") from e
    if root is None:
        return HookRepository(HookRepositoryState.INACTIVE)
    if not root.is_absolute():
        raise HookInfrastructureError(
            f"cannot parse hook repository root: relative root {str(root)!r}"
        )
    try:
        root = root.resolve()
        root_exists = stat.S_ISDIR(root.stat().st_mode)
        with os.scandir(root) as entries:
            root_has_dev_py = any(entry.name == "dev.py" and entry.is_file() for entry in entries)
    except (OSError, ValueError) as e:
        raise HookInfrastructureError(f"cannot inspect hook repository: {e}") from e
    if not root_exists:
        raise HookInfrastructureError(f"git rev-parse returned a missing root: {root}")
    if not root_has_dev_py:
        return HookRepository(HookRepositoryState.INACTIVE, root=root)
    return HookRepository(HookRepositoryState.ACTIVE, root=root)


def _hook_outcome(event: hookproto.Event) -> hookproto.Outcome:
    """Evaluate each target worktree before making one indivisible host decision."""
    if event.unknown:
        reason = event.unknown if event.phase == hookproto.PRE else f"tackbox hook: {event.unknown}"
        return _post_unverified_outcome(
            event, hookproto.Outcome(hookproto.OutcomeKind.UNVERIFIED, reason),
        )
    if event.text is not None:
        return _hook_event_outcome(None, event)
    if not event.targets:
        return hookproto.Outcome(hookproto.OutcomeKind.ALLOW)
    groups: dict[HookRepository, list[hookproto.Target]] = {}
    for target in event.targets:
        repository = _hook_repository(str(target.path), target=True)
        groups.setdefault(repository, []).append(target)
    outcomes: list[tuple[str, hookproto.Outcome]] = []
    for repository, targets in groups.items():
        label = (
            str(repository.root) if repository.root is not None
            else ", ".join(str(target.path) for target in targets)
        )
        outcome = _hook_event_outcome(repository, replace(event, targets=tuple(targets)))
        outcomes.append((label, outcome))

    def labelled(label: str, text: str) -> str:
        return f"{label}:\n{text}" if len(groups) > 1 else text

    precedence = _PRE_PRECEDENCE if event.phase == hookproto.PRE else _POST_PRECEDENCE
    kinds = {outcome.kind for _label, outcome in outcomes}
    kind = next((candidate for candidate in precedence if candidate in kinds), None)
    if kind is None:
        return hookproto.Outcome(hookproto.OutcomeKind.ALLOW)
    reasons = [labelled(label, outcome.reason) for label, outcome in outcomes if outcome.reason]
    unverified = [
        labelled(label, outcome.unverified) for label, outcome in outcomes if outcome.unverified
    ]
    return hookproto.Outcome(kind, "\n".join(reasons), "\n".join(unverified))


def _hook_event_outcome(
    repository: HookRepository | None, event: hookproto.Event
) -> hookproto.Outcome:
    """Render every typed hook infrastructure failure as an unverified outcome.
    A text event has no repository."""
    try:
        outcome = _hook_event_outcome_inner(repository, event)
    except HookInfrastructureError as e:
        # no-report: shared host boundary renders typed infrastructure as unverified
        outcome = hookproto.Outcome(
            hookproto.OutcomeKind.UNVERIFIED,
            f"tackbox hook: {e}",
        )
    return _post_unverified_outcome(event, outcome)


def _post_unverified_outcome(
    event: hookproto.Event, outcome: hookproto.Outcome
) -> hookproto.Outcome:
    """Add the retry-safety facts once before either host renders a post warning."""
    if event.phase != hookproto.POST or outcome.kind is not hookproto.OutcomeKind.UNVERIFIED:
        return outcome
    return hookproto.Outcome(
        hookproto.OutcomeKind.UNVERIFIED,
        "\n".join((
            "The mutation may already have landed.",
            f"Tackbox verification did not complete: {outcome.reason}",
            "Do not repeat the mutation; dev.py check remains required.",
        )),
        outcome.unverified,
    )

def _hook_event_outcome_inner(
    repository: HookRepository | None, event: hookproto.Event
) -> hookproto.Outcome:
    """Run the shared semantic core after repository discovery."""
    if repository is None:
        assert event.text is not None
        return _text_outcome(event.tool, event.text)
    if repository.state is HookRepositoryState.INFRASTRUCTURE_FAILURE:
        return hookproto.Outcome(hookproto.OutcomeKind.UNVERIFIED, repository.reason)
    if repository.state is HookRepositoryState.INACTIVE:
        removed_root_dev_py = (
            event.phase == hookproto.POST
            and repository.root is not None
            and _removes_root_dev_py(repository.root, event)
        )
        if removed_root_dev_py:
            return hookproto.Outcome(
                hookproto.OutcomeKind.UNVERIFIED,
                "root dev.py was removed or moved",
            )
        return hookproto.Outcome(hookproto.OutcomeKind.INACTIVE)
    assert repository.root is not None
    if event.phase == hookproto.PRE:
        return _hook_pre_decision(repository.root, event)
    return _hook_post_decision(repository.root, event)


# -- Claude Code adapter --------------------------------------------------


def _claude_event(phase: str, event: dict) -> hookproto.Event:
    """Normalize Claude's edit metadata into the shared policy event."""
    tool = event.get("tool_name")
    cwd = event.get("cwd")
    if not isinstance(tool, str):
        return hookproto.Event(
            phase=phase,
            tool="",
            unknown="Claude Code supplied a non-string tool name",
        )
    tool_input = event.get("tool_input")
    if tool == "Bash" and phase == hookproto.PRE:
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(command, str):
            return hookproto.Event(
                phase=phase,
                tool=tool,
                unknown="Claude Code supplied a Bash call with no string command",
            )
        return hookproto.Event(phase=phase, tool=tool, text=command)
    if tool not in _HOOK_TOOLS:
        return hookproto.Event(phase=phase, tool=tool)
    if not isinstance(tool_input, dict):
        return hookproto.Event(
            phase=phase,
            tool=tool,
            unknown="Claude Code supplied a non-object tool input",
        )
    file_path = tool_input.get("file_path")
    if not isinstance(file_path, str) or not file_path:
        return hookproto.Event(
            phase=phase,
            tool=tool,
            unknown="Claude Code supplied no non-empty string file path",
        )
    try:
        target = _claude_target(Path(file_path), tool, tool_input, cwd, phase)
    except hookproto.HookProtocolError as e:
        # no-report: malformed Claude tool input must deny before execution
        return hookproto.Event(
            phase=phase,
            tool=tool,
            unknown=f"Claude Code supplied malformed {tool} input: {e}",
        )
    return hookproto.Event(phase=phase, tool=tool, targets=(target,))


def _claude_target(
    path: Path, tool: str, tool_input: dict, cwd: object, phase: str
) -> hookproto.Target:
    """Validate Claude fields through the same strict protocol as OMP."""
    if not path.is_absolute():
        if not isinstance(cwd, str) or not Path(cwd).is_absolute():
            raise hookproto.HookProtocolError("relative Claude file path requires an absolute cwd")
        path = Path(cwd) / path
    target: dict[str, object] = {"path": str(path), "expectedPresent": True}
    if tool == "Write":
        target["op"] = hookproto.WRITE
        if phase == hookproto.PRE:
            target["content"] = _claude_string(tool_input, "content", "Write")
        elif "content" in tool_input:
            _claude_string(tool_input, "content", "Write")
        protocol_tool = hookproto.WRITE
    else:
        added = [new for new in _claude_new_strings(tool, tool_input) if new]
        target["op"] = hookproto.EDIT
        if phase == hookproto.POST and added:
            target["added"] = added
        protocol_tool = hookproto.EDIT
    request = {"phase": phase, "tool": protocol_tool, "targets": [target]}
    return hookproto.parse_request(request).targets[0]


def _claude_new_strings(tool: str, tool_input: dict) -> list[str]:
    """Each replacement's new_string, once every field of the call is valid."""
    if tool != "MultiEdit":
        return [_claude_edit(tool_input, "Edit")]
    edits = tool_input.get("edits")
    if not isinstance(edits, list) or not edits:
        raise hookproto.HookProtocolError("Claude Code MultiEdit edits must be a non-empty list")
    result = []
    for index, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise hookproto.HookProtocolError(
                f"Claude Code MultiEdit edits[{index}] must be an object"
            )
        result.append(_claude_edit(edit, f"MultiEdit edits[{index}]"))
    return result


def _claude_edit(values: dict, label: str) -> str:
    _claude_string(values, "old_string", label)
    new = _claude_string(values, "new_string", label)
    if type(values.get("replace_all", False)) is not bool:
        raise hookproto.HookProtocolError(f"Claude Code {label}.replace_all must be a boolean")
    return new


def _claude_string(values: dict, key: str, label: str) -> str:
    if key not in values:
        raise hookproto.HookProtocolError(f"Claude Code {label}.{key} is missing")
    value = values[key]
    if not isinstance(value, str):
        raise hookproto.HookProtocolError(f"Claude Code {label}.{key} must be a string")
    return value


def _hook_pre(event: dict) -> int:
    """Render the shared Pre outcome through Claude Code's permission surface."""
    outcome = _hook_outcome(_claude_event(hookproto.PRE, event))
    if outcome.kind is hookproto.OutcomeKind.APPROVAL_REQUIRED:
        return _hook_ask_reason(outcome.reason)
    if outcome.kind in {
        hookproto.OutcomeKind.VIOLATION,
        hookproto.OutcomeKind.UNVERIFIED,
    }:
        return _hook_deny_reason(outcome.reason)
    return 0


def _hook_post(event: dict) -> int:
    """Render a landed Claude mutation without hiding policy violations."""
    normalized = _claude_event(hookproto.POST, event)
    outcome = _hook_outcome(normalized)
    if outcome.kind is hookproto.OutcomeKind.UNVERIFIED:
        return _hook_unverified(outcome)
    if outcome.kind is not hookproto.OutcomeKind.VIOLATION:
        return 0
    for line in outcome.reason.splitlines():
        sys.stderr.write(line + "\n")
    return 2


def _hook_unverified(outcome: hookproto.Outcome) -> int:
    """Write a non-blocking post diagnostic without treating it as a policy hit."""
    if outcome.kind is not hookproto.OutcomeKind.UNVERIFIED:
        return 0
    text = outcome.reason
    sys.stderr.write(text if text.endswith("\n") else text + "\n")
    return 1


def _hook_ask_reason(reason: str) -> int:
    return _hook_permission_reason("ask", reason)


def _hook_deny_reason(reason: str) -> int:
    return _hook_permission_reason("deny", reason)


def _hook_permission_reason(decision: str, reason: str) -> int:
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": decision,
                    "permissionDecisionReason": reason,
                }
            }
        )
    )
    return 0


# -- Pre phase: the approval gates ----------------------------------------


def _approver_hint(tool: str, gates: Iterable[str]) -> str:
    if tool not in _MARKER_APPROVERS or approvals.FILENAME not in gates:
        return ""
    return ("To approve one marker, call `tackbox_approve` with the marked file and line."
            " Any other change needs the full text. ")


def _text_outcome(tool: str, text: str) -> hookproto.Outcome:
    """Refuse a bash or eval call whose text may write a gate file. The text names
    no repository, so this holds wherever the call runs."""
    try:
        verdict = textgate.check(text, shell=tool != hookproto.EVAL)
    except textgate.ShellParserError as e:
        raise HookInfrastructureError(f"cannot check this call's shell text: {e}") from e
    if not verdict.gates:
        return hookproto.Outcome(hookproto.OutcomeKind.ALLOW)
    named = ", ".join(verdict.gates)
    if tool == hookproto.EVAL:
        head = f"tackbox did not run this call: eval code that names {named} is refused whatever it does."
        reads = "Read it with a plain shell read, such as cat."
    else:
        head = (
            f"tackbox did not run this call: it names {named} in text that does not parse as Bash"
            f" ({verdict.unparsed})." if verdict.unparsed
            else f"tackbox did not run this call: it names {named} in shell text that is not only plain reads."
        )
        reads = (
            f"Shell text naming it passes only as plain reads: {textgate.PLAIN_READS}, in lists and"
            " pipes, with no `$x`, `$( )`, backquotes, `$(( ))`, `<( )`, or `@( )`, no here-document,"
            " and no redirection into it."
        )
    head += " A gate file changes only by a full new text, so the owner can approve the exact lines it adds."
    writer = _GATE_WRITERS[tool]
    if writer is None:
        remedy = "Codex cannot ask the owner; the owner edits it by hand."
    else:
        remedy = (f"{_approver_hint(tool, verdict.gates)}Read the whole current file raw, keep its unrelated"
                  f" lines, and replace it with {writer}.")
    return hookproto.Outcome(hookproto.OutcomeKind.VIOLATION, f"{head} {remedy} {reads}")


def _hook_pre_decision(
    root: Path, event: hookproto.Event
) -> hookproto.Outcome:
    """Classify a Pre mutation; typed policy failures reach the shared boundary."""
    gaps: list[str] = []
    refusals, asks = _pre_gates(root, event, gaps)
    debt = _pre_debt(root, event, gaps)
    if debt or refusals:
        outcome = hookproto.Outcome(
            hookproto.OutcomeKind.VIOLATION, "\n".join([*debt, *refusals, *asks])
        )
    elif asks:
        kind = hookproto.OutcomeKind.UNVERIFIED if gaps else hookproto.OutcomeKind.APPROVAL_REQUIRED
        outcome = hookproto.Outcome(kind, "\n".join(asks))
    else:
        outcome = hookproto.Outcome(hookproto.OutcomeKind.ALLOW)
    return _with_gaps(outcome, gaps)


def _pre_debt(root: Path, event: hookproto.Event, gaps: list[str]) -> list[str]:
    with _recorded_gap(gaps, "check the session debt"):
        if all(_same_path(target.path, root / approvals.FILENAME) for target in event.targets):
            return []
        debt = _hook_session_report(root, gaps)
        if debt.ok():
            return []
        fix_files = {u.file for u in debt.uncovered} | set(debt.unresolvable)
        fix_files.update(approvals.split_address(o.entry.address)[0] for o in debt.orphans)
        fix_files.add(approvals.FILENAME)
        names = GitNames(root, fix_files)
        if all(names.of(_hook_rel_strict(target.path, root)) in fix_files for target in event.targets):
            return []
        findings, _broken = _hook_lint(root, {u.file for u in debt.uncovered}, True, gaps)
        return approvals.render_blocks(debt, findings)
    return []


def _pre_gates(
    root: Path, event: hookproto.Event, gaps: list[str]
) -> tuple[list[str], list[str]]:
    refusals: list[str] = []
    asks: list[str] = []
    ordinary: list[str] = []
    for target in event.targets:
        with _recorded_gap(gaps, "check a target"):
            if _target_removes_root_dev_py(root, target):
                asks.append("remove or move root dev.py (disables the tackbox hook): dev.py")
            rel = _hook_rel_strict(target.path, root)
            gate = _gated_file(rel)
            if gate is None:
                ordinary.append(rel)
                continue
            refusal = _gate_refusal(event.tool, rel, target)
            if refusal is not None:
                refusals.append(refusal)
                continue
            ask = _gate_ask(gate, rel, _gained_lines(target))
            if ask is not None:
                asks.append(ask)
    with _recorded_gap(gaps, "resolve target attributes"):
        attrs = resolve_attributes(root, ordinary)
        for rel in ordinary:
            excluded = attrs.get(rel)
            if excluded:
                asks.append(
                    f"edit attribute-excluded file ({', '.join(excluded)}): {rel}"
                )
    return refusals, asks


def _removes_root_dev_py(root: Path, event: hookproto.Event) -> bool:
    """True when an event declares the removal or move of the hook root."""
    return any(_target_removes_root_dev_py(root, target) for target in event.targets)


def _target_removes_root_dev_py(root: Path, target: hookproto.Target) -> bool:
    """True when one declared source mutation would disable an active hook root."""
    return (
        target.operation in {hookproto.DELETE, hookproto.MOVE}
        and not target.expected_present
        and _same_path(target.path, root / "dev.py")
    )


def _gated_file(rel: str) -> str | None:
    """Which named gate owns repo-relative `rel` - the approval manifest, the
    reporters file, or a `.gitattributes` - or None for an ordinary file.
    Attributes govern their subtree, so a `.gitattributes` in any directory gates;
    root-only would be a hole. The two `.tackbox/` files are root-only: a
    same-named file elsewhere does not participate. Names match in any letter
    case, which is the same file on a case-insensitive filesystem."""
    folded = rel.lower()
    if folded == approvals.FILENAME:
        return approvals.FILENAME
    if folded == reporters.FILENAME:
        return reporters.FILENAME
    if Path(folded).name == ATTRIBUTES_FILENAME:
        return ATTRIBUTES_FILENAME
    return None


def _gate_refusal(tool: str, rel: str, target: hookproto.Target) -> str | None:
    """Why a gate-file mutation cannot run, or None for a full new text as written."""
    if target.operation == hookproto.WRITE:
        if not target.host_rewrites:
            return None
        return (
            f"tackbox did not run this call: the text for {rel} carries line prefixes from a read"
            " (`12:` or a `[path#TAG]` header), which the host strips before writing, so the owner"
            f" would approve other lines than the written ones. Re-read {rel} raw and send its"
            " clean text."
        )
    writer = _GATE_WRITERS[tool]
    if not target.expected_present:
        head = f"tackbox did not run this call: it deletes or moves away {rel}, which only the owner does."
        if writer is None:
            return f"{head} The owner edits it by hand."
        return f"{head} To drop lines from it, replace it with {writer} and the lines you keep."
    head = (
        f"tackbox did not run this call: {rel} takes only a complete new text, so the owner can"
        " approve the exact lines it adds."
    )
    if writer is None:
        return f"{head} Codex cannot ask the owner; the owner edits it by hand."
    return (
        f"{head} {_approver_hint(tool, (_gated_file(rel),))}Read the whole current file raw, without line"
        f" prefixes, keep its unrelated lines, and replace it with {writer}; send the edits of other files"
        " as a separate call."
    )


def _gate_ask(gate: str, rel: str, gained: list[str]) -> str | None:
    """The ask for the gated lines one gate file gains, or None when none is gated.

    One call adding several lines draws ONE ask (approved or rejected
    atomically); duplicates collapse to ` x<count>`, in lexicographic order."""
    if gate == approvals.FILENAME:
        return _joint_ask(gained, f"approve suppression marker in {rel}", f"approve {{total}} suppression markers in {rel}")
    if gate == reporters.FILENAME:
        return _joint_ask(gained, f"{rel} line added", f"add {{total}} {rel} lines")
    exclusions = [line for line in gained if _is_exclusion_line(line.strip())]
    return _joint_ask(exclusions, f"{rel} exclusion line added", f"add {{total}} {rel} exclusion lines")


def _joint_ask(lines: list[str], single: str, several: str) -> str | None:
    if not lines:
        return None
    added = Counter(lines)
    ordered = sorted(added)
    if len(lines) == 1:
        return f"{single}: {ordered[0]}"
    header = several.replace("{total}", str(len(lines))) + (
        " (Allow = all, Deny = none; re-add one by one to decide individually):"
    )
    body = [f"  {line}" + (f" x{added[line]}" if added[line] > 1 else "") for line in ordered]
    return "\n".join([header, *body])


def _gained_lines(target: hookproto.Target) -> list[str]:
    """The lines a full new text adds, as written. Lines compare trimmed, and the
    file's current occurrences of a line consume its matches first."""
    assert target.content is not None
    existing = Counter(line.strip() for line in _current_text(target.path).splitlines())
    gained: list[str] = []
    for line in target.content.splitlines():
        key = line.strip()
        if not key:
            continue
        if existing[key] > 0:
            existing[key] -= 1
        else:
            gained.append(line)
    return gained


def _current_text(path: Path) -> str:
    """The text a full replacement overwrites; empty when the file does not exist."""
    try:
        if not path.exists():
            return ""
        if not path.is_file():
            raise HookFileError(f"cannot replace {path}: not a regular file")
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise HookFileError(f"cannot read {path} before full replacement: {e}") from e


def _is_exclusion_line(line: str) -> bool:
    """True iff a `.gitattributes` line positively sets one of the three honored
    attributes for its pattern. The first whitespace token is the pattern; a later
    token that is a bare honored name or `<name>=<value>` with an excluding value
    sets it. `-name`, `!name`, `<name>=false`, a comment, and a non-honored
    attribute do not."""
    if line.startswith("#"):
        return False
    tokens = line.split()
    for tok in tokens[1:]:
        name, sep, value = tok.partition("=")
        if name not in EXCLUSION_ATTRIBUTES:
            continue
        if sep == "" or is_exclusion_value(value):
            return True
    return False


# -- Post phase: session debt and diff-scoped lint -------------------------


def _hook_post_decision(
    root: Path, event: hookproto.Event
) -> hookproto.Outcome:
    """Check landed file edits without attributing existing tree debt to them."""
    gaps: list[str] = []
    debt = _hook_session_report(root, gaps)
    snapshot, names = None, GitNames(root, ())
    if any(target.expected_present for target in event.targets):
        with _recorded_gap(gaps, "lint landed files"):
            snapshot = collect_snapshot(root)
            names = GitNames(root, snapshot.candidate_files())
    scope = _post_scope(root, event, names)
    gaps.extend(scope.failures)
    if approvals.FILENAME not in scope.touched:
        debt = approvals.Report(
            uncovered=[u for u in debt.uncovered if u.file in scope.touched],
            orphans=[o for o in debt.orphans
                     if approvals.split_address(o.entry.address)[0] in scope.touched],
            unresolvable=[path for path in debt.unresolvable if path in scope.touched],
        )
    files = set() if snapshot is None else set(scope.files)
    findings, broken = _hook_lint(root, files, bool(debt.uncovered), gaps, snapshot)
    blocks = approvals.render_blocks(debt, findings)
    blocks.extend(broken)
    visible = [finding for finding in _beside_uncovered(findings, debt) if not finding.suppressed]
    lint = _hook_findings_outcome(visible, scope.files)
    if lint.kind is hookproto.OutcomeKind.VIOLATION:
        blocks.append(lint.reason)
    if blocks:
        return _with_gaps(
            hookproto.Outcome(hookproto.OutcomeKind.VIOLATION, "\n".join(blocks)), gaps,
        )
    return _with_gaps(hookproto.Outcome(hookproto.OutcomeKind.ALLOW), gaps)


@contextmanager
def _recorded_gap(gaps: list[str], action: str):
    """Turn a known dependency failure in the block into a verification gap, so
    that it does not discard the violations established without it."""
    try:
        yield
    except (
        HookInfrastructureError,
        PathspecMagicError,
        reporters.ReportersError,
        approvals.ApprovalsError,
        scopes.ScopesError,
        GitError,
        EnginesStoreError,
        OSError,
        UnicodeDecodeError,
        subprocess.SubprocessError,
        proc.ChildStreamError,
    ) as e:
        # no-report: the gap reaches the host as the outcome's unverified text
        gaps.append(f"cannot {action}: {e}")


def _hook_session_report(root: Path, gaps: list[str]) -> approvals.Report:
    """The approvals debt of the changed files alone; empty, with a gap, when it
    cannot be read."""
    report = approvals.Report()
    with _recorded_gap(gaps, "inspect the worktree"):
        engines = active_engines()
        report = approvals.session_report(
            root, _MARKER_RE, lambda rel, language: lintable(rel, engines, language))
    return report


def _hook_lint(
    root: Path, files: set[str], no_cache: bool, gaps: list[str], snapshot: Snapshot | None = None
) -> tuple[list[Finding], list[str]]:
    """Located findings and Go compile-break lines in `files`; `gaps` receives
    every failure that left them unchecked."""
    findings: list[Finding] = []
    broken: list[str] = []
    if not files:
        return findings, broken
    with _recorded_gap(gaps, "lint landed files"):
        snapshot = snapshot or collect_snapshot(root)
        results, _warnings, _orphans = _lint_results(
            root, _tackbox_root(), ".", no_cache=no_cache, changed_scope=files, snapshot=snapshot, machine=True,
        )
        names = GitNames(root, snapshot.candidate_files())
        findings, broken, engine_gaps = _checked_findings(results or [], root, names)
        gaps.extend(engine_gaps)
    return findings, broken


def _post_scope(root: Path, event: hookproto.Event, names: GitNames) -> HookPostScope:
    """Build landed line scope while recording every failed verification edge."""
    files: dict[str, set[int] | None] = {}
    failures: list[str] = []
    touched: set[str] = set()
    for target in event.targets:
        try:
            rel = names.of(_hook_rel_strict(target.path, root))
            touched.add(rel)
            if not target.expected_present:
                continue
            affected, failure = _affected_for(target, rel)
        except (HookFileError, OSError) as e:
            # no-report: retain other targets while recording partial verification failure
            failures.append(str(e))
            continue
        if failure is not None:
            failures.append(failure)
        if rel not in files:
            files[rel] = affected
            continue
        prior = files[rel]
        files[rel] = None if prior is None or affected is None else prior | affected
    return HookPostScope(files, tuple(failures), frozenset(touched))


def _affected_for(
    target: hookproto.Target, rel: str
) -> tuple[set[int] | None, str | None]:
    """Return landed line scope (None: the whole file) and any widening failure;
    raise a typed failure when the landed file cannot be checked."""
    if not target.path.is_file():
        raise HookFileError(f"expected post file is absent: {rel}")
    if target.added_lines:
        return set(target.added_lines), None
    if not target.added:
        return None, None
    try:
        raw = target.path.read_bytes()
        text = raw.decode(sources.encoding(raw, sources.language(rel, raw)))
    except (OSError, UnicodeDecodeError) as e:
        raise HookFileError(f"cannot read expected post file {rel}: {e}") from e
    # Hosts normalize added text to LF even for CRLF files.
    lines, missing = _span_lines(re.sub("\r\n?", "\n", text), list(target.added))
    if missing:
        return (
            None,
            f"added fragment was not found in landed {rel}; lint widened to the whole file",
        )
    return lines, None


def _span_lines(content: str, substrings: list[str]) -> tuple[set[int], bool]:
    """Locate every added fragment and report whether any fragment was absent."""
    lines: set[int] = set()
    missing = False
    for sub in substrings:
        if not sub:
            continue
        start = 0
        found = False
        while (idx := content.find(sub, start)) >= 0:
            found = True
            first = content.count("\n", 0, idx) + 1
            lines.update(range(first, first + sub.count("\n") + 1))
            start = idx + 1
        if not found:
            missing = True
    return lines, missing


def _with_gaps(
    outcome: hookproto.Outcome, gaps: list[str]
) -> hookproto.Outcome:
    """Keep every verification gap visible without letting it hide a known violation."""
    if not gaps:
        return outcome
    detail = "\n".join(gaps)
    unverified = "\n".join(part for part in (outcome.unverified, detail) if part)
    if outcome.kind is hookproto.OutcomeKind.VIOLATION:
        return hookproto.Outcome(
            hookproto.OutcomeKind.VIOLATION,
            f"{outcome.reason}\nverification uncertainty: {detail}",
            unverified,
        )
    if outcome.kind is hookproto.OutcomeKind.UNVERIFIED:
        return hookproto.Outcome(
            hookproto.OutcomeKind.UNVERIFIED,
            f"{outcome.reason}\n{detail}",
            unverified,
        )
    return hookproto.Outcome(hookproto.OutcomeKind.UNVERIFIED, detail)


def _hook_findings_outcome(
    findings: list, scope: dict[str, set[int] | None]
) -> hookproto.Outcome:
    """Findings on touched lines are violations; pre-existing findings are brief."""
    on_diff, elsewhere = _partition_by_scope(findings, scope)
    if not on_diff:
        return hookproto.Outcome(hookproto.OutcomeKind.ALLOW)
    lines = [_finding_line(finding) for finding in on_diff]
    if elsewhere:
        lines.append(f"{len(elsewhere)} pre-existing elsewhere (dev.py check enforces)")
    return hookproto.Outcome(hookproto.OutcomeKind.VIOLATION, "\n".join(lines))


def _partition_by_scope(
    findings: list, scope: dict[str, set[int] | None]
) -> tuple[list, list]:
    """Split findings into touched and pre-existing locations."""
    on_diff: list = []
    elsewhere: list = []
    for finding in findings:
        # The parser stops anywhere past the edit, and no rule has checked the file.
        if finding.file is None or finding.rule in SYNTAX_ERRORS:
            on_diff.append(finding)
        elif finding.file not in scope:
            elsewhere.append(finding)
        elif (
            (affected := scope[finding.file]) is None
            or finding.line is None
            or finding.line in affected
        ):
            on_diff.append(finding)
        else:
            elsewhere.append(finding)
    return on_diff, elsewhere


def _finding_line(finding) -> str:
    """Render one stable hook finding line."""
    loc = (
        f"{finding.file}:{finding.line}"
        if finding.line is not None
        else (finding.file or "?")
    )
    if finding.message:
        return f"{loc}: {finding.rule}: {' '.join(finding.message.split())}"
    return f"{loc}: {finding.rule}"


def _located(results: list, root: Path) -> list:
    return [
        finding
        for result in results
        for finding in located_findings(result.engine_id, result.stdout, root)
    ]


def _checked_findings(
    results: list[EngineResult], root: Path, names: GitNames
) -> tuple[list[Finding], list[str], tuple[str, ...]]:
    """Located findings, Go compile-break lines, and the failure of each run
    that ended on anything else, whatever the other runs found."""
    try:
        broken = _hook_compile_break(results, root)
        findings = unused_markers.located(root, results, names)
        gaps: list[str] = []
        for result in results:
            for run in result.runs():
                if not run_failed(result.engine_id, run) or (
                    result.engine_id == "erclint" and only_compile_breaks(run)
                ):
                    continue
                detail = run.stderr.rstrip() or f"exit {run.exit_code} without a diagnostic"
                gaps.append(f"{result.engine_id} did not finish: {detail}")
    except ValueError as e:
        raise HookInfrastructureError(f"cannot parse linter output: {e}") from e
    return findings, broken, tuple(gaps)


_GO_COMPILE_ERR = re.compile(r"^(\S.*\.go):\d+:\d+: .")


def _go_compile_errors(run: EngineOutput, root: Path) -> list[tuple[str, str]]:
    """Return (repo-relative directory, diagnostic) pairs."""
    errors = []
    for line in run.stderr.splitlines():
        match = _GO_COMPILE_ERR.match(line)
        if match:
            directory = os.path.dirname(os.path.join(root, run.scope, match[1]))
            errors.append((os.path.relpath(directory, root).replace(os.sep, "/"), line.rstrip()))
    return errors


def _hook_compile_break(results: list, root: Path) -> list[str]:
    """One `package <p> does not compile; first error: <...>` line per package
    erclint could not build (pkg / pkg.test variants deduped); empty when the
    package built."""
    erc = next((r for r in results if r.engine_id == "erclint"), None)
    if erc is None:
        return []
    lines = []
    for run in erc.runs():
        packages = erclint_compile_broken_pkgs(run.stdout)
        if not packages:
            continue
        errors = _go_compile_errors(run, root)
        paths: dict[str, str] = {}
        if len(packages) > 1:
            # Without the paths each package gets the module's first error.
            with recorded_failure("go list", [run.scope], []):
                paths = codequality.package_paths(run, root)
        for package in packages:
            own = [line for directory, line in errors if paths.get(package, directory) == directory]
            first = own[0] if own else "none in its own files" if errors else "unknown"
            lines.append(f"package {package} does not compile; first error: {first}")
    return lines


# -- shared path helpers --------------------------------------------------


def _hook_rel_strict(target: Path, root: Path) -> str:
    """Return a scoped POSIX path, refusing any unresolved repository mismatch."""
    try:
        resolved_target = target.resolve()
        resolved_root = root.resolve()
    except (OSError, ValueError, RuntimeError) as e:
        raise HookFileError(f"cannot resolve hook target {target}: {e}") from e
    if not resolved_target.is_relative_to(resolved_root):
        raise HookFileError(f"hook target {target} is outside repository {root}")
    return resolved_target.relative_to(resolved_root).as_posix()


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except (OSError, ValueError, RuntimeError) as e:
        raise HookFileError(f"cannot resolve hook path {a}: {e}") from e


if __name__ == "__main__":
    sys.exit(main())
