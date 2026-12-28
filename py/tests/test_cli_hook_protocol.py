"""Behavioral coverage of the host-neutral hook command and its shared core."""

from __future__ import annotations

import json
import subprocess
import sys
import pytest
from pathlib import Path

from conftest import GO_MODULE_FAILURES, break_gitdir, commit_all, git, init_repo, tackbox_env

from tackbox import cli, engines, hookproto
from tackbox.gitfiles import GitNames

TACKBOX_ROOT = Path(__file__).resolve().parents[2]

SVELTE_SWALLOW = "<script>\ntry { f() } catch (e) {}\n</script>\n"
SVELTE_CLEAN = "<script>\nexport let name = 'x'\n</script>\n"
PY_SWALLOW = "def run():\n    try:\n        work()\n    except ValueError:\n        pass\n"
PY_MARKED = PY_SWALLOW.replace("        pass\n", "        # no-report: the caller retries\n        pass\n")

MANIFEST_ENTRY = "app/svc.py#Handler.process: no-report: legacy path, covered upstream"


def _repo(root: Path) -> None:
    (root / "dev.py").write_text("# stub dev.py so the hook guard fires\n")
    init_repo(root, commit=True)


def _run(payload: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "tackbox.cli", "hook-protocol"],
        input=payload,
        cwd=TACKBOX_ROOT,
        env=tackbox_env(),
        capture_output=True,
        text=True,
    )


def _event(phase: str, tool: str, targets: list[dict]) -> dict:
    # One target dict serves both phases: a write's new text is a pre field, landed-line scope a post one.
    phase_only = "content" if phase == "post" else "added"
    return {
        "phase": phase,
        "tool": tool,
        "targets": [{key: value for key, value in target.items() if key != phase_only} for target in targets],
    }


def _write_target(root: Path, rel: str, content: str) -> dict:
    return {
        "path": str(root / rel),
        "op": "write",
        "expectedPresent": True,
        "content": content,
    }


def _edit_target(root: Path, rel: str, added: list[str] | None = None, **fields) -> dict:
    target = {"path": str(root / rel), "op": "edit", "expectedPresent": True, **fields}
    if added:
        target["added"] = added
    return target


def _manifest_write(root: Path, content: str) -> dict:
    return _event("pre", "write", [_write_target(root, ".tackbox/approvals", content)])




def _decision(r: subprocess.CompletedProcess) -> dict:
    assert r.returncode == 0, f"a reached decision always exits 0:\n{r.stdout}\n{r.stderr}"
    assert r.stdout.strip().count("\n") == 0, f"expected one decision object:\n{r.stdout}"
    return json.loads(r.stdout)


def _decide(event: dict) -> dict:
    return _decision(_run(json.dumps(event)))


def _no_decision(payload: str) -> subprocess.CompletedProcess:
    r = _run(payload)
    assert r.returncode == 1, f"an unspeakable request exits 1:\n{r.stdout}\n{r.stderr}"
    assert r.stdout == "", f"no decision may be printed:\n{r.stdout}"
    assert r.stderr.strip() != "", "one stderr line expected"
    assert r.stderr.strip().count("\n") == 0, f"exactly one line:\n{r.stderr}"
    assert "Traceback" not in r.stderr, r.stderr
    return r


# -- protocol validation: no decision, never a traceback


def test_unknown_phase_is_no_decision(tmp_path):
    _repo(tmp_path)
    event = _event("during", "edit", [])
    r = _no_decision(json.dumps(event))
    assert "phase must be" in r.stderr, r.stderr


def test_malformed_target_is_no_decision(tmp_path):
    _repo(tmp_path)
    event = _event("post", "edit", [_edit_target(tmp_path, "a.py", [7])])
    r = _no_decision(json.dumps(event))
    assert "added must be a non-empty list of non-empty strings" in r.stderr, r.stderr

def test_relative_target_is_no_decision(tmp_path):
    _repo(tmp_path)
    event = _event("pre", "edit", [{"path": "relative.py"}])
    r = _no_decision(json.dumps(event))
    assert "targets[0].path must be absolute" in r.stderr, r.stderr


@pytest.mark.parametrize("field", ["cwd", "succeeded", "targetless", "unknown"])
def test_a_field_outside_the_wire_is_no_decision(tmp_path, field):
    event = _event("post", "edit", [_edit_target(tmp_path, "a.py")])
    event[field] = None
    r = _no_decision(json.dumps(event))
    assert f"hook request carries unknown fields ['{field}']" in r.stderr, r.stderr


def test_broken_stdin_is_no_decision():
    r = _no_decision("this is not json {")
    assert "unreadable stdin" in r.stderr, r.stderr


# -- the guard


def test_target_outside_git_allows_silently(tmp_path):
    # tmp_path is not a git repo: the hook is a deliberate no-op everywhere it
    # is not wired in, and a no-op is still a decision.
    payload = _decide(_event("pre", "edit", [_edit_target(tmp_path, "a.py", ["x = 1"])]))
    assert payload == {"decision": "allow", "reason": ""}


def test_git_without_devpy_allows(tmp_path):
    init_repo(tmp_path)
    (tmp_path / ".tackbox").mkdir()
    payload = _decide(_manifest_write(tmp_path, MANIFEST_ENTRY + "\n"))
    assert payload["decision"] == "allow", payload


# -- Pre: the approval gates


def test_pre_write_manifest_entry_asks(tmp_path):
    # An exact full-content write keeps the Claude-host behavior: the added line
    # is the disk-vs-content difference, quoted verbatim.
    _repo(tmp_path)
    (tmp_path / ".tackbox").mkdir()
    payload = _decide(_manifest_write(tmp_path, MANIFEST_ENTRY + "\n"))
    assert payload["decision"] == "ask", payload
    assert MANIFEST_ENTRY in payload["reason"]


def test_pre_write_manifest_removal_is_free(tmp_path):
    _repo(tmp_path)
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox" / "approvals").write_text(
        f"{MANIFEST_ENTRY}\nb.py: no-report: second approved marker\n"
    )
    payload = _decide(_manifest_write(tmp_path, MANIFEST_ENTRY + "\n"))
    assert payload["decision"] == "allow", payload


@pytest.mark.parametrize(("tool", "remedy"), [("edit", "replace it with `write`"), ("apply_patch", "by hand")])
def test_pre_gate_edit_is_refused_with_the_host_remedy(tmp_path, tool, remedy):
    _repo(tmp_path)
    payload = _decide(_event("pre", tool, [
        _edit_target(tmp_path, "sub/.gitattributes"),
        _edit_target(tmp_path, "plain.py"),
    ]))
    assert payload["decision"] == "block", payload
    assert "sub/.gitattributes takes only a complete new text" in payload["reason"]
    assert remedy in payload["reason"] and "tackbox_approve" not in payload["reason"]


@pytest.mark.parametrize(("tool", "offered"), [("edit", True), ("apply_patch", False)])
def test_pre_manifest_edit_names_the_marker_tool_only_to_its_host(tmp_path, tool, offered):
    _repo(tmp_path)
    payload = _decide(_event("pre", tool, [_edit_target(tmp_path, ".tackbox/approvals")]))
    assert payload["decision"] == "block", payload
    assert ("call `tackbox_approve`" in payload["reason"]) is offered


@pytest.mark.parametrize("operation", ["delete", "move"])
def test_pre_gate_deletion_or_move_away_is_refused(tmp_path, operation):
    _repo(tmp_path)
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox" / "approvals").write_text(MANIFEST_ENTRY + "\n")
    source = {"path": str(tmp_path / ".tackbox" / "approvals"), "op": operation, "expectedPresent": False}
    targets = [source]
    if operation == "move":
        source["moveId"] = "away"
        targets.append({"path": str(tmp_path / "kept"), "op": "move", "expectedPresent": True, "moveId": "away"})
    payload = _decide(_event("pre", "edit", targets))
    assert payload["decision"] == "block", payload
    assert "deletes or moves away .tackbox/approvals" in payload["reason"]


def test_pre_gate_write_the_host_would_rewrite_is_refused(tmp_path):
    _repo(tmp_path)
    target = _write_target(tmp_path, ".gitattributes", "1:*.go linguist-generated\n")
    target["hostRewrites"] = True
    payload = _decide(_event("pre", "write", [target]))
    assert payload["decision"] == "block", payload
    assert "Re-read .gitattributes raw" in payload["reason"]


