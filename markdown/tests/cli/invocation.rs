use std::fs;
use std::process::Stdio;

use serde_json::{Value, json};

use super::{Repo, Run, binary};

fn records(stdout: &str) -> Vec<Value> {
    let lines = stdout.lines().map(serde_json::from_str);
    lines.collect::<Result<_, _>>().expect("JSON lines")
}

#[test]
fn a_machine_report_lists_findings_and_every_checked_file() {
    let repo = Repo::new(&[("a.md", "# A\n"), ("b.md", "\n[x](gone.md)\n")]);
    let run = repo.lint(&[], &["--machine", "a.md", "b.md"]);
    assert_eq!((run.code, run.stderr.as_str()), (1, ""));
    assert_eq!(
        records(&run.stdout),
        [
            json!({"checked": "a.md"}),
            json!({
                "file": "b.md",
                "line": 2,
                "rule": "MD-LINK",
                "message": "Broken relative link target [link target does not exist: gone.md]",
            }),
            json!({"checked": "b.md"}),
        ]
    );
    // The CLI tells the two kinds of record apart by this prefix.
    assert!(run.stdout.starts_with(r#"{"checked":"#));
}

#[test]
fn a_file_list_works_like_arguments() {
    let repo = Repo::new(&[("a b.md", "[x]()\n"), ("c.md", "[x]()\n")]);
    let expected = repo.lint(&[], &["a b.md", "c.md"]).stdout;
    assert_eq!(expected.lines().count(), 2);
    for list in ["a b.md\nc.md\n", "a b.md\r\nc.md\r\n", "\na b.md\n\nc.md"] {
        repo.write("files.txt", list);
        let run = repo.lint(&[], &["--files-from", "files.txt"]);
        assert_eq!(run.stdout, expected, "{list:?}");
    }
}

#[test]
fn an_unreadable_file_keeps_the_verdicts_of_the_others() {
    let repo = Repo::new(&[("a.md", "[x]()\n"), ("c.md", "# C\n")]);
    let run = repo.lint(&[], &["--machine", "a.md", "gone.md", "c.md"]);
    assert_eq!(run.code, 2);
    assert!(run.stderr.starts_with("tackbox-mdlint: gone.md: "));
    assert_eq!(run.stderr.lines().count(), 1);
    let records = records(&run.stdout);
    assert_eq!(records[0]["rule"], "MD042");
    assert_eq!(
        records[1..],
        [json!({"checked": "a.md"}), json!({"checked": "c.md"})]
    );
}

#[test]
fn an_unreadable_target_leaves_its_source_unchecked() {
    let repo = Repo::new(&[("a.md", "[x](b.md#x) [y](b.md#y) [z](gone.md)\n")]);
    let run = repo.lint(&["F b.md"], &["--machine", "a.md"]);
    assert_eq!(run.code, 2);
    assert!(
        run.stderr
            .starts_with("tackbox-mdlint: a.md: link target b.md: ")
    );
    assert_eq!(run.stderr.lines().count(), 1);
    let records = records(&run.stdout);
    assert_eq!(records.len(), 1);
    assert_eq!(records[0]["rule"], "MD-LINK");
}

#[test]
fn a_wrong_call_is_an_error_with_its_reason() {
    let repo = Repo::new(&[("a.md", "# A\n"), ("bad.txt", "a.md\n")]);
    let root = repo.dir.path().to_str().expect("a UTF-8 path");
    repo.write("targets.txt", "F\ta.md\n");
    for (args, reason) in [
        (vec!["--repo-root", root, "a.md"], "are required"),
        (
            vec!["--link-targets-from", "targets.txt", "a.md"],
            "are required",
        ),
        (
            vec!["--repo-root", root, "--link-targets-from", "targets.txt"],
            "no files supplied",
        ),
        (
            vec![
                "--repo-root",
                root,
                "--link-targets-from",
                "gone.txt",
                "a.md",
            ],
            "gone.txt: ",
        ),
        (
            vec![
                "--repo-root",
                root,
                "--link-targets-from",
                "bad.txt",
                "a.md",
            ],
            "bad.txt: invalid link target",
        ),
        (vec!["--files-from", "gone.txt"], "gone.txt: "),
        (vec!["--files-from"], "--files-from needs a value"),
        (vec!["--fix", "a.md"], "unknown option --fix"),
    ] {
        let output = binary().current_dir(repo.dir.path()).args(&args).output();
        let run = Run::from(output.expect("the binary starts"));
        assert_eq!((run.code, run.stdout.as_str()), (2, ""), "{args:?}");
        assert!(run.stderr.starts_with("tackbox-mdlint: "), "{}", run.stderr);
        assert!(run.stderr.contains(reason), "{args:?}: {}", run.stderr);
    }
}

#[test]
fn a_report_larger_than_a_pipe_arrives_whole_or_fails() {
    const COUNT: usize = 3000;
    let repo = Repo::new(&[("a.md", &"[text]()\n\n".repeat(COUNT))]);
    let run = repo.lint(&[], &["a.md"]);
    assert_eq!((run.code, run.stdout.lines().count()), (1, COUNT));
    let run = repo.lint(&[], &["--machine", "a.md"]);
    assert_eq!((run.code, records(&run.stdout).len()), (1, COUNT + 1));

    let mut command = repo.command(&[]);
    let command = command.arg("a.md").stdout(Stdio::piped());
    let mut child = command.stderr(Stdio::piped()).spawn().expect("started");
    drop(child.stdout.take());
    let run = Run::from(child.wait_with_output().expect("finished"));
    assert_eq!(run.code, 2);
    assert!(
        run.stderr
            .starts_with("tackbox-mdlint: cannot write the report: ")
    );
}

#[test]
fn files_are_named_from_the_working_directory() {
    let repo = Repo::new(&[("docs/a.md", "[x](gone.md)\n")]);
    let expected = "a.md:1:1 MD-LINK/link-integrity Broken relative link target \
                    [link target does not exist: docs/gone.md]";
    // The canonical root is another spelling of the same place on Windows and macOS.
    let canonical = fs::canonicalize(repo.dir.path()).expect("the root exists");
    for root in [repo.dir.path(), &canonical] {
        let output = binary()
            .current_dir(repo.path("docs"))
            .arg("--repo-root")
            .arg(root)
            .arg("--link-targets-from")
            .arg({
                repo.write("targets.txt", "");
                repo.path("targets.txt")
            })
            .arg("a.md")
            .output();
        let run = Run::from(output.expect("the binary starts"));
        assert_eq!(run.findings(), [expected], "{}", root.display());
    }
}

#[test]
fn a_file_outside_the_root_is_an_error() {
    let repo = Repo::new(&[("root/a.md", "# A\n"), ("b.md", "# B\n")]);
    repo.write("targets.txt", "");
    let output = binary()
        .current_dir(repo.dir.path())
        .args(["--repo-root", "root", "--link-targets-from", "targets.txt"])
        .arg("b.md")
        .output();
    let run = Run::from(output.expect("the binary starts"));
    assert_eq!(run.code, 2);
    assert_eq!(
        run.stderr,
        "tackbox-mdlint: b.md: outside the repository root\n"
    );
}

#[test]
fn the_version_needs_no_other_arguments() {
    let output = binary().arg("--version").output();
    let run = Run::from(output.expect("the binary starts"));
    assert_eq!((run.code, run.stderr.as_str()), (0, ""));
    assert!(run.stdout.starts_with("tackbox-mdlint "));
}
