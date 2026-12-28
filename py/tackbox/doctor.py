"""`tackbox doctor`: runtime verification of a hermetic install.

Contract: exit 0 all-ok, 1 any-fail, 2 usage. All checks always run
(no short-circuit). One `ok/fail <id>: <detail>` line per check on
stdout, ending with `doctor: N checks, M failed`. Between the check
lines and that summary sits the informational `attributes` section
(local divergence conditions) - never a check, no exit-code effect, and
absent when nothing holds.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from . import engines as engines_mod
from . import proc, psgrammar, store
from .gitfiles import GitError, collect_snapshot, find_worktree
from .hashing import sha256_file, sha256_tree
from .source_set import EXCLUSION_ATTRIBUTES, Snapshot

_STORE_TOOLS = ("opengrep", "jscpd", "node", "npm-packages", psgrammar.NAME)
_OWN_BINARIES = ("erclint", "erclint-opengrep", "tackbox-mdlint")


@dataclass(frozen=True)
class CheckResult:
    check_id: str
    ok: bool
    detail: str


def run(out: TextIO) -> int:
    sources = _listed_sources()
    checks = _run_all_checks(sources)
    for c in checks:
        status = "ok" if c.ok else "fail"
        out.write(f"{status} {c.check_id}: {c.detail}\n")
    if not isinstance(sources, GitError):
        _attributes_section(out)
    failed = sum(1 for c in checks if not c.ok)
    out.write(f"doctor: {len(checks)} checks, {failed} failed\n")
    return 0 if failed == 0 else 1


def _run_all_checks(sources: Snapshot | GitError | None) -> list[CheckResult]:
    if isinstance(sources, GitError):
        unlisted = f"cannot list the source files: {' '.join(str(sources).split())}"
        toolchains = [CheckResult(name, False, unlisted) for name in ("go-toolchain", "java-toolchain")]
    else:
        toolchains = [_check_go_toolchain(sources), _check_java_toolchain(sources)]
    return [
        _check_platform(),
        *(_check_store(name) for name in _STORE_TOOLS),
        _check_payload_checksums(),
        _check_binaries_start(),
        _check_git_in_path(),
        *toolchains,
        _check_ast_grep(),
    ]


def _listed_sources() -> Snapshot | GitError | None:
    try:
        return _resolve_source_snapshot()
    except GitError as error:
        # no-report: the toolchain checks fail with it, and the other checks still run
        return error


def _resolve_source_snapshot() -> Snapshot | None:
    """Outside a repository neither toolchain is required."""
    root = find_worktree()
    return None if root is None else collect_snapshot(root)


def _snapshot_has_ext(snapshot: Snapshot | None, ext: str) -> bool:
    """True iff the shared snapshot's INCLUDED files carry `ext`. An
    attribute-excluded file is not a lint target, so a tree whose only sources of
    a language are excluded needs no toolchain for it."""
    return snapshot is not None and any(f.endswith(ext) for f in snapshot.included)


# -- attributes section (informational, not a check) -----------------------


def _attributes_section(out: TextIO) -> None:
    """Report local conditions that can make a run diverge from a clean-CI run:
    an info/attributes or an untracked/ignored carrier mentioning the exclusion
    attributes, a tracked carrier whose index state hides content from diff, a
    neutralized attribute source override. Strictly informational - never a check,
    no exit-code or tally effect. Class order is pinned; paths are lexicographic
    within a class; the whole section is absent when no condition holds."""
    root = find_worktree()
    if root is None:
        return
    lines: list[str] = []
    lines += _info_attributes_lines(root)
    lines += _untracked_carrier_lines(root)
    lines += _carrier_index_state_lines(root)
    lines += _attr_source_override_lines(root)
    if not lines:
        return
    out.write("attributes: local divergence conditions (informational, not a check):\n")
    for line in lines:
        out.write(f"  {line}\n")


def _mentions_attrs(content: str | None) -> bool:
    return content is not None and any(a in content for a in EXCLUSION_ATTRIBUTES)


def _is_gitattributes(rel: str) -> bool:
    return rel == ".gitattributes" or rel.endswith("/.gitattributes")


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _info_attributes_lines(root: Path) -> list[str]:
    """The effective info/attributes, located via `git rev-parse --git-path` (in a
    linked worktree it lives in the common git dir), when it mentions the
    exclusion attributes."""
    completed = proc.run(
        ["git", "rev-parse", "--git-path", "info/attributes"],
        cwd=root, capture_output=True,
    )
    if completed.returncode != 0:
        return []
    shown = completed.stdout.strip()
    path = Path(shown) if os.path.isabs(shown) else root / shown
    if not path.is_file() or not _mentions_attrs(_read_text(path)):
        return []
    return [f"info/attributes mentions exclusion attributes: {shown}"]


def _untracked_carrier_lines(root: Path) -> list[str]:
    """Untracked or ignored `.gitattributes` carriers mentioning the attributes -
    present locally but never in a fresh CI clone."""
    carriers: set[str] = set()
    for extra in (["--exclude-standard"], ["--ignored", "--exclude-standard"]):
        raw = proc.run_bytes(
            ["git", "ls-files", "--others", *extra, "-z"],
            cwd=root, capture_output=True,
        ).stdout
        for chunk in raw.split(b"\0"):
            rel = proc.decode(chunk)
            if rel and _is_gitattributes(rel):
                carriers.add(rel)
    lines: list[str] = []
    for rel in sorted(carriers):
        path = root / rel
        if path.is_file() and _mentions_attrs(_read_text(path)):
            lines.append(f"untracked .gitattributes mentions exclusion attributes: {rel}")
    return lines


def _carrier_index_state_lines(root: Path) -> list[str]:
    """Tracked `.gitattributes` carriers whose index state hides their content
    from an ordinary diff: skip-worktree / assume-unchanged bits, unmerged, or
    missing from the worktree. `git ls-files -v -z` tags each entry."""
    raw = proc.run_bytes(
        ["git", "ls-files", "-v", "-z"], cwd=root, capture_output=True
    ).stdout
    lines: list[str] = []
    states: list[tuple[str, str]] = []
    for chunk in raw.split(b"\0"):
        text = proc.decode(chunk)
        tag, sep, rel = text.partition(" ")
        if not sep or not _is_gitattributes(rel):
            continue
        state = _index_state(tag, root, rel)
        if state is not None and _mentions_attrs(_carrier_content(root, rel)):
            states.append((rel, state))
    for rel, state in sorted(states):
        lines.append(f"carrier index state hides content from diff: {rel} ({state})")
    return lines


def _index_state(tag: str, root: Path, rel: str) -> str | None:
    if not (root / rel).is_file():
        return "missing"
    if tag == "S":
        return "skip-worktree"
    if tag == "M":
        return "unmerged"
    if tag.islower():
        return "assume-unchanged"
    return None


def _carrier_content(root: Path, rel: str) -> str | None:
    """The carrier's content: the worktree copy when present, else the staged blob
    (a missing carrier still has its index content to inspect)."""
    path = root / rel
    if path.is_file():
        return _read_text(path)
    completed = proc.run(
        ["git", "show", f":{rel}"], cwd=root, capture_output=True
    )
    return completed.stdout if completed.returncode == 0 else None


def _attr_source_override_lines(root: Path) -> list[str]:
    """A neutralized attribute source override (`attr.tree` config or a set
    GIT_ATTR_SOURCE). The trailing `-c attr.tree=` neutralizes it for tackbox runs
    (verified on git 2.50.1); this line reports that it is present, not a failure.
    (A git version where the neutralization does not hold would instead warrant the
    conditional `attribute source override detected (unsupported; ...)` line - not
    emitted here, as the test matrix proves the neutralization holds.)"""
    overrides: list[str] = []
    completed = proc.run(
        ["git", "config", "--get", "attr.tree"], cwd=root, capture_output=True
    )
    if completed.returncode == 0 and completed.stdout.strip():
        overrides.append(f"attr.tree={completed.stdout.strip()}")
    env_source = os.environ.get("GIT_ATTR_SOURCE")
    if env_source:
        overrides.append(f"GIT_ATTR_SOURCE={env_source}")
    return [
        f"neutralized attribute source override: {o}" for o in sorted(overrides)
    ]


def _check_platform() -> CheckResult:
    resolved = store.platform_key()
    if resolved is None:
        return CheckResult(
            "platform", False,
            f"unsupported: {sys.platform}/{platform.machine().lower()}",
        )
    if not engines_mod.is_hermetic():
        return CheckResult(
            "platform", True, f"{resolved} (dev mode; hermetic checks skipped)"
        )
    data = engines_mod.load_engines_json()
    baked = data.get("platform")
    if baked and baked != resolved:
        return CheckResult(
            "platform", False,
            f"wheel built for {baked}, running on {resolved}",
        )
    return CheckResult("platform", True, resolved)


def _check_store(name: str) -> CheckResult:
    # An empty store is normal on first use; a modified entry is not.
    if not engines_mod.is_hermetic():
        return CheckResult(name, True, "skipped (dev mode)")
    try:
        if name == psgrammar.NAME:
            psgrammar.build()
        tool = engines_mod.tool(name)
        problem = store.verify(tool.entry) if tool.entry is not None else None
        if problem is None and name == "npm-packages":
            problem = _unresolved_modules(tool)
        if problem is None and name == psgrammar.NAME:
            problem = _parser_problem(tool)
        detail = problem or _provenance(tool)
    except (OSError, engines_mod.EnginesStoreError) as e:
        # no-report: doctor reports the store error via CheckResult (no short-circuit)
        return CheckResult(name, False, str(e))
    return CheckResult(name, problem is None, detail)


def _unresolved_modules(packages: engines_mod.Tool) -> str | None:
    missing = engines_mod.unresolvable_npm_modules()
    if not missing:
        return None
    node = engines_mod.tool("node")
    return (f"node {node.version} at {node.path} cannot resolve {', '.join(missing)} from {packages.path}; "
            f"remove {packages.entry} to install them again")


def _parser_problem(parser: engines_mod.Tool) -> str | None:
    psgrammar.load()
    if parser.version == psgrammar.VERSION:
        return None
    return f"version {parser.version} != pinned {psgrammar.VERSION} ({parser.path})"


def _provenance(tool: engines_mod.Tool) -> str:
    if tool.name == "npm-packages":
        return f"the pinned lockfile's packages at {tool.path} (npm ci)"
    if tool.origin == "store":
        return f"{tool.version} at {tool.path} (from {store.record(tool.entry)['recipe']['source_url']})"
    if tool.origin == "python":
        return f"{tool.version} at {tool.path} (installed with tackbox)"
    if tool.origin == "system":
        return f"{tool.version} at {tool.path} (system, fits {engines_mod.NODE_RANGE})"
    if tool.name == "ast-grep":
        pinned = engines_mod.AST_GREP_VERSION
    else:
        pin = engines_mod.tool_pins().get(tool.name)
        pinned = pin["version"] if pin else None
    if pinned is None:
        note = "no build is pinned for this platform"
    elif pinned == tool.version:
        note = "the pinned version"
    else:
        note = f"differs from the pinned {pinned}"
    return f"{tool.version} at {tool.path} ({engines_mod.USE_INSTALLED_ENV}; {note})"


def _check_payload_checksums() -> CheckResult:
    if not engines_mod.is_hermetic():
        return CheckResult(
            "payload-checksums", True, "skipped (dev mode)"
        )
    data = engines_mod.load_engines_json()
    entries = data.get("engines", [])
    roots = {"tackbox": engines_mod._TACKBOX_PKG_ROOT}
    mismatches: list[str] = []
    missing: list[str] = []
    for entry in entries:
        rel_path = entry.get("path")
        expected = entry.get("sha256")
        if not rel_path or not expected:
            continue
        top, _, tail = rel_path.partition("/")
        if not tail:
            continue
        root = roots.get(top)
        if root is None:
            continue
        target = root / tail
        if target.is_dir():
            # A directory entry carries a tree digest; a file digest here would
            # silently verify nothing.
            actual = sha256_tree(target)
        elif target.is_file():
            actual = sha256_file(target)
        else:
            missing.append(rel_path)
            continue
        if actual != expected:
            mismatches.append(rel_path)
    if missing or mismatches:
        parts = []
        if missing:
            parts.append(f"missing {', '.join(missing)}")
        if mismatches:
            parts.append(f"sha256 mismatch {', '.join(mismatches)}")
        return CheckResult(
            "payload-checksums", False, "; ".join(parts)
        )
    return CheckResult(
        "payload-checksums", True, f"{len(entries)} entries verified"
    )


def _check_binaries_start() -> CheckResult:
    if not engines_mod.is_hermetic():
        return CheckResult(
            "binaries-start", True, "skipped (dev mode)"
        )
    tackbox_bin = engines_mod._TACKBOX_PKG_ROOT / "bin"
    names = [*_OWN_BINARIES, "opengrep", "node", "jscpd"]
    failures: list[str] = []
    for name in names:
        try:
            if name in _OWN_BINARIES:
                exe = tackbox_bin / engines_mod.exe_name(name)
            else:
                exe = engines_mod.tool(name).path
            # Newly unpacked binaries can wait behind Windows antivirus scanning.
            completed = proc.run_bytes([str(exe), "--version"], capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired, engines_mod.EnginesStoreError) as e:
            # no-report: doctor collects every failure to report them all (no short-circuit)
            failures.append(f"{name}({e})")
            continue
        rc = completed.returncode
        reason = next((f": {line}" for line in proc.decode(completed.stderr).splitlines() if line.strip()), "")
        if rc < 0:
            failures.append(f"{name}(signal={-rc}{reason})")
            continue
        if rc != 0:
            failures.append(f"{name}(exit={rc}{reason})")
    if failures:
        return CheckResult("binaries-start", False, ", ".join(failures))
    return CheckResult("binaries-start", True, f"{len(names)} binaries respond")


def _check_git_in_path() -> CheckResult:
    found = shutil.which("git")
    if not found:
        return CheckResult("git-in-path", False, "git not found in PATH")
    return CheckResult("git-in-path", True, found)


def _check_ast_grep() -> CheckResult:
    """Pin the grammar version because it determines suppression identities;
    an installed one under the opt-in is reported, not refused."""
    try:
        tool = engines_mod.tool("ast-grep")
        version = engines_mod.probe_version(tool.path)
        problem = store.verify(tool.entry) if tool.entry is not None else None
    except engines_mod.EnginesStoreError as e:
        # no-report: doctor reports the ast-grep probe failure via CheckResult (no short-circuit)
        return CheckResult("ast-grep", False, f"cannot run ast-grep: {e}")
    if problem is not None:
        return CheckResult("ast-grep", False, problem)
    if tool.origin == "installed":
        return CheckResult("ast-grep", True, _provenance(tool))
    if version != engines_mod.AST_GREP_VERSION:
        return CheckResult(
            "ast-grep", False, f"version {version} != pinned {engines_mod.AST_GREP_VERSION} ({tool.path})"
        )
    return CheckResult("ast-grep", True, f"{tool.path} ({version})")


def _check_go_toolchain(snapshot: Snapshot | None) -> CheckResult:
    needed = _snapshot_has_ext(snapshot, ".go")
    found = shutil.which("go")
    if not needed:
        return CheckResult(
            "go-toolchain", True,
            found or "not needed (no .go files in source set)",
        )
    if not found:
        return CheckResult(
            "go-toolchain", False,
            "source set has .go files but `go` not on PATH",
        )
    return CheckResult("go-toolchain", True, found)


_JAVA_MIN_MAJOR = 17


def _check_java_toolchain(snapshot: Snapshot | None) -> CheckResult:
    """javalint runs on the system `java` (like erclint on `go`); the jar targets
    Java 17. Gate presence AND version so a too-old JVM fails loudly here rather
    than as an opaque class-version error mid-lint."""
    needed = _snapshot_has_ext(snapshot, ".java")
    found = shutil.which("java")
    if not needed:
        return CheckResult(
            "java-toolchain", True,
            found or "not needed (no .java files in source set)",
        )
    if not found:
        return CheckResult(
            "java-toolchain", False,
            "source set has .java files but `java` not on PATH",
        )
    major = _java_major_version(found)
    if isinstance(major, str):
        return CheckResult("java-toolchain", False, major)
    if major < _JAVA_MIN_MAJOR:
        return CheckResult(
            "java-toolchain", False,
            f"java {major} < {_JAVA_MIN_MAJOR} required for javalint ({found})",
        )
    return CheckResult("java-toolchain", True, f"{found} (java {major})")


def _java_major_version(java: str) -> int | str:
    """Return the major version or a diagnostic."""
    try:
        completed = proc.run(
            [java, "-version"], capture_output=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as error:
        # no-report: doctor reports the unparseable/absent java via CheckResult
        return f"cannot run {java} -version: {error}"
    text = completed.stderr or completed.stdout
    m = re.search(r'version "(\d+)(?:\.(\d+))?', text)
    if completed.returncode != 0 or not m:
        return (f"cannot determine java version from {java}: exit {completed.returncode}; "
                f"{' '.join(text.split()) or 'no output'}")
    major = int(m.group(1))
    # Legacy scheme `1.N` (1.8 = Java 8); modern scheme is the feature number.
    if major == 1 and m.group(2):
        return int(m.group(2))
    return major
