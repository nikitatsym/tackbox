from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import break_gitdir, commit_all, git, init_repo, tackbox_env

from tackbox import approvals, cli
from tackbox.engines import EngineResult

SWALLOW = "def run():\n    try:\n        work()\n    except ValueError:\n        pass\n"
MARKED = SWALLOW.replace("        pass\n", "        # no-report: the caller retries\n        pass\n")
ENTRY = "a.py#run: no-report: the caller retries"
TWICE = "def run():\n    a()  # no-report: same reason\n    b()  # no-report: same reason\n"
TWICE_ENTRY = "a.py#run: no-report: same reason"


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "dev.py").write_text("")
    init_repo(root)
    return root


@pytest.fixture
def send(monkeypatch, capsys):
    def run(raw: bytes) -> tuple[int, str, str]:
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
        code = cli._dispatch(["approval-request"])
        console = capsys.readouterr()
        return code, console.out, console.err
    return run


@pytest.fixture
def ask(send):
    def run(path: Path, line: int, finding: bool = False) -> dict:
        code, out, err = send(request(path=str(path), line=line, finding=finding))
        assert code == 0, err
        return json.loads(out)
    return run


@pytest.fixture
def fail(send):
    def run(raw: bytes) -> str:
        code, out, err = send(raw)
        assert (code, out) == (1, "") and err.startswith("tackbox: ")
        return err
    return run


def request(**fields) -> bytes:
    return json.dumps({"line": 5, "finding": False, **fields}).encode()


def approve(root: Path, *lines: str) -> None:
    manifest = root / approvals.FILENAME
    manifest.parent.mkdir(exist_ok=True)
    with manifest.open("a", encoding="utf-8") as file:
        file.writelines(f"{line}\n" for line in lines)


def code_of(answer: dict) -> str:
    assert answer.keys() == {"refusal"}, answer
    return answer["refusal"]["code"]


