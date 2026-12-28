"""Command line of the Python checks that lint one file at a time."""

import argparse
import json
import sys
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NoReturn

from .engines import SYNTAX_ERRORS, EngineResult, Finding, recorded_failure


def _lint(engine: str, findings: Callable[[str], Iterator[Finding]]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--files-from", type=Path, required=True)
    parser.add_argument("--machine", action="store_true")
    args = parser.parse_args()
    found = False
    failed: list[EngineResult] = []
    for path in args.files_from.read_text(encoding="utf-8").splitlines():
        located = None
        with recorded_failure(engine, [path], failed):
            located = list(findings(path))
        if located is None:
            continue
        for finding in located:
            if args.machine:
                print(json.dumps(vars(finding)))
            elif not finding.suppressed:
                print(f"{path}:{finding.line}: {finding.rule}: {finding.message}")
            found |= not finding.suppressed
        if args.machine and not any(finding.rule in SYNTAX_ERRORS for finding in located):
            print(json.dumps({"checked": path}))
    for failure in failed:
        sys.stderr.write(failure.stderr)
    return 2 if failed else int(found)


def run(engine: str, findings: Callable[[str], Iterator[Finding]]) -> NoReturn:
    """Exit 0 when clean, 1 on findings, 2 when the check of any file failed."""
    # The isolated interpreter ignores PYTHONUTF8; the parent decodes both pipes as UTF-8.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        code = _lint(engine, findings)
    except Exception as error:
        # Python exits 1 on a crash, which here means findings.
        traceback.print_exc()
        raise SystemExit(2) from error
    sys.exit(code)
