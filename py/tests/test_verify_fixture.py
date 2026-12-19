"""scripts/verify_fixture.py: what the release workflows accept as a working install."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import verify_fixture  # noqa: E402
from materialize_fixture import EXPECTED_FINDINGS  # noqa: E402

# A tackbox stand-in: `lint` writes the spec's report and exits with its code;
# `hook-protocol` answers each request from the spec, keyed by text or phase.
_FAKE = """\
import json, sys
spec = json.load(open(sys.argv[1]))
args = sys.argv[2:]
if args[0] == "lint":
    with open(args[args.index("--codequality") + 1], "w") as report:
        json.dump(spec["issues"], report)
    sys.exit(spec["lint_exit"])
request = json.load(sys.stdin)
print(json.dumps(spec["hook"][request.get("text") or request["phase"]]))
"""

_PLANTED = [{"check_name": name, "location": {"path": path}} for name, path in sorted(EXPECTED_FINDINGS)]
_ENGINE_ERROR = {"check_name": "tackbox-engine-error", "location": {"path": "notes.md"}}
_WRITE = "echo x >> .gitattributes"
_READ = "cat .gitattributes"
_HOOK = {
    "pre": verify_fixture.ALLOW,
    _WRITE: {"decision": "block", "reason": "it names .gitattributes outside a plain read"},
    _READ: verify_fixture.ALLOW,
    "post": {"decision": "block", "reason": "pkga/violate.go:7: errcheck: ERC001: err-branch must propagate"},
}
_UNVERIFIED = {"decision": "block", "reason": "cannot check this call's shell text: erclint failed",
               "unverified": "cannot check this call's shell text: erclint failed"}


def _verify(tmp_path: Path, check: str, **spec) -> int:
    fake = tmp_path / "tackbox.py"
    fake.write_text(_FAKE)
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps({"lint_exit": 1, "issues": _PLANTED, "hook": _HOOK, **spec}))
    return verify_fixture.main([check, str(tmp_path), sys.executable, str(fake), str(spec_file)])


@pytest.mark.parametrize("spec,problem", [
    ({}, None),
    ({"issues": [*_PLANTED, _ENGINE_ERROR]}, "engine errors"),
    ({"issues": _PLANTED[1:]}, "planted findings missing from the report"),
    ({"lint_exit": 2}, "lint exited 2, not 1"),
])
def test_lint_needs_exit_1_every_planted_finding_and_no_engine_error(tmp_path, capsys, spec, problem):
    code = _verify(tmp_path, "lint", **spec)
    err = capsys.readouterr().err
    assert code == (0 if problem is None else 1), err
    assert problem is None or problem in err


@pytest.mark.parametrize("answers,problem", [
    ({}, None),
    ({_WRITE: _UNVERIFIED, _READ: _UNVERIFIED}, "a shell write to .gitattributes"),
    ({_READ: _HOOK[_WRITE]}, "a plain shell read of .gitattributes"),
])
def test_hook_needs_the_shell_write_refused_and_the_read_allowed_by_the_parser(tmp_path, capsys, answers, problem):
    code = _verify(tmp_path, "hook", hook={**_HOOK, **answers})
    err = capsys.readouterr().err
    assert code == (0 if problem is None else 1), err
    assert problem is None or problem in err
