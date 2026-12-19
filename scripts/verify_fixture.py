"""Check a tackbox install against a materialized fixture repo.

`hook` sends the agent hook canaries through `hook-protocol`: a shell write to a
gate file and a plain read of it, both classified by the packaged
`erclint -shell-syntax`, an edit outside the repo, and a landed write of a planted
violation. `lint` requires exit 1, no engine error, and every planted finding in
the CodeClimate report. The release workflows and the Termux smoke share it, so
every channel holds an install to one definition of working.

usage: verify_fixture.py {hook,lint} <fixture-dir> <tackbox command...>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from materialize_fixture import EXPECTED_FINDINGS

ALLOW = {"decision": "allow", "reason": ""}


def hook(tackbox: list[str], fixture: Path) -> list[str]:
    outside = Path(tempfile.gettempdir()) / "tackbox-canary.txt"
    canaries = (
        ("an edit outside the repo", {
            "phase": "pre", "tool": "edit",
            "targets": [{"path": str(outside), "op": "edit", "expectedPresent": True}],
        }, lambda r: r == ALLOW),
        # A refusal without `unverified` is a policy verdict, not a parser failure.
        ("a shell write to .gitattributes", {"phase": "pre", "tool": "bash", "text": "echo x >> .gitattributes"},
         lambda r: r.get("decision") == "block" and "unverified" not in r and ".gitattributes" in r.get("reason", "")),
        ("a plain shell read of .gitattributes", {"phase": "pre", "tool": "bash", "text": "cat .gitattributes"},
         lambda r: r == ALLOW),
        ("a landed write of the planted ERC001", {
            "phase": "post", "tool": "write",
            "targets": [{"path": str(fixture / "pkga" / "violate.go"), "op": "write", "expectedPresent": True}],
        }, lambda r: r.get("decision") == "block" and "ERC001" in r.get("reason", "")),
    )
    problems = []
    for name, request, accepted in canaries:
        completed = subprocess.run([*tackbox, "hook-protocol"], input=json.dumps(request), cwd=fixture,
                                   capture_output=True, text=True, encoding="utf-8")
        print(f"{name}: {completed.stdout.strip()}", flush=True)
        sys.stderr.write(completed.stderr)
        try:
            response = json.loads(completed.stdout)
        except ValueError as error:
            raise SystemExit(
                f"verify_fixture: {name}: hook-protocol exited {completed.returncode} without a JSON decision"
            ) from error
        if completed.returncode != 0 or not isinstance(response, dict) or not accepted(response):
            problems.append(f"{name}: unexpected hook-protocol exit {completed.returncode} with {response!r}")
    return problems


def lint(tackbox: list[str], fixture: Path) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="tackbox-verify-") as scratch:
        report = Path(scratch) / "quality.json"
        completed = subprocess.run([*tackbox, "lint", ".", "--no-cache", "--codequality", str(report)], cwd=fixture)
        print(f"lint exit={completed.returncode}", flush=True)
        problems = [] if completed.returncode == 1 else [
            f"lint exited {completed.returncode}, not 1 on the planted violations"]
        if not report.is_file():
            return [*problems, "lint wrote no --codequality report"]
        issues = json.loads(report.read_text(encoding="utf-8"))
    errors = [issue for issue in issues if issue["check_name"] == "tackbox-engine-error"]
    if errors:
        problems.append(f"engine errors: {json.dumps(errors)}")
    found = {(issue["check_name"], issue["location"]["path"]) for issue in issues}
    missing = sorted(EXPECTED_FINDINGS - found)
    if missing:
        problems.append(f"planted findings missing from the report: {missing}")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("check", choices=("hook", "lint"))
    ap.add_argument("fixture", type=Path, help="a repo scripts/materialize_fixture.py wrote")
    ap.add_argument("tackbox", nargs=argparse.REMAINDER, help="the command that runs tackbox")
    args = ap.parse_args(argv)
    if not args.tackbox:
        ap.error("the tackbox command is missing")
    found = shutil.which(args.tackbox[0])
    if found is None:
        ap.error(f"{args.tackbox[0]} is not an executable")
    # Absolute, since the checks run in the fixture.
    tackbox = [os.path.abspath(found), *args.tackbox[1:]]
    problems = (hook if args.check == "hook" else lint)(tackbox, args.fixture.resolve())
    for problem in problems:
        print(f"verify_fixture: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