def test_pre_gate_write_asks_with_the_raw_lines_beyond_existing_occurrences(tmp_path):
    _repo(tmp_path)
    (tmp_path / "gen").mkdir()
    (tmp_path / "gen" / ".gitattributes").write_text("*.go linguist-generated\n")
    content = "*.go linguist-generated\n  *.go linguist-generated\t\n*.pb linguist-generated\n"
    payload = _decide(_event("pre", "write", [_write_target(tmp_path, "gen/.gitattributes", content)]))
    assert payload == {
        "decision": "ask",
        "reason": "add 2 gen/.gitattributes exclusion lines (Allow = all, Deny = none;"
        " re-add one by one to decide individually):\n"
        "    *.go linguist-generated\t\n  *.pb linguist-generated",
    }


@pytest.mark.parametrize(("rel", "line", "ask"), [
    (".GITATTRIBUTES", "gen/** linguist-generated", ".GITATTRIBUTES exclusion line added"),
    (".Tackbox/Approvals", MANIFEST_ENTRY, "approve suppression marker in .Tackbox/Approvals"),
])
def test_pre_gate_names_match_in_any_letter_case(tmp_path, rel, line, ask):
    # The same file on a case-insensitive filesystem.
    _repo(tmp_path)
    payload = _decide(_event("pre", "write", [_write_target(tmp_path, rel, line + "\n")]))
    assert payload == {"decision": "ask", "reason": f"{ask}: {line}"}


def test_pre_empty_gate_write_removes_every_line_freely(tmp_path):
    _repo(tmp_path)
    (tmp_path / ".gitattributes").write_text("*.go linguist-generated\n")
    payload = _decide(_event("pre", "write", [_write_target(tmp_path, ".gitattributes", "")]))
    assert payload == {"decision": "allow", "reason": ""}


# -- Pre: bash, eval, and shell text

MANIFEST_APPEND = f"echo '{MANIFEST_ENTRY}' >> .tackbox/approvals"


def _text(tool: str, text: str, phase: str = "pre") -> dict:
    return {"phase": phase, "tool": tool, "text": text}


@pytest.mark.parametrize(("tool", "text", "remedy"), [
    ("bash", MANIFEST_APPEND, "replace it with `write`"),
    ("eval", f"open('.tackbox/approvals', 'a').write({MANIFEST_ENTRY!r})", "replace it with `write`"),
    ("shell", MANIFEST_APPEND, "the owner edits it by hand"),
])
def test_pre_text_that_may_write_the_manifest_is_refused_with_the_host_remedy(tool, text, remedy):
    payload = _decide(_text(tool, text))
    assert payload["decision"] == "block", payload
    assert ".tackbox/approvals" in payload["reason"] and remedy in payload["reason"]
    assert ("call `tackbox_approve`" in payload["reason"]) is (tool != "shell")


@pytest.mark.parametrize("text", ["cat .tackbox/approvals", "git diff", "tackbox approvals --draft"])
def test_pre_bash_plain_read_or_unrelated_text_is_allowed(text):
    assert _decide(_text("bash", text)) == {"decision": "allow", "reason": ""}


def test_pre_shell_text_the_parser_cannot_check_blocks_as_unverified():
    # No go on PATH: this checkout cannot build erclint, which parses the text.
    r = subprocess.run(
        [sys.executable, "-m", "tackbox.cli", "hook-protocol"],
        input=json.dumps(_text("bash", "cat .tackbox/approvals")),
        cwd=TACKBOX_ROOT,
        env=tackbox_env(PATH=""),
        capture_output=True,
        text=True,
    )
    payload = _decision(r)
    assert payload["decision"] == "block", payload
    assert "cannot check this call's shell text" in payload["unverified"]


@pytest.mark.parametrize(("event", "message"), [
    (_text("bash", "true", phase="post"), "bash requests are pre only"),
    (_text("eval", ""), "eval requests require a non-empty string text"),
    ({**_text("bash", "true"), "targets": []}, "unknown fields ['targets']"),
    ({"phase": "pre", "tool": "write", "targets": [], "text": "true"}, "unknown fields ['text']"),
])
def test_text_requests_carry_only_pre_text(event, message):
    r = _no_decision(json.dumps(event))
    assert message in r.stderr, r.stderr


def test_pre_excluded_target_asks(tmp_path):
    _repo(tmp_path)
    (tmp_path / ".gitattributes").write_text("gen/*.pb.go linguist-generated\n")
    (tmp_path / "gen").mkdir()
    (tmp_path / "gen" / "api.pb.go").write_text("package gen\n")
    payload = _decide(
        _event("pre", "edit",
               [_edit_target(tmp_path, "gen/api.pb.go", ["// touched"])])
    )
    assert payload["decision"] == "ask"
    assert "linguist-generated" in payload["reason"] and "gen/api.pb.go" in payload["reason"]


def test_pre_plain_edit_is_free(tmp_path):
    _repo(tmp_path)
    payload = _decide(
        _event("pre", "edit", [_edit_target(tmp_path, "svc.py", ["x = 2"])])
    )
    assert payload == {"decision": "allow", "reason": ""}


def test_pre_multi_file_call_asks_once_for_every_reason(tmp_path):
    # A multi-file edit is approved or rejected atomically, so one ask lists
    # every gated file it touches.
    _repo(tmp_path)
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".gitattributes").write_text("gen/** linguist-generated\n")
    (tmp_path / "gen").mkdir()
    (tmp_path / "gen" / "api.py").write_text("x = 1\n")
    payload = _decide(
        _event("pre", "edit", [
            _write_target(tmp_path, ".tackbox/approvals", MANIFEST_ENTRY + "\n"),
            _edit_target(tmp_path, "gen/api.py", ["x = 2"]),
            _edit_target(tmp_path, "plain.py", ["y = 2"]),
        ])
    )
    assert payload["decision"] == "ask", payload
    assert MANIFEST_ENTRY in payload["reason"]
    assert "linguist-generated" in payload["reason"] and "gen/api.py" in payload["reason"]


# -- Post: session debt and diff-scoped lint


def test_post_finding_on_touched_lines_blocks(tmp_path):
    target = tmp_path / "src" / "app.svelte"
    target.parent.mkdir()
    target.write_text(SVELTE_SWALLOW)
    _repo(tmp_path)
    payload = _decide(
        _event("post", "write",
               [_write_target(tmp_path, "src/app.svelte", SVELTE_SWALLOW)])
    )
    assert payload["decision"] == "block", payload
    assert "src/app.svelte:2" in payload["reason"], payload
    assert "tackbox/no-swallow-catch" in payload["reason"], payload


def test_post_finding_off_the_touched_lines_allows(tmp_path):
    # Diff-scope: the edit's own added text is clean, so a finding elsewhere in
    # the file is `dev.py check`'s business, not this event's.
    target = tmp_path / "src" / "app.svelte"
    target.parent.mkdir()
    target.write_text("<script>\ntry { f() } catch (e) {}\nconst kept = 1\n</script>\n<p>{kept}</p>\n")
    _repo(tmp_path)
    payload = _decide(
        _event("post", "edit",
               [_edit_target(tmp_path, "src/app.svelte", ["const kept = 1"])])
    )
    assert payload["decision"] == "allow", payload


def test_post_multi_file_edit_reports_every_file(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "one.svelte").write_text(SVELTE_SWALLOW)
    (tmp_path / "src" / "two.svelte").write_text(SVELTE_SWALLOW)
    _repo(tmp_path)
    payload = _decide(
        _event("post", "edit", [
            _edit_target(tmp_path, "src/one.svelte", ["try { f() } catch (e) {}"]),
            _edit_target(tmp_path, "src/two.svelte", ["try { f() } catch (e) {}"]),
        ])
    )
    assert payload["decision"] == "block", payload
    assert "src/one.svelte:2" in payload["reason"], payload
    assert "src/two.svelte:2" in payload["reason"], payload
    assert "pre-existing elsewhere" not in payload["reason"], payload


def test_post_declared_delete_is_not_an_error(tmp_path):
    _repo(tmp_path)
    target = {
        "path": str(tmp_path / "gone.py"),
        "op": "delete",
        "expectedPresent": False,
    }
    payload = _decide(_event("post", "edit", [target]))
    assert payload["decision"] == "allow", payload


def test_post_declared_move_skips_absent_source_and_lints_destination(tmp_path):
    target = tmp_path / "src" / "moved.svelte"
    target.parent.mkdir()
    target.write_text(SVELTE_SWALLOW)
    _repo(tmp_path)
    pair = "old-to-moved"
    payload = _decide(
        _event("post", "edit", [
            {
                "path": str(tmp_path / "src" / "old.svelte"),
                "op": "move",
                "expectedPresent": False,
                "moveId": pair,
            },
            {
                "path": str(target),
                "op": "move",
                "expectedPresent": True,
                "content": SVELTE_SWALLOW,
                "moveId": pair,
            },
        ])
    )
    assert payload["decision"] == "block", payload
    assert "src/moved.svelte:2" in payload["reason"], payload
