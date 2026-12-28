import json
import subprocess
import sys

from conftest import commit_all, init_repo, plant, run_lint, tackbox_env


def _issues(repo, *args):
    report = repo / "issues.json"
    result = run_lint(repo, repo.parent / "cache", "--no-cache", "--codequality", str(report), *args)
    assert result.returncode == 1, (result.stdout, result.stderr)
    return [
        (issue["location"]["path"], issue["location"]["lines"]["begin"], issue["check_name"])
        for issue in json.loads(report.read_text())
    ]


def test_rust_errors_and_ignored_tests(tmp_path):
    (tmp_path / "lib.rs").write_text('''fn clean() {
    let _ = count();
    let _ = std::fs::read(path).unwrap();
    let _ = f()?;
    let keep = f().ok();
    consume(f().ok());
    if let Err(e) = f() { report(e); }
    match f() { Err(e) if expected(e) => {}, Err(_) => retry(), Ok(_) => {} }
    let text = r#"// no-report: not a comment
    #[ignore] f().ok();"#;
}
fn optional() -> Option<()> { f().ok() }
#[ignore = "network"]
#[test] fn remote() {}
fn lost() {
    let _ = std::fs::remove_file(path);
    let _: Result<(), E> = run();
    let _ = work().ok();
    // ast-grep-ignore
    work().ok();
    match result { Ok(_) => valid(),
        Err(_) => { /* deliberately empty */ }
    }
    if let Err(..) = call() {}
}
#[test]
#[ignore]
fn skipped() {}
#[ignore = "   "]
#[test] fn blank() {}
''')
    init_repo(tmp_path, commit=True)
    assert _issues(tmp_path) == [
        ('lib.rs', 13, 'RS003'),
        *(('lib.rs', line, 'RS001') for line in (16, 17, 18)),
        ('lib.rs', 19, 'RS006'),
        ('lib.rs', 20, 'RS001'),
        *(('lib.rs', line, 'RS002') for line in (22, 24)),
        *(('lib.rs', line, 'RS003') for line in (27, 29)),
    ]


def test_rust_direct_filesystem_discards_require_a_standard_path(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "file.rs").write_text('''use std::{io, fs};
fn update() {
    fs::write(path, bytes);
    let _ = fs::remove_file(path);
    std::fs::create_dir(dir);
    fs::create_dir(dir)?;
    let _ = fs::read(file)?;
    let result = fs::read(file);
}
mod custom {
    use other::fs;
    fn edit() { let _ = fs::write(path, bytes); }
}
mod temp {
    use std::fs::{self, File};
    fn clean() { let _ = fs::remove_dir_all(path); }
}
''')
    assert _issues(tmp_path) == [("file.rs", line, "RS001") for line in (3, 4, 5, 16)]


def test_rust_parse_fallbacks_and_filtered_errors(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "input.rs").write_text('''fn read() {
    let depth = arg.parse().unwrap_or(8);
    let count = arg.parse::<u32>().unwrap_or_default();
    let delay = timeout.parse::<u64>().ok().unwrap_or(100);
    let size = arg.parse::<usize>()?;
    let host = value.unwrap_or_default();
    let path = source.parse().unwrap_or_else(|e| panic!("{e}"));
    let values = rows
        .filter_map(Result::ok)
        .collect();
    let entries = files.filter_map(|entry| entry.ok());
    let numbers = iter.flat_map(Result::into_iter);
    let valid = data.filter_map(|x| x.checked_add(1));
    let all = other.collect::<Result<Vec<_>, _>>()?;
    // parse-skip: invalid value means auto
    let scale = raw.parse().unwrap_or_default();
}
''')
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox" / "approvals").write_text(
        "input.rs#read: parse-skip: invalid value means auto\n"
    )
    assert _issues(tmp_path) == [
        *(("input.rs", line, "RS004") for line in (2, 3, 4)),
        *(("input.rs", line, "RS005") for line in (9, 11, 12)),
    ]


def test_rust_conditional_ignore_requires_approval(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "test.rs").write_text('''#[cfg_attr(not(unix), ignore)]
#[test] fn portable() {}
#[cfg_attr(feature = "small", ignore = " ")]
#[test] fn slow() {}
#[cfg_attr(not(unix), ignore = "requires unix sockets")]
#[test] fn sockets() {}
#[cfg_attr(unix, cfg_attr(feature = "net", ignore = "slow"))]
#[test] fn network() {}
#[cfg_attr(unix, allow(dead_code), /* pending */ ignore = "slow", inline)]
#[test] fn repeated() {}
#[cfg_attr(feature = "ignore", allow(dead_code))]
#[cfg_attr(ignore, allow(dead_code))]
fn helper() {}
''')
    assert _issues(tmp_path) == [
        *(("test.rs", line, "RS003") for line in (1, 3, 5, 7, 9)),
        *(("test.rs", line, "RS006") for line in (9, 11, 12)),
    ]