def files_in(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*") if path.is_file() and ".git" not in path.parts}


def test_new_marker_is_a_candidate_until_its_entry_is_written(repo, ask):
    (repo / "a.py").write_text(MARKED, newline="\n")
    before = files_in(repo)
    candidate = ask(repo / "a.py", 5)["candidate"]
    assert files_in(repo) == before
    [place] = candidate.pop("places")
    assert candidate == {
        "root": str(repo.resolve()), "file": "a.py", "line": 5, "entry": ENTRY, "approved": 0,
        "finding": None, "source": hashlib.sha256(MARKED.encode()).hexdigest(), "manifest": None,
    }
    assert place["line"] == 5
    assert {row["line"]: row["text"] for row in place["context"]} == dict(enumerate(MARKED.splitlines()[1:], start=2))

    approve(repo, candidate["entry"])
    assert code_of(ask(repo / "a.py", 5)) == "already-approved"
    assert cli._approvals_report(repo).ok()


def test_moved_marker_is_not_guessed_but_its_line_is_named(repo, ask):
    (repo / "a.py").write_text("import os\n\n" + MARKED)
    answer = ask(repo / "a.py", 5)
    assert code_of(answer) == "no-marker"
    assert "unapproved markers are on lines 7" in answer["refusal"]["reason"]


def test_identical_markers_need_one_entry_each_and_show_every_place(repo, ask):
    (repo / "a.py").write_text(TWICE)
    for approved in (0, 1):
        for line, other in ((2, 3), (3, 2)):
            candidate = ask(repo / "a.py", line)["candidate"]
            assert (candidate["entry"], candidate["approved"]) == (TWICE_ENTRY, approved)
            assert [place["line"] for place in candidate["places"]] == [line, other]
        approve(repo, TWICE_ENTRY)
    assert [code_of(ask(repo / "a.py", line)) for line in (2, 3)] == ["already-approved"] * 2


def test_same_marker_in_another_scope_is_separate(repo, ask):
    (repo / "a.py").write_text(MARKED + "\n\n" + MARKED.replace("run", "stop"))
    approve(repo, ENTRY)
    assert code_of(ask(repo / "a.py", 5)) == "already-approved"
    candidate = ask(repo / "a.py", 13)["candidate"]
    assert (candidate["entry"], candidate["approved"]) == ("a.py#stop: no-report: the caller retries", 0)
    assert [place["line"] for place in candidate["places"]] == [13]


def test_recheck_tells_a_changed_source_from_a_foreign_manifest_line(repo, ask):
    (repo / "a.py").write_text(MARKED)
    shown = ask(repo / "a.py", 5)["candidate"]
    approve(repo, "b.py: no-report: approved by a parallel request")
    foreign = ask(repo / "a.py", 5)["candidate"]
    assert foreign.pop("manifest") != shown.pop("manifest")
    assert foreign == shown

    (repo / "a.py").write_text(MARKED.replace("work()", "erase()"))
    changed = ask(repo / "a.py", 5)["candidate"]
    assert changed["entry"] == shown["entry"]
    assert changed["source"] != shown["source"] and changed["places"] != shown["places"]


@pytest.mark.parametrize("name, content, line, expected", [
    ("gen/a.py", MARKED, 5, "excluded"),
    ("ignored.py", MARKED, 5, "not-in-source-set"),
    ("notes.txt", "# no-report: plain text\n", 1, "not-checked"),
    ("a.ts", "let z = ( // no-report: broken script\n", 1, "unparsable"),
    ("a.py", "# long-comment: no rule reads this\n", 1, "no-rule"),
    ("a.py", "x()  # no-report: one # check-skip: two\n", 1, "several-markers"),
    ("a.py", 'x = "no-report: a string"\n', 1, "no-marker"),
    ("a.py", MARKED, 500, "no-marker"),
    ("a.py/b.py", MARKED, 5, "not-a-file"),
])
def test_unsuitable_target_is_refused(repo, ask, name, content, line, expected):
    (repo / ".gitattributes").write_text("gen/** linguist-generated\n")
    (repo / ".gitignore").write_text("ignored.py\n")
    path = repo / name
    path.parent.mkdir(exist_ok=True)
    if expected != "not-a-file":
        path.write_text(content)
    assert code_of(ask(path, line)) == expected


def test_file_outside_an_active_worktree_is_refused(tmp_path, repo, ask):
    outside = tmp_path / "a.py"
    outside.write_text(MARKED)
    assert code_of(ask(outside, 5)) == "inactive"
    (repo / "a.py").write_text(MARKED)
    (repo / "dev.py").unlink()
    assert code_of(ask(repo / "a.py", 5)) == "inactive"


def test_linked_worktree_uses_its_own_manifest(repo, ask):
    (repo / "a.py").write_text(MARKED)
    commit_all(repo)
    git(repo, "worktree", "add", "-q", ".worktrees/topic")
    approve(repo, ENTRY)
    assert code_of(ask(repo / "a.py", 5)) == "already-approved"
    topic = repo / ".worktrees/topic"
    candidate = ask(topic / "a.py", 5)["candidate"]
    assert (candidate["root"], candidate["file"]) == (str(topic.resolve()), "a.py")


def test_manifest_behind_a_link_is_refused(tmp_path, repo, ask):
    (repo / "a.py").write_text(MARKED)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(repo / ".tackbox"), str(elsewhere)],
                       check=True, capture_output=True)
    else:
        (repo / ".tackbox").symlink_to(elsewhere, target_is_directory=True)
    assert code_of(ask(repo / "a.py", 5)) == "linked-manifest"


def test_owner_sees_the_suppressed_finding(repo, ask):
    (repo / "a.py").write_text(MARKED)
    assert "python-swallowed-exception: " in ask(repo / "a.py", 5, finding=True)["candidate"]["finding"]