# -- unit: the event model and path handling


@pytest.mark.parametrize(("phase", "target", "message"), [
    ("pre", {"op": "write"}, "a pre write target requires its content"),
    ("pre", {"op": "write", "content": None}, "content must be a string"),
    ("post", {"op": "write", "content": "x"}, "only a pre write target carries content"),
    ("pre", {"op": "edit", "added": ["x"]}, "carries added or addedLines"),
    ("post", {"op": "edit", "added": ["x"], "addedLines": [1]}, "mutually exclusive"),
    ("post", {"op": "edit", "addedLines": [0]}, "positive integers"),
    ("pre", {"op": "edit", "hostRewrites": True}, "hostRewrites requires content"),
])
def test_parse_request_rejects_contradictory_targets(phase, target, message):
    payload = {"phase": phase, "tool": "edit",
               "targets": [{"path": str(Path.cwd() / "a.py"), "expectedPresent": True, **target}]}
    with pytest.raises(hookproto.HookProtocolError, match=message):
        hookproto.parse_request(payload)


@pytest.mark.parametrize(("targets", "message"), [
    ([], "targets must be a non-empty list"),
    ([{"path": str(Path.cwd() / "a.py"), "op": "edit", "expectedPresent": True, "display": "x"}],
     r"targets\[0\] carries unknown fields \['display'\]"),
])
def test_parse_request_rejects_empty_or_unknown_target_shapes(targets, message):
    with pytest.raises(hookproto.HookProtocolError, match=message):
        hookproto.parse_request({"phase": "pre", "tool": "edit", "targets": targets})


def test_render_decision_is_one_json_line():
    line = hookproto.render_decision(
        hookproto.Outcome(hookproto.OutcomeKind.VIOLATION, "a\nb"),
        "post",
    )
    assert "\n" not in line
    assert json.loads(line) == {"decision": "block", "reason": "a\nb"}


def test_post_scope_maps_native_paths_to_posix_rels(tmp_path):
    # A host hands over its own absolute paths - backslashed on Windows - and the
    # source set is addressed the way git spells it, on every platform.
    (tmp_path / "src").mkdir()
    target = tmp_path / "src" / "app.js"
    target.write_text("const a = 1\nconst b = 2\n")
    event = hookproto.Event(
        phase="post",
        tool="edit",
        targets=(hookproto.Target(Path(str(target)), added=("const b = 2",)),),
    )
    scope = cli._post_scope(tmp_path, event, GitNames(tmp_path, ()))
    assert scope.files == {"src/app.js": {2}} and scope.failures == ()


def test_post_scope_refuses_targets_outside_its_repository(tmp_path):
    outside = tmp_path.parent / "not-in-repo.py"
    event = hookproto.Event(
        phase="post",
        tool="edit",
        targets=(hookproto.Target(outside, added=("x = 1",)),),
    )
    scope = cli._post_scope(tmp_path, event, GitNames(tmp_path, ()))
    assert scope.files == {}
    assert len(scope.failures) == 1
    assert "outside repository" in scope.failures[0]


def test_post_scope_widens_a_repeated_path_to_the_whole_file(tmp_path):
    target = tmp_path / "app.js"
    target.write_text("const a = 1\n")
    event = hookproto.Event(
        phase="post",
        tool="edit",
        targets=(
            hookproto.Target(target, added=("const a = 1",)),
            hookproto.Target(target),
        ),
    )
    scope = cli._post_scope(tmp_path, event, GitNames(tmp_path, ()))
    assert scope.files == {"app.js": None} and scope.failures == ()


def test_affected_lines_are_whole_file_for_a_full_write(tmp_path):
    target = tmp_path / "app.js"
    target.write_text("const a = 1\n")
    assert cli._affected_for(hookproto.Target(target, operation=hookproto.WRITE), "app.js") == (
        None,
        None,
    )


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda event: event.update(tool="Edit"), "tool must be"),
        (
            lambda event: event["targets"][0].update(expectedPresent=1),
            "expectedPresent",
        ),
        (
            lambda event: event["targets"][0].update(added=["x"]),
            "carries added",
        ),
    ],
)
def test_protocol_rejects_contradictory_host_fields(tmp_path, mutate, message):
    event = _event(
        "pre",
        "write",
        [_write_target(tmp_path, "a.py", "x = 1\n")],
    )
    mutate(event)
    result = _no_decision(json.dumps(event))
    assert message in result.stderr
def test_protocol_rejects_write_delete_target():
    root = Path.cwd()
    delete = {
        "path": str(root / "gone.py"),
        "op": "delete",
        "expectedPresent": False,
    }
    with pytest.raises(hookproto.HookProtocolError, match="write requests"):
        hookproto.parse_request(_event("pre", "write", [delete]))


def test_protocol_requires_a_paired_move_destination():
    root = Path.cwd()
    source = {
        "path": str(root / "from.py"),
        "op": "move",
        "expectedPresent": False,
        "moveId": "pair",
    }
    with pytest.raises(hookproto.HookProtocolError, match="move pair"):
        hookproto.parse_request(_event("pre", "edit", [source]))


def test_protocol_accepts_a_pruned_delete_wire_target():
    root = Path.cwd()
    delete = {
        "path": str(root / "gone.py"),
        "op": "delete",
        "expectedPresent": False,
    }
    event = hookproto.parse_request(_event("post", "edit", [delete]))
    assert event.targets[0].operation == hookproto.DELETE
    assert event.targets[0].expected_present is False


def test_repository_discovery_distinguishes_inactive_from_missing_git(tmp_path, monkeypatch):
    inactive = cli._hook_repository(str(tmp_path))
    assert inactive.state is cli.HookRepositoryState.INACTIVE

    def missing_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(cli.proc, "run", missing_git)
    broken = cli._hook_repository(str(tmp_path))
    assert broken.state is cli.HookRepositoryState.INFRASTRUCTURE_FAILURE
    assert "cannot discover hook repository" in broken.reason


def test_repository_discovery_uses_c_locale_non_repository_stderr(
    tmp_path, monkeypatch
):
    observed = {}

    def non_repository(argv, **kwargs):
        observed.update(kwargs)
        return subprocess.CompletedProcess(
            argv,
            128,
            stdout="",
            stderr="fatal: not a git repository (or any of the parent directories): .git\n",
        )

    monkeypatch.setattr(cli.proc, "run", non_repository)
    result = cli._hook_repository(str(tmp_path))
    assert result.state is cli.HookRepositoryState.INACTIVE
    assert observed["env"]["LC_ALL"] == "C"
    assert observed["env"]["LANG"] == "C"


def test_repository_discovery_corrupt_git_config_is_unverified(tmp_path, monkeypatch):
    stderr = "fatal: bad config line 1 in file .git/config\n"

    def broken_git(argv, **kwargs):
        assert kwargs["env"]["LC_ALL"] == kwargs["env"]["LANG"] == "C"
        return subprocess.CompletedProcess(argv, 128, stdout="", stderr=stderr)

    monkeypatch.setattr(cli.proc, "run", broken_git)
    result = cli._hook_repository(str(tmp_path))
    assert result.state is cli.HookRepositoryState.INFRASTRUCTURE_FAILURE
    assert "git rev-parse failed" in result.reason
    assert stderr.strip() in result.reason


@pytest.mark.parametrize(("phase", "decision"), [("pre", "block"), ("post", "warn")])
def test_a_worktree_with_a_broken_gitdir_is_unverified_not_inactive(tmp_path, phase, decision):
    reason = break_gitdir(tmp_path)
    (tmp_path / "a.py").write_text("x = 1\n")
    payload = _decide(_event(phase, "edit", [_edit_target(tmp_path, "a.py")]))
    assert payload["decision"] == decision, payload
    assert reason in payload["reason"]


def test_an_unreadable_index_is_named_by_git(tmp_path):
    _repo(tmp_path)
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / ".git/index").write_bytes(b"garbage" * 10)
    payload = _decide(_event("post", "edit", [_edit_target(tmp_path, "a.py")]))
    assert payload["decision"] == "warn", payload
    assert "cannot inspect the worktree: git diff failed (exit 128): " in payload["reason"]
    assert "index file corrupt" in payload["reason"]