def test_rust_human_output_preserves_unicode_paths_on_a_cp1252_console(tmp_path):
    name = "\u6771.rs"
    (tmp_path / name).write_text("#[ignore]\n#[test] fn probe() {}\n")
    (tmp_path / "paths").write_text(name + "\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "tackbox.rustlint", "--files-from", "paths"],
        cwd=tmp_path, env=tackbox_env(PYTHONIOENCODING="cp1252"), capture_output=True,
    )
    assert result.returncode == 1 and f"{name}:1: RS003:".encode() in result.stdout, result.stderr


def test_rust_crash_after_a_finding_does_not_exit_as_findings(tmp_path):
    (tmp_path / "a.rs").write_text("fn f() { g().ok(); }\n")
    (tmp_path / "b.rs").write_text("// planted\n")
    (tmp_path / "paths").write_text("a.rs\nb.rs\n")
    path = plant(tmp_path / "site", """
from tackbox import scopes

scan = scopes._ast_scan
scopes._ast_scan = lambda content, rules: [{}] if "planted" in content else scan(content, rules)
""")
    result = subprocess.run(
        [sys.executable, "-m", "tackbox.rustlint", "--files-from", "paths"],
        cwd=tmp_path, env=tackbox_env(PYTHONPATH=path), capture_output=True, text=True,
    )
    assert result.returncode == 2 and "KeyError" in result.stderr, result.stderr
    assert "a.rs:1: RS001" in result.stdout


def test_rust_marker_continuations_end_at_code_or_a_blank_line(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "test.rs").write_text('''// test-skip: requires a device
// with a USB port

#[ignore]
#[test] fn first() {}
// test-skip: requires a device
fn other() {} // not a continuation
#[ignore]
#[test] fn second() {}
''')
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox" / "approvals").write_text("test.rs: test-skip: requires a device\n" * 2)
    assert _issues(tmp_path) == [("test.rs", 4, "RS003"), ("test.rs", 8, "RS003")]


def test_rust_scopes_and_exclusions(tmp_path):
    (tmp_path / "old.rs").write_text("fn old() { stale().ok(); }\n")
    (tmp_path / ".gitattributes").write_text("gen.rs linguist-generated\nv.rs linguist-vendored\n")
    init_repo(tmp_path, commit=True)
    (tmp_path / "new.rs").write_text("fn new() { if let Err(e) = g() {} }\n")
    commit_all(tmp_path)
    for name in ("gen.rs", "v.rs"):
        (tmp_path / name).write_text("// no-report: excluded file\nfn f() { g().ok(); }\n")
    (tmp_path / "dirty.rs").write_text("#[ignore]\n#[test] fn pending() {}\n")
    dirty = ("dirty.rs", 1, "RS003")
    assert _issues(tmp_path, "--changed") == [dirty]
    assert _issues(tmp_path, "--since", "HEAD~") == [dirty, ("new.rs", 1, "RS002")]


def test_rust_markers_require_scope_and_explain_suppressed_findings(tmp_path):
    (tmp_path / "lib.rs").write_text('''mod tests {
    #[test]
    // ast-grep-ignore
    // test-skip: needs hardware
    #[ignore]
    fn hardware() {
        // no-report: reading the optional ast-grep-ignore fixture
        load().ok();
        // no-report: tiny
        if let Err(_) = f() {}
    }
}
''')
    init_repo(tmp_path, commit=True)
    result = run_lint(tmp_path, tmp_path / "cache")
    assert result.returncode == 1
    assert "RS003" in result.stdout and "RS001" in result.stdout
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox" / "approvals").write_text(
        "lib.rs#tests: test-skip: needs hardware\n"
        "lib.rs#tests.hardware: no-report: reading the optional ast-grep-ignore fixture\n"
        "lib.rs#tests.hardware: no-report: tiny\n"
    )
    assert _issues(tmp_path) == [("lib.rs", 3, "RS006"), ("lib.rs", 7, "RS006"), ("lib.rs", 10, "RS002")]


def test_rust_duplicate_reports_both_ends_then_honors_one_approval(tmp_path):
    init_repo(tmp_path)
    body = "fn render() {\n" + "".join(f"    draw(x, y, {i});\n" for i in range(11)) + "}\n"
    for path in ("a.rs", "b.rs"):
        (tmp_path / path).write_text(body)
    (tmp_path / "short.rs").write_text("fn render() {\n    draw(x, y, 0);\n}\n")
    assert _issues(tmp_path) == [("a.rs", 1, "DUP001"), ("b.rs", 1, "DUP001")]
    marker = "dup-ok: independent examples"
    (tmp_path / "a.rs").write_text(f"// {marker}\n{body}")
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox" / "approvals").write_text(f"a.rs: {marker}\n")
    assert _issues(tmp_path) == [("b.rs", 1, "DUP001")]