@pytest.mark.parametrize("content, line, expected", [
    ("# no-report: nothing here can fail\nx = 1\n", 1, "unused-marker"),
    ("# no-report: too far from the handler\n" + SWALLOW, 1, "misplaced-marker"),
])
def test_marker_that_suppresses_nothing_is_refused(repo, ask, content, line, expected):
    (repo / "a.py").write_text(content)
    assert code_of(ask(repo / "a.py", line, finding=True)) == expected


def test_finished_check_without_a_verdict_is_explained_to_the_owner(repo, ask, monkeypatch):
    (repo / "a.py").write_text(MARKED)
    # An engine can finish without checking the file, as with a Go build constraint.
    monkeypatch.setattr(cli, "run_engines", lambda *_: [EngineResult("pyrules", 0, "", "")])
    assert "linked no finding" in ask(repo / "a.py", 5, finding=True)["candidate"]["finding"]


def test_crashed_engine_is_refused_with_its_cause(repo, ask, monkeypatch):
    (repo / "a.py").write_text(MARKED)
    monkeypatch.setattr(cli, "run_engines", lambda *_: [EngineResult("pyrules", 3, "", "analyzer crashed")])
    answer = ask(repo / "a.py", 5, finding=True)
    assert code_of(answer) == "unchecked"
    assert "pyrules did not finish: analyzer crashed" in answer["refusal"]["reason"]


def test_broken_configuration_is_refused_with_its_cause(repo, ask):
    (repo / "a.py").write_text(MARKED)
    (repo / ".tackbox").mkdir()
    (repo / ".tackbox/reporters").write_text("not a declaration\n")
    answer = ask(repo / "a.py", 5, finding=True)
    assert code_of(answer) == "unchecked"
    assert ".tackbox/reporters" in answer["refusal"]["reason"]


@pytest.mark.parametrize("change", [
    {"path": "a.py"}, {"path": 5}, {"line": 0}, {"line": True}, {"line": "5"}, {"finding": 1},
    {"entry": "b.py: no-report: text from the model"},
])
def test_malformed_request_fails(repo, fail, change):
    (repo / "a.py").write_text(MARKED)
    assert "approval request" in fail(request(**{"path": str(repo / "a.py"), **change}))


@pytest.mark.parametrize("raw", [b"", b"[]", b"{", b"\xff"])
def test_unreadable_request_fails(fail, raw):
    assert "approval request" in fail(raw)


@pytest.mark.parametrize("stored, cause", [
    (b"a.py: no-report: fine\nbroken line\n", ".tackbox/approvals:2"),
    (b"\xff\xfe\n", "not UTF-8"),
])
def test_unreadable_manifest_fails(repo, fail, stored, cause):
    (repo / "a.py").write_text(MARKED)
    (repo / ".tackbox").mkdir()
    (repo / approvals.FILENAME).write_bytes(stored)
    assert cause in fail(request(path=str(repo / "a.py")))


def test_broken_repository_fails(repo, fail):
    (repo / "a.py").write_text(MARKED)
    (repo / ".git").rename(repo.parent / "moved")
    cause = break_gitdir(repo)
    assert cause in fail(request(path=str(repo / "a.py")))


@pytest.mark.parametrize("tail", ["b.py: a stray entry", "not an entry"])
def test_marker_that_would_split_its_manifest_line_fails(repo, fail, tail):
    (repo / "a.py").write_text(f"x()  # no-report: a reason\u2028{tail}\n", encoding="utf-8")
    assert "cannot hold the line" in fail(request(path=str(repo / "a.py"), line=1))


def test_process_reads_a_non_ascii_path_as_utf8(repo):
    path = repo / "\u043f\u0443\u0442\u044c.py"
    path.write_text(MARKED)
    raw = json.dumps({"path": str(path), "line": 5, "finding": False}, ensure_ascii=False).encode()
    env = tackbox_env()
    env.pop("PYTHONUTF8", None)
    run = subprocess.run([sys.executable, "-m", "tackbox.cli", "approval-request"],
                         input=raw, env=env, capture_output=True)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["candidate"]["file"] == path.name