def test_pre_keeps_every_established_reason_beside_a_check_that_failed(tmp_path, monkeypatch):
    _repo(tmp_path)
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox/approvals").write_text(MANIFEST_ENTRY + "\n", encoding="utf-16")

    def unavailable(*_args, **_kwargs):
        raise cli.GitError("git check-attr failed (exit 1): killed")

    monkeypatch.setattr(cli, "resolve_attributes", unavailable)
    decision = _decide_here(_event("pre", "edit", [
        _write_target(tmp_path, ".tackbox/approvals", MANIFEST_ENTRY + "\n"),
        _write_target(tmp_path, ".gitattributes", "*.py linguist-generated\n"),
        _edit_target(tmp_path, "other.py"),
    ]))
    assert decision.decision == "block", decision
    for reason in (".gitattributes exclusion line added: *.py linguist-generated", "cannot read ",
                   "cannot resolve target attributes: git check-attr failed (exit 1): killed"):
        assert reason in decision.reason


def test_a_letter_case_rename_on_disk_leaves_a_file_checked_and_fixable(tmp_path):
    def decide(phase, name):
        return _decide_here(_event(phase, "edit", [_edit_target(tmp_path, name)]))

    body = "".join(f"    add(first, second, {i})\n" for i in range(12))
    (tmp_path / "a.py").write_text("value = 1\n")
    _repo(tmp_path)
    (tmp_path / "a.py").rename(tmp_path / "A.py")
    (tmp_path / "A.py").write_text(
        f"# no-report: the caller retries\n{PY_SWALLOW}\n\ndef total():\n{body}\n\ndef count():\n{body}")
    # On case-insensitive filesystems Git keeps the indexed name.
    one_file = (tmp_path / "a.py").exists()
    name = "a.py" if one_file else "A.py"
    reason = decide("post", "A.py").reason
    for finding in ("1: unapproved no-report marker", "3: python-swallowed-exception", "9: DUP001"):
        assert f"{name}:{finding}" in reason, reason
    assert decide("pre", "A.py").decision == "allow"
    assert decide("pre", "a.py").decision == ("allow" if one_file else "block")
    unrelated = decide("pre", "other.py")
    assert unrelated.decision == "block" and f"{name}:1: " in unrelated.reason, unrelated
    (tmp_path / "A.py").write_text("value = 2\n")
    assert decide("post", "A.py").decision == decide("pre", "other.py").decision == "allow"


def test_post_target_that_cannot_be_resolved_keeps_the_others_checked(tmp_path, monkeypatch):
    _repo(tmp_path)
    (tmp_path / "a.py").write_text(PY_SWALLOW)
    resolve = cli._hook_rel_strict

    def looping(target, root):
        if target.name == "loop.py":
            raise cli.HookFileError(f"cannot resolve hook target {target}: symlink loop")
        return resolve(target, root)

    monkeypatch.setattr(cli, "_hook_rel_strict", looping)
    decision = _decide_here(_event("post", "edit", [
        _edit_target(tmp_path, "loop.py"), _edit_target(tmp_path, "a.py"),
    ]))
    assert decision.decision == "block", decision
    assert "a.py:2: python-swallowed-exception" in decision.reason
    assert "symlink loop" in decision.unverified


@pytest.mark.parametrize("operation", ["delete", "move"])
def test_pre_root_devpy_removal_and_move_ask(tmp_path, operation):
    _repo(tmp_path)
    source = {
        "path": str(tmp_path / "dev.py"),
        "op": operation,
        "expectedPresent": False,
    }
    targets = [source]
    if operation == "move":
        pair = "root-dev-py"
        source["moveId"] = pair
        targets.append({
            "path": str(tmp_path / "tools" / "dev.py"),
            "op": "move",
            "expectedPresent": True,
            "moveId": pair,
        })
    payload = _decide(_event("pre", "edit", targets))
    assert payload["decision"] == "ask"
    assert "root dev.py" in payload["reason"]


def test_post_root_devpy_removal_stays_unverified_after_guard_disables(tmp_path):
    _repo(tmp_path)
    (tmp_path / "dev.py").unlink()
    target = {
        "path": str(tmp_path / "dev.py"),
        "op": "delete",
        "expectedPresent": False,
    }
    payload = _decide(_event("post", "edit", [target]))
    assert payload["decision"] == "warn"
    assert "root dev.py was removed or moved" in payload["reason"]


def test_pre_utf16_gated_full_replacement_blocks_as_unverified(tmp_path):
    _repo(tmp_path)
    (tmp_path / ".tackbox").mkdir()
    approvals_path = tmp_path / ".tackbox" / "approvals"
    approvals_path.write_text(MANIFEST_ENTRY + "\n", encoding="utf-16")
    payload = _decide(_manifest_write(tmp_path, MANIFEST_ENTRY + "\n"))
    assert payload["decision"] == "block"
    assert "cannot read" in payload["reason"]


def test_pre_unreadable_gated_full_replacement_is_unverified(tmp_path, monkeypatch):
    _repo(tmp_path)
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox" / "approvals").write_text("", encoding="utf-8")
    target = hookproto.Target(
        tmp_path / ".tackbox" / "approvals",
        operation=hookproto.WRITE,
        content=MANIFEST_ENTRY + "\n",
    )
    event = hookproto.Event(
        phase=hookproto.PRE,
        tool="write",
        targets=(target,),
    )

    def unreadable(*args, **kwargs):
        raise OSError("access denied")

    monkeypatch.setattr(Path, "read_text", unreadable)
    outcome = cli._hook_outcome(event)
    assert outcome.kind is hookproto.OutcomeKind.UNVERIFIED
    assert "access denied" in outcome.reason


def test_missing_added_fragment_widens_to_whole_file_with_explicit_failure(tmp_path):
    target = tmp_path / "a.js"
    target.write_text("const actual = true\n")
    event = hookproto.Event(
        phase=hookproto.POST,
        tool="edit",
        targets=(hookproto.Target(target, added=("const missing = true",)),),
    )
    scope = cli._post_scope(tmp_path, event, GitNames(tmp_path, ()))
    assert scope.files == {"a.js": None}
    assert scope.failures == (
        "added fragment was not found in landed a.js; lint widened to the whole file",
    )


def test_post_finding_keeps_a_scope_gap_visible_to_the_host(tmp_path):
    _repo(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.svelte").write_text(SVELTE_SWALLOW)
    payload = _decide(_event("post", "edit", [
        _edit_target(tmp_path, "src/app.svelte", ["not in the landed file"]),
    ]))
    assert payload["decision"] == "block", payload
    assert "src/app.svelte:2" in payload["reason"], payload
    assert "added fragment was not found" in payload["unverified"], payload


def test_missing_expected_post_file_is_unverified(tmp_path):
    _repo(tmp_path)
    missing = _write_target(tmp_path, "missing.py", "x = 1\n")
    landed = _decide(_event("post", "write", [missing]))
    assert landed["decision"] == "warn"
    assert "expected post file is absent" in landed["reason"]
def test_path_only_known_target_allows(tmp_path):
    _repo(tmp_path)
    known = _decide(_event("pre", "edit", [_edit_target(tmp_path, "a.py")]))
    assert known == {"decision": "allow", "reason": ""}


def test_excluded_target_with_unavailable_attribute_child_is_unverified(tmp_path, monkeypatch):
    _repo(tmp_path)
    (tmp_path / ".gitattributes").write_text("gen/** linguist-generated\n")
    (tmp_path / "gen").mkdir()
    target = hookproto.Target(tmp_path / "gen" / "api.py", added=("x = 1",))
    event = hookproto.Event(
        phase=hookproto.PRE,
        tool="edit",
        targets=(target,),
    )
    def unavailable(*args, **kwargs):
        raise cli.GitError("git check-attr unavailable")

    monkeypatch.setattr(cli, "resolve_attributes", unavailable)
    outcome = cli._hook_outcome(event)
    assert outcome.kind is hookproto.OutcomeKind.UNVERIFIED
    assert "git check-attr unavailable" in outcome.reason


def test_session_debt_blocks_only_outside_the_fix_set(tmp_path):
    _repo(tmp_path)
    (tmp_path / "debt.js").write_text("// no-report: old debt belongs to CI\ntry { f() } catch (e) {}\n")
    (tmp_path / "other.js").write_text("export const value = 1\n")
    commit_all(tmp_path)
    other = _edit_target(tmp_path, "other.js", ["export const value = 2"])
    assert _decide(_event("pre", "edit", [other]))["decision"] == "allow"
    (tmp_path / "other.js").write_text("export const value = 2\n")
    assert _decide(_event("post", "edit", [other]))["decision"] == "allow"
    (tmp_path / "new.js").write_text("// no-report: caller tolerates this failure\ntry { f() } catch (e) {}\n")
    git(tmp_path, "add", "new.js")
    blocked = _decide(_event("pre", "edit", [other]))
    assert blocked["decision"] == "block"
    assert len(blocked["reason"].splitlines()) == 1
    assert "new.js:1:" in blocked["reason"] and "every catch path must throw" in blocked["reason"]
    assert "#<h" not in blocked["reason"] and "old debt" not in blocked["reason"]
    marker = _edit_target(tmp_path, "new.js", ["throw e"])
    assert _decide(_event("pre", "edit", [marker]))["decision"] == "allow"
    repair = _write_target(tmp_path, ".tackbox/approvals", "")
    assert _decide(_event("pre", "edit", [repair]))["decision"] == "allow"
    assert _decide(_event("pre", "edit", [marker, other]))["decision"] == "block"
    assert _decide(_event("post", "edit", [other]))["decision"] == "allow"
    posted = _decide(_event("post", "write", [
        _write_target(tmp_path, "new.js", (tmp_path / "new.js").read_text())
    ]))
    assert posted["decision"] == "block" and "every catch path must throw" in posted["reason"]
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox/approvals").write_text("new.js: no-report: caller tolerates this failure\n")
    assert _decide(_event("pre", "edit", [other]))["decision"] == "allow"


@pytest.mark.parametrize("delete_file", [False, True])
def test_deleted_marker_with_retained_approval_creates_session_debt(tmp_path, delete_file):
    _repo(tmp_path)
    marker = "# no-report: caller tolerates this failure\n"
    (tmp_path / "marker.py").write_text(marker + "x = 1\n")
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox/approvals").write_text("marker.py: no-report: caller tolerates this failure\n")
    commit_all(tmp_path)
    if delete_file:
        (tmp_path / "marker.py").unlink()
    else:
        (tmp_path / "marker.py").write_text("x = 1\n")
    target = _edit_target(tmp_path, "other.py", ["x = 1"])
    blocked = _decide(_event("pre", "edit", [target]))
    assert blocked["decision"] == "block"
    assert blocked["reason"] == ".tackbox/approvals:1: approval has no matching marker: remove the line"
    (tmp_path / ".tackbox/approvals").write_text("")
    assert _decide(_event("pre", "edit", [target]))["decision"] == "allow"


def test_added_orphan_and_unborn_tree_are_session_debt(tmp_path):
    (tmp_path / "dev.py").write_text("# hook entry\n")
    init_repo(tmp_path)
    (tmp_path / "new.py").write_text("try:\n    work()\nexcept ValueError:\n    # no-report: caller tolerates this failure\n    pass\n")
    other = _edit_target(tmp_path, "other.py", ["x = 1"])
    blocked = _decide(_event("pre", "edit", [other]))
    assert blocked["decision"] == "block" and "let the exception propagate" in blocked["reason"]
    (tmp_path / "new.py").write_text("x = 1\n")
    commit_all(tmp_path)
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox/approvals").write_text("missing.py: no-report: nonexistent occurrence\n")
    blocked = _decide(_event("pre", "edit", [other]))
    assert blocked["decision"] == "block" and ".tackbox/approvals:1:" in blocked["reason"]


@pytest.mark.parametrize("duplicate", ["marker", "approval"])
def test_session_debt_assigns_duplicate_capacity_to_unchanged_lines_first(tmp_path, duplicate):
    _repo(tmp_path)
    marker = "# no-report: caller tolerates this failure\n"
    entry = "marker.py: no-report: caller tolerates this failure\n"
    original = "x = 1\n" + marker + "y = 2\n"
    (tmp_path / "marker.py").write_text(original)
    (tmp_path / ".tackbox").mkdir()
    manifest = tmp_path / ".tackbox/approvals"
    manifest.write_text("\n" + entry)
    commit_all(tmp_path)
    if duplicate == "marker":
        (tmp_path / "marker.py").write_text(marker + original)
        expected = "marker.py:1: unapproved no-report marker"
    else:
        manifest.write_text(entry + "\n" + entry)
        expected = ".tackbox/approvals:1: approval has no matching marker"
    other = _edit_target(tmp_path, "other.py", ["x = 1"])
    blocked = _decide(_event("pre", "edit", [other]))
    assert blocked["decision"] == "block"
    assert blocked["reason"].startswith(expected)
    assert len(blocked["reason"].splitlines()) == 1


def _child_repo(parent: Path, name: str) -> Path:
    root = parent / name
    root.mkdir()
    _repo(root)
    return root


def test_multi_repository_asks_preserve_each_repository_and_entry(tmp_path):
    first = _child_repo(tmp_path, "first")
    second = _child_repo(tmp_path, "second")
    second_entry = "other.py: no-report: second repository exception"
    event = _event("pre", "edit", [
        _write_target(first, ".tackbox/approvals", MANIFEST_ENTRY + "\n"),
        _write_target(second, ".tackbox/approvals", second_entry + "\n"),
    ])
    decision = _decide(event)
    assert decision["decision"] == "ask"
    for value in (str(first), str(second), MANIFEST_ENTRY, second_entry):
        assert value in decision["reason"]


@pytest.mark.parametrize("phase", ["pre", "post"])
def test_broken_target_repository_cannot_hide_other_repository_approval(tmp_path, phase):
    gated = _child_repo(tmp_path, "gated")
    broken = _child_repo(tmp_path, "broken")
    (broken / ".git/config").write_text("[invalid\n")
    if phase == "post":
        (gated / "plain.py").write_text("x = 1\n")
    gated_target = _write_target(gated, ".tackbox/approvals", MANIFEST_ENTRY + "\n") if phase == "pre" else _edit_target(gated, "plain.py", ["x = 1"])
    decision = _decide(_event(phase, "edit", [
        gated_target, _edit_target(broken, "plain.py", ["x = 1"]),
    ]))
    assert decision["decision"] == ("block" if phase == "pre" else "warn")
    assert str(broken / "plain.py") in decision["reason"]
    assert "bad config" in decision["reason"]
    if phase == "pre":
        assert MANIFEST_ENTRY in decision["reason"]
    else:
        assert "Do not repeat the mutation" in decision["reason"]


def test_multi_repository_post_preserves_findings_and_discovery_failure(tmp_path):
    landed = _child_repo(tmp_path, "landed")
    broken = _child_repo(tmp_path, "broken")
    (landed / "bad.svelte").write_text(SVELTE_SWALLOW)
    (broken / ".git/config").write_text("[invalid\n")
    decision = _decide(_event("post", "edit", [
        _write_target(landed, "bad.svelte", SVELTE_SWALLOW),
        _edit_target(broken, "plain.py", ["x = 1"]),
    ]))
    assert decision["decision"] == "block"
    assert "bad.svelte:2" in decision["reason"]
    assert "tackbox/no-swallow-catch" in decision["reason"]
    assert "bad config" in decision["reason"]
    assert "Do not repeat the mutation" in decision["reason"]


def test_worktree_policy_uses_worktree_tree_not_main_checkout(tmp_path):
    main = _child_repo(tmp_path, "main")
    worktree = tmp_path / "worktree"
    git(main, "worktree", "add", "-q", "-b", "linked", str(worktree))
    (main / "dev.py").unlink()
    decision = _decide(_event("pre", "edit", [
        _write_target(worktree, ".tackbox/approvals", MANIFEST_ENTRY + "\n"),
    ]))
    assert decision["decision"] == "ask"
    (worktree / "dev.py").unlink()
    (main / "dev.py").write_text("# active main\n")
    assert _decide(_event("pre", "edit", [
        _write_target(worktree, ".tackbox/approvals", MANIFEST_ENTRY + "\n"),
    ]))["decision"] == "allow"


def test_nested_worktree_targets_do_not_inherit_parent_policy(tmp_path):
    main = _child_repo(tmp_path, "main")
    worktree = main / ".worktrees" / "linked"
    git(main, "worktree", "add", "-q", "-b", "linked", str(worktree))
    (main / ".gitattributes").write_text(".worktrees/** linguist-generated\n")
    decision = _decide(_event("pre", "edit", [
        _edit_target(worktree, "plain.py", ["x = 1"]),
    ]))
    assert decision["decision"] == "allow"


def test_symlinked_repository_path_enforces_resolved_target_policy(tmp_path):
    target_root = _child_repo(tmp_path, "target")
    alias = tmp_path / "alias"
    alias.symlink_to(target_root, target_is_directory=True)
    decision = _decide(_event("pre", "edit", [
        _write_target(alias, ".tackbox/approvals", MANIFEST_ENTRY + "\n"),
    ]))
    assert decision["decision"] == "ask"
    assert MANIFEST_ENTRY in decision["reason"]


def test_new_nested_attribute_carrier_is_gated_without_existing_parents(tmp_path):
    root = _child_repo(tmp_path, "target")
    line = "*.py linguist-generated"
    decision = _decide(_event("pre", "write", [
        _write_target(root, "new/deep/.gitattributes", line + "\n"),
    ]))
    assert decision["decision"] == "ask"
    assert line in decision["reason"]


def test_non_directory_target_parent_blocks_instead_of_becoming_inactive(tmp_path):
    root = _child_repo(tmp_path, "target")
    (root / "file").write_text("not a directory\n")
    decision = _decide(_event("pre", "write", [
        _write_target(root, "file/.tackbox/approvals", MANIFEST_ENTRY + "\n"),
    ]))
    assert decision["decision"] == "block"
    assert str(root / "file") in decision["reason"]


def test_cross_repository_move_gates_source_and_destination_and_reports_landed_debt(tmp_path):
    source = _child_repo(tmp_path, "source")
    destination = _child_repo(tmp_path, "destination")
    targets = [
        {"path": str(source / "dev.py"), "op": "move", "expectedPresent": False, "moveId": "cross"},
        {"path": str(destination / ".tackbox/approvals"), "op": "move", "expectedPresent": True,
         "moveId": "cross"},
    ]
    pre = _decide(_event("pre", "edit", targets))
    assert pre["decision"] == "block"
    for value in (str(source), "root dev.py", ".tackbox/approvals takes only a complete new text"):
        assert value in pre["reason"]
    (source / "dev.py").unlink()
    (destination / ".tackbox").mkdir()
    (destination / ".tackbox/approvals").write_text(MANIFEST_ENTRY + "\n")
    post = _decide(_event("post", "edit", targets))
    assert post["decision"] == "block"
    assert "root dev.py was removed or moved" in post["reason"]
    assert "approval has no matching marker" in post["reason"]


def test_cross_repository_post_checks_both_sides_of_marker_move(tmp_path):
    source = _child_repo(tmp_path, "source")
    destination = _child_repo(tmp_path, "destination")
    marker = "# no-report: caller tolerates this failure\nx = 1\n"
    (source / "marker.py").write_text(marker)
    (source / ".tackbox").mkdir()
    (source / ".tackbox/approvals").write_text("marker.py: no-report: caller tolerates this failure\n")
    commit_all(source)
    (source / "marker.py").unlink()
    (destination / "marker.py").write_text(marker)
    decision = _decide(_event("post", "edit", [
        {"path": str(source / "marker.py"), "op": "move", "expectedPresent": False, "moveId": "marker"},
        {"path": str(destination / "marker.py"), "op": "move", "expectedPresent": True,
         "moveId": "marker", "content": marker},
    ]))
    assert decision["decision"] == "block"
    assert str(source) in decision["reason"] and str(destination) in decision["reason"]
    assert "approval has no matching marker" in decision["reason"]
    assert "unapproved no-report marker" in decision["reason"]


def test_post_uses_only_actual_target_repository_despite_other_repository_debt(tmp_path):
    other = _child_repo(tmp_path, "other")
    target_root = _child_repo(tmp_path, "target")
    (other / "debt.py").write_text("# no-report: unrelated launch debt\nx = 1\n")
    (target_root / "clean.py").write_text("x = 1\n")
    decision = _decide(_event("post", "edit", [
        _edit_target(target_root, "clean.py", ["x = 1"]),
    ]))
    assert decision == {"decision": "allow", "reason": ""}


def test_claude_relative_path_is_resolved_from_launch_cwd_to_target_repository(tmp_path):
    _child_repo(tmp_path, "target")
    event = {
        "hook_event_name": "PreToolUse", "tool_name": "Write", "cwd": str(tmp_path),
        "tool_input": {"file_path": "target/.tackbox/approvals", "content": MANIFEST_ENTRY + "\n"},
    }
    result = subprocess.run(
        [sys.executable, "-m", "tackbox.cli", "hook"], input=json.dumps(event),
        cwd=TACKBOX_ROOT, env=tackbox_env(), capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    decision = json.loads(result.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "ask"
    assert MANIFEST_ENTRY in decision["permissionDecisionReason"]



@pytest.mark.parametrize("phase", ["pre", "post"])
def test_target_parent_permission_failure_is_unverified(tmp_path, monkeypatch, phase):
    root = _child_repo(tmp_path, "target")
    parent = root / "private"
    parent.mkdir()
    real_stat = Path.stat

    def inaccessible(path, *args, **kwargs):
        if path == parent:
            raise PermissionError(13, "permission denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", inaccessible)
    event = hookproto.parse_request(_event(phase, "write", [
        _write_target(root, "private/.gitattributes", "*.py linguist-generated\n"),
    ]))
    outcome = cli._hook_outcome(event)
    decision = hookproto.wire_decision(outcome, phase)
    assert decision.decision == ("block" if phase == "pre" else "warn")
    assert "permission denied" in decision.reason


@pytest.mark.parametrize("phase", ["pre", "post"])
def test_explicit_target_with_missing_git_is_unverified_outside_repository(tmp_path, monkeypatch, phase):
    root = _child_repo(tmp_path, "target")

    def unavailable(*args, **kwargs):
        raise FileNotFoundError(2, "executable unavailable", "git")

    monkeypatch.setattr(cli.proc, "run", unavailable)
    event = hookproto.parse_request(_event(phase, "edit", [
        _write_target(root, ".tackbox/approvals", MANIFEST_ENTRY + "\n"),
    ]))
    decision = hookproto.wire_decision(cli._hook_outcome(event), phase)
    assert decision.decision == ("block" if phase == "pre" else "warn")
    assert "executable unavailable" in decision.reason


def test_pre_plain_delete_in_a_nested_missing_directory_preserves_free_removal(tmp_path):
    root = _child_repo(tmp_path, "target")
    decision = _decide(_event("pre", "edit", [{
        "path": str(root / "nested/gone.py"), "op": "delete", "expectedPresent": False,
    }]))
    assert decision == {"decision": "allow", "reason": ""}


def test_target_in_inactive_repository_does_not_inherit_another_repository_gate(tmp_path):
    _child_repo(tmp_path, "active")
    inactive = tmp_path / "inactive"
    inactive.mkdir()
    init_repo(inactive)
    decision = _decide(_event("pre", "write", [
        _write_target(inactive, ".tackbox/approvals", MANIFEST_ENTRY + "\n"),
    ]))
    assert decision == {"decision": "allow", "reason": ""}



def test_cross_repository_attribute_policies_are_not_shared(tmp_path):
    other = _child_repo(tmp_path, "other")
    target_root = _child_repo(tmp_path, "target")
    (other / ".gitattributes").write_text("plain.py linguist-generated\n")
    plain = _edit_target(target_root, "plain.py", ["x = 1"])
    assert _decide(_event("pre", "edit", [plain]))["decision"] == "allow"
    (target_root / ".gitattributes").write_text("plain.py linguist-vendored\n")
    decision = _decide(_event("pre", "edit", [plain]))
    assert decision["decision"] == "ask"
    assert "linguist-vendored" in decision["reason"]
    assert "linguist-generated" not in decision["reason"]


def test_deleted_target_with_absent_parent_directory_still_reports_approval_debt(tmp_path):
    root = _child_repo(tmp_path, "target")
    nested = root / "nested"
    nested.mkdir()
    (nested / "marker.py").write_text("# no-report: caller tolerates this failure\nx = 1\n")
    (root / ".tackbox").mkdir()
    (root / ".tackbox/approvals").write_text("nested/marker.py: no-report: caller tolerates this failure\n")
    commit_all(root)
    (nested / "marker.py").unlink()
    nested.rmdir()
    decision = _decide(_event("post", "edit", [{
        "path": str(nested / "marker.py"), "op": "delete", "expectedPresent": False,
    }]))
    assert decision["decision"] == "block"
    assert "approval has no matching marker" in decision["reason"]



def test_multi_repository_debt_refusal_preserves_other_repository_approval_reason(tmp_path):
    indebted = _child_repo(tmp_path, "indebted")
    gated = _child_repo(tmp_path, "gated")
    (indebted / "debt.py").write_text("# no-report: caller tolerates this failure\nx = 1\n")
    decision = _decide(_event("pre", "edit", [
        _edit_target(indebted, "unrelated.py", ["x = 1"]),
        _write_target(gated, ".tackbox/approvals", MANIFEST_ENTRY + "\n"),
    ]))
    assert decision["decision"] == "block"
    for value in (str(indebted), str(gated), "debt.py:1:", MANIFEST_ENTRY):
        assert value in decision["reason"]


def test_multi_repository_debt_refusal_reports_every_blocked_worktree(tmp_path):
    first = _child_repo(tmp_path, "first")
    second = _child_repo(tmp_path, "second")
    for root in (first, second):
        (root / "debt.py").write_text("# no-report: caller tolerates this failure\nx = 1\n")
    decision = _decide(_event("pre", "edit", [
        _edit_target(first, "unrelated.py", ["x = 1"]),
        _edit_target(second, "unrelated.py", ["x = 1"]),
    ]))
    assert decision["decision"] == "block"
    assert str(first) in decision["reason"] and str(second) in decision["reason"]
    assert decision["reason"].count("debt.py:1:") == 2



@pytest.mark.parametrize("gate", [".tackbox/approvals", ".gitattributes"])
def test_file_symlink_alias_uses_target_gate_name(tmp_path, gate):
    root = _child_repo(tmp_path, "target")
    path = root / gate
    path.parent.mkdir(exist_ok=True)
    path.write_text("")
    alias = tmp_path / "alias.txt"
    alias.symlink_to(path)
    text = MANIFEST_ENTRY if gate == ".tackbox/approvals" else "*.py linguist-generated"
    decision = _decide(_event("pre", "edit", [
        _write_target(tmp_path, "alias.txt", text + "\n"),
    ]))
    assert decision["decision"] == "ask"
    assert text in decision["reason"]



@pytest.mark.parametrize("repair", ["marker-file", "manifest"])
def test_indebted_repository_repair_and_clean_repository_edit_remain_independent(tmp_path, repair):
    indebted = _child_repo(tmp_path, "indebted")
    clean = _child_repo(tmp_path, "clean")
    marker = "# no-report: caller tolerates this failure\nx = 1\n"
    (indebted / "marker.py").write_text(marker)
    clean_target = _edit_target(clean, "plain.py", ["x = 2"])
    repair_target = (
        _edit_target(indebted, "marker.py", ["x = 2"])
        if repair == "marker-file" else
        _write_target(indebted, ".tackbox/approvals", "marker.py: no-report: caller tolerates this failure" + "\n")
    )
    mixed = _decide(_event("pre", "edit", [repair_target, clean_target]))
    assert mixed["decision"] == ("allow" if repair == "marker-file" else "ask")
    if repair == "manifest":
        assert "marker.py: no-report: caller tolerates this failure" in mixed["reason"]
    independent = _decide(_event("pre", "edit", [clean_target]))
    assert independent["decision"] == "allow"
    unrelated = _edit_target(indebted, "unrelated.py", ["x = 1"])
    blocked = _decide(_event("pre", "edit", [repair_target, clean_target, unrelated]))
    assert blocked["decision"] == "block"
    assert "marker.py:1:" in blocked["reason"]


def test_committed_marker_and_orphan_debt_does_not_block_general_hook_work(tmp_path):
    root = _child_repo(tmp_path, "target")
    (root / "unapproved.py").write_text("# no-report: caller tolerates this failure\nx = 1\n")
    (root / "approved.py").write_text("# no-report: caller tolerates this failure\nx = 1\n")
    (root / ".tackbox").mkdir()
    manifest = root / ".tackbox/approvals"
    manifest.write_text("approved.py: no-report: caller tolerates this failure\nmissing.py: no-report: committed orphan belongs to CI\n")
    commit_all(root)
    general = _edit_target(root, "plain.py", ["x = 1"])
    assert _decide(_event("pre", "edit", [general]))["decision"] == "allow"
    (root / "unapproved.py").write_text("# no-report: caller tolerates this failure\nx = 2\n")
    assert _decide(_event("pre", "edit", [general]))["decision"] == "allow"
    manifest.write_text(manifest.read_text() + "new-missing.py: no-report: added orphan blocks general work\n")
    assert _decide(_event("pre", "edit", [general]))["decision"] == "block"


def test_dirty_debt_before_first_event_blocks_until_marker_and_entry_are_consistent(tmp_path):
    root = _child_repo(tmp_path, "target")
    (root / "marker.py").write_text("# no-report: caller tolerates this failure\nx = 1\n")
    general = _edit_target(root, "plain.py", ["x = 1"])
    assert _decide(_event("pre", "edit", [general]))["decision"] == "block"
    (root / ".tackbox").mkdir()
    (root / ".tackbox/approvals").write_text("marker.py: no-report: caller tolerates this failure\n")
    assert _decide(_event("pre", "edit", [general]))["decision"] == "allow"



def test_post_added_lines_scope_lint_to_the_landed_lines(tmp_path):
    target = tmp_path / "src" / "app.svelte"
    target.parent.mkdir()
    target.write_text("<script>\ntry { f() } catch (e) {}\nconst kept = 1\n</script>\n<p>{kept}</p>\n")
    _repo(tmp_path)
    scoped = _decide(_event("post", "edit", [_edit_target(tmp_path, "src/app.svelte", addedLines=[3])]))
    assert scoped == {"decision": "allow", "reason": ""}
    whole = _decide(_event("post", "edit", [_edit_target(tmp_path, "src/app.svelte")]))
    assert whole["decision"] == "block" and "src/app.svelte:2" in whole["reason"], whole


@pytest.mark.parametrize("phase", ["pre", "post"])
def test_linter_failure_stays_visible_next_to_session_debt(tmp_path, phase):
    _repo(tmp_path)
    (tmp_path / "app.js").write_text("// no-report: ignored error\nexport const value = 1\n")
    target = _edit_target(tmp_path, "app.js" if phase == "post" else "other.md")
    r = subprocess.run(
        [sys.executable, "-m", "tackbox.cli", "hook-protocol"],
        input=json.dumps(_event(phase, "edit", [target])),
        cwd=TACKBOX_ROOT,
        env={**tackbox_env(), "NODE_OPTIONS": "--not-a-real-node-option"},
        capture_output=True,
        text=True,
    )
    payload = _decision(r)
    assert payload["decision"] == "block", payload
    assert "app.js:1: unapproved no-report marker" in payload["reason"]
    assert "tackbox-eslint did not finish" in payload["unverified"], payload
    assert "not-a-real-node-option" in payload["unverified"], payload


@pytest.mark.parametrize(("phase", "edited"), [("pre", "other.py"), ("post", "marked.py")])
def test_unavailable_engine_stays_visible_next_to_session_debt(tmp_path, unavailable_jscpd, phase, edited):
    _repo(tmp_path)
    (tmp_path / "marked.py").write_text(PY_MARKED)
    payload = _decide(_event(phase, "edit", [_edit_target(tmp_path, edited)]))
    assert payload["decision"] == "block", payload
    assert "marked.py:5: python-swallowed-exception" in payload["reason"]
    assert "suppressed by an unapproved no-report marker" in payload["reason"]
    assert "tackbox-jscpd" in payload["unverified"] and unavailable_jscpd in payload["unverified"], payload
    assert unavailable_jscpd in payload["reason"]


@pytest.mark.parametrize(("phase", "edited"), [("pre", "other.py"), ("post", "marked.py")])
def test_lint_that_cannot_run_keeps_session_debt(tmp_path, phase, edited):
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox/reporters").write_text("gone.py#report: its file was deleted\n")
    _repo(tmp_path)
    (tmp_path / "marked.py").write_text(PY_MARKED)
    payload = _decide(_event(phase, "edit", [_edit_target(tmp_path, edited)]))
    assert payload["decision"] == "block", payload
    assert "marked.py:5: unapproved no-report marker: check whether it is needed" in payload["reason"]
    assert "no such file: gone.py" in payload["unverified"], payload


@pytest.mark.parametrize(("source", "decision"), [(PY_SWALLOW, "block"), ("x = 1\n", "warn")])
def test_post_unavailable_engine_keeps_findings_and_is_never_green(
    tmp_path, unavailable_jscpd, source, decision
):
    _repo(tmp_path)
    (tmp_path / "a.py").write_text(source)
    payload = _decide(_event("post", "edit", [_edit_target(tmp_path, "a.py")]))
    assert payload["decision"] == decision, payload
    assert unavailable_jscpd in payload["unverified"], payload
    if decision == "block":
        assert "a.py:2: python-swallowed-exception" in payload["reason"]
    else:
        assert "Do not repeat the mutation" in payload["reason"]


def _decide_here(event: dict) -> hookproto.WireDecision:
    return hookproto.wire_decision(cli._hook_outcome(hookproto.parse_request(event)), event["phase"])


def test_post_reports_each_modules_compile_error_alongside_other_findings(tmp_path):
    _repo(tmp_path)
    targets = [_edit_target(tmp_path, "other.py")]
    (tmp_path / "other.py").write_text(PY_SWALLOW)
    for name in ("first", "second"):
        module = tmp_path / name
        module.mkdir()
        (module / "go.mod").write_text(f"module {name}\n\ngo 1.24\n")
        (module / "p.go").write_text(f"package {name}\nfunc Run() {{ missing_{name}() }}\n")
        targets.append(_edit_target(tmp_path, f"{name}/p.go"))
    payload = _decide(_event("post", "edit", targets))
    assert payload["decision"] == "block", payload
    lines = payload["reason"].splitlines()
    for name in ("first", "second"):
        assert any(f"package {name} does not compile" in line and f"missing_{name}" in line
                   for line in lines), payload
    assert "other.py:2: python-swallowed-exception" in payload["reason"]


def test_post_gives_each_package_of_a_module_its_own_compile_error(tmp_path):
    _repo(tmp_path)
    (tmp_path / "go.mod").write_text("module example.com/m\n\ngo 1.24\n")
    sources = {"a": "func Run() { missingA() }", "b": "func Run() { missingB() }",
               "c": 'import "example.com/m/b"\n\nfunc Run() { b.Run() }'}
    for name, body in sources.items():
        (tmp_path / name).mkdir()
        (tmp_path / name / "p.go").write_text(f"package {name}\n\n{body}\n")
    payload = _decide(_event("post", "edit", [_edit_target(tmp_path, f"{name}/p.go") for name in sources]))
    assert payload["decision"] == "block", payload
    errors = {line.split()[1]: line for line in payload["reason"].splitlines() if "does not compile" in line}
    assert "undefined: missingA" in errors["example.com/m/a"]
    assert "undefined: missingB" in errors["example.com/m/b"]
    assert "none in its own files" in errors["example.com/m/c"]


@pytest.mark.parametrize(("added_line", "expected"), [(3, "block"), (1, "warn")])
@pytest.mark.parametrize("failure", GO_MODULE_FAILURES)
def test_post_names_a_failed_go_module_next_to_another_modules_finding(
    go_modules, failure, added_line, expected
):
    go_modules.fail(failure)
    decision = _decide_here(_event("post", "edit", [
        _edit_target(go_modules.root, "broken/p.go", addedLines=[1]),
        _edit_target(go_modules.root, "healthy/p.go", addedLines=[added_line]),
    ]))
    assert decision.decision == expected, decision
    assert "erclint failed in module broken" in decision.unverified
    assert GO_MODULE_FAILURES[failure] in decision.unverified
    assert ("healthy/p.go:3: errcheck: unchecked error" in decision.reason) is (expected == "block")


@pytest.mark.parametrize(("code", "suppressed", "expected"), [
    (1, False, "allow"), (2, False, "warn"), (1, True, "warn"),
])
def test_post_finding_outside_the_edit_excuses_only_the_findings_exit(
    tmp_path, monkeypatch, code, suppressed, expected
):
    _repo(tmp_path)
    (tmp_path / "a.go").write_text("package a\n\nfunc Run() {}\n")
    record = json.dumps({"file": "a.go", "line": 3, "rule": "go-exit-in-recover", "suppressed": suppressed})
    script = f"import sys; print({record!r}); sys.stderr.write('scanner died'); sys.exit({code})"
    spec = engines.EngineSpec("erclint-opengrep", frozenset({".go"}), lambda *_: [sys.executable, "-c", script])
    monkeypatch.setattr(cli, "active_engines", lambda: [spec])
    decision = _decide_here(_event("post", "edit", [_edit_target(tmp_path, "a.go", addedLines=[1])]))
    assert decision.decision == expected, decision
    assert ("scanner died" in decision.reason) is (expected == "warn")


def test_post_js_syntax_error_is_a_violation_wherever_the_parser_stops(tmp_path):
    _repo(tmp_path)
    (tmp_path / "broken.js").write_text("function run() {\n  work()\n\nrun()\n")
    (tmp_path / "swallow.js").write_text("try { work() } catch {}\n")
    payload = _decide(_event("post", "edit", [
        _edit_target(tmp_path, "broken.js", addedLines=[1]), _edit_target(tmp_path, "swallow.js"),
    ]))
    assert payload["decision"] == "block", payload
    assert "broken.js:5: tackbox/syntax-error: Parsing error: " in payload["reason"]
    assert "swallow.js:1: tackbox/no-swallow-catch" in payload["reason"]
    assert "unverified" not in payload, payload


def test_post_python_syntax_error_is_not_excused_by_a_finding_elsewhere(tmp_path):
    _repo(tmp_path)
    (tmp_path / "a.py").write_text(PY_SWALLOW + "\n\nx = 1\n")
    (tmp_path / "broken.py").write_text("x = 1\n\n\ndef broken(:\n    pass\n")
    payload = _decide(_event("post", "edit", [
        _edit_target(tmp_path, "a.py", addedLines=[8]), _edit_target(tmp_path, "broken.py", addedLines=[1]),
    ]))
    assert payload["decision"] == "block", payload
    assert "broken.py:4: python-syntax-error: SyntaxError: " in payload["reason"]
    assert "1 pre-existing elsewhere" in payload["reason"]
    assert "unverified" not in payload, payload


@pytest.mark.parametrize("expected", ["block", "warn"])
@pytest.mark.parametrize(("ext", "source", "line", "unchecked", "reason"), [
    (".py", PY_SWALLOW, 2, b"x = " + b" + ".join([b"1"] * 3000), "RecursionError"),
    (".rs", "fn f() { g().ok(); }\n", 1, b"// caf\xe9\n", "can't decode byte 0xe9"),
], ids=["python", "rust"])
def test_post_unchecked_file_hides_no_finding_and_is_never_green(
    tmp_path, ext, source, line, unchecked, reason, expected
):
    _repo(tmp_path)
    (tmp_path / f"a{ext}").write_bytes(unchecked)
    (tmp_path / f"z{ext}").write_text(source)
    decision = _decide_here(_event("post", "edit", [
        _edit_target(tmp_path, f"a{ext}"),
        _edit_target(tmp_path, f"z{ext}", addedLines=[line if expected == "block" else line + 1]),
    ]))
    assert decision.decision == expected, decision
    assert (f"z{ext}:{line}: " in decision.reason) is (expected == "block")
    assert f"a{ext}" in decision.unverified and reason in decision.unverified


def test_post_reports_findings_when_the_session_debt_cannot_be_read(tmp_path, unavailable_ast_grep):
    _repo(tmp_path)
    (tmp_path / "marked.py").write_text(PY_MARKED + PY_SWALLOW.replace("run", "again"))
    decision = _decide_here(_event("post", "edit", [_edit_target(tmp_path, "marked.py")]))
    assert decision.decision == "block", decision
    assert "marked.py:8: python-swallowed-exception" in decision.reason
    assert "cannot inspect the worktree" in decision.unverified
    assert unavailable_ast_grep in decision.unverified


@pytest.mark.parametrize("gate_edit", [False, True])
def test_pre_blocks_when_the_session_debt_cannot_be_read(tmp_path, unavailable_ast_grep, gate_edit):
    _repo(tmp_path)
    (tmp_path / "marked.py").write_text(PY_MARKED)
    targets = [_edit_target(tmp_path, "other.py")]
    if gate_edit:
        targets.append(_edit_target(tmp_path, ".tackbox/approvals"))
    decision = _decide_here(_event("pre", "edit", targets))
    assert decision.decision == "block", decision
    assert unavailable_ast_grep in decision.reason and unavailable_ast_grep in decision.unverified
    assert ("replace it with `write`" in decision.reason) is gate_edit


def test_pre_unread_session_debt_is_not_weakened_into_an_ask(tmp_path, unavailable_ast_grep):
    _repo(tmp_path)
    (tmp_path / "marked.py").write_text(PY_MARKED)
    delete = {"path": str(tmp_path / "dev.py"), "op": "delete", "expectedPresent": False}
    decision = _decide_here(_event("pre", "edit", [delete]))
    assert decision.decision == "block", decision
    assert unavailable_ast_grep in decision.unverified
