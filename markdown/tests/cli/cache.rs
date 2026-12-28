use std::fs::{self, File};
use std::path::PathBuf;
use std::time::{Duration, SystemTime};

use super::{Repo, Run};

const DIR: &str = ".cache/engine";

impl Repo {
    fn cached(&self, targets: &[&str], file: &str) -> Run {
        self.lint(targets, &["--cache-dir", DIR, file])
    }

    fn facts(&self) -> PathBuf {
        self.path(DIR).join("facts.tackbox-mdlint")
    }

    fn stored(&self) -> Vec<(String, String)> {
        let text = fs::read_to_string(self.facts()).expect("the facts were saved");
        let entries = text.lines().map(|line| line.split_once(' '));
        entries
            .map(|entry| entry.expect("a key and its facts"))
            .map(|(key, json)| (key.to_owned(), json.to_owned()))
            .collect()
    }

    /// Replaces a file without a change in size or modification time.
    fn swap(&self, name: &str, text: &str) {
        let path = self.path(name);
        let before = fs::metadata(&path).expect("the file exists");
        assert_eq!(before.len(), text.len() as u64);
        self.write(name, text);
        let modified = before.modified().expect("a modification time");
        set_modified(&path, modified);
    }
}

fn set_modified(path: &PathBuf, time: SystemTime) {
    let file = File::options().write(true).open(path).expect("opened");
    file.set_modified(time).expect("changed");
}

#[test]
fn stored_facts_replace_parsing_the_same_bytes() {
    let repo = Repo::new(&[("a.md", "[x]()\n"), ("b.md", "# B\n")]);
    let findings = repo.cached(&[], "a.md").findings();
    assert_eq!(findings.len(), 1);
    assert_eq!(repo.cached(&[], "a.md").findings(), findings);
    let [(key, _)] = &repo.stored()[..] else {
        panic!("one document, one entry");
    };

    // Under the key of a.md, the facts of a clean document show what is read.
    fs::remove_file(repo.facts()).expect("removed");
    assert_eq!(repo.cached(&[], "b.md").findings(), [""; 0]);
    let clean = &repo.stored()[0].1;
    fs::write(repo.facts(), format!("{key} {clean}\n")).expect("written");
    assert_eq!(repo.cached(&[], "a.md").findings(), [""; 0]);
}

#[test]
fn only_the_flag_turns_the_cache_on() {
    let repo = Repo::new(&[("a.md", "# A\n")]);
    repo.lint(&[], &["a.md"]);
    assert!(!repo.path(DIR).exists());
    repo.cached(&[], "a.md");
    let files = fs::read_dir(repo.path(DIR)).expect("created");
    let files: Vec<_> = files.map(|file| file.expect("listed").path()).collect();
    assert_eq!(files, [repo.facts()]);
}

#[test]
fn facts_of_other_documents_are_kept_and_a_warm_run_writes_nothing() {
    let repo = Repo::new(&[("a.md", "# A\n"), ("b.md", "# B\n")]);
    repo.cached(&[], "a.md");
    repo.cached(&[], "b.md");
    assert_eq!(repo.stored().len(), 2);

    let old = SystemTime::now() - Duration::from_secs(86_400);
    set_modified(&repo.facts(), old);
    let aged = fs::metadata(repo.facts()).expect("kept").modified();
    repo.cached(&[], "a.md");
    let after = fs::metadata(repo.facts()).expect("kept").modified();
    assert_eq!(after.expect("a time"), aged.expect("a time"));
}

#[test]
fn the_facts_needed_last_stay_when_the_file_is_full() {
    let repo = Repo::new(&[("a.md", "# A\n"), ("b.md", "# B\n")]);
    repo.cached(&[], "a.md");
    let needed = repo.stored();
    let mut text = format!("{} {}\n", "0".repeat(64), "x".repeat(9 << 20));
    for (key, json) in &needed {
        text += &format!("{key} {json}\n");
    }
    fs::write(repo.facts(), text).expect("written");

    repo.lint(&[], &["--cache-dir", DIR, "a.md", "b.md"]);
    let stored = repo.stored();
    assert_eq!(stored.len(), 2);
    assert!(stored.contains(&needed[0]));
}

#[test]
fn an_edit_that_keeps_size_and_time_is_seen() {
    let repo = Repo::new(&[("a.md", "[x](#a)\n\n# A\n")]);
    assert_eq!(repo.cached(&[], "a.md").findings(), [""; 0]);
    repo.swap("a.md", "[x](#a)\n\n# B\n");
    assert_eq!(repo.cached(&[], "a.md").findings().len(), 1);
}

#[test]
fn a_target_outside_the_checked_scope_is_followed() {
    let repo = Repo::new(&[("a.md", "[x](b.md#one)\n"), ("b.md", "# One\n\n[y]()\n")]);
    let targets = ["F a.md", "F b.md"];
    assert_eq!(repo.cached(&targets, "a.md").findings(), [""; 0]);
    repo.swap("b.md", "# Two\n\n[y]()\n");
    let findings = repo.cached(&targets, "a.md").findings();
    assert_eq!(findings.len(), 1);
    assert!(findings[0].contains("fragment not found in target: b.md#one"));
    repo.swap("b.md", "# One\n\n[y]()\n");
    assert_eq!(repo.cached(&targets, "a.md").findings(), [""; 0]);
}

#[test]
fn links_follow_the_inventory_of_each_run() {
    let repo = Repo::new(&[("a.md", "[x](b.md#gone)\n"), ("b.md", "# B\n")]);
    let gone = "fragment not found";
    let missing = "does not exist";
    for (targets, problem) in [
        (vec!["F b.md"], Some(gone)),
        (vec!["L b.md"], None),
        (vec!["F b.md"], Some(gone)),
        (vec!["F other.md"], Some(missing)),
        (vec!["G b.md"], None),
        (vec!["F b.md/c.md"], None),
        (vec![], Some(missing)),
    ] {
        let findings = repo.cached(&targets, "a.md").findings();
        match problem {
            Some(problem) => assert!(findings[0].contains(problem), "{targets:?}: {findings:?}"),
            None => assert_eq!(findings, [""; 0], "{targets:?}"),
        }
    }
}

#[test]
fn damaged_facts_are_reported_and_rebuilt() {
    let repo = Repo::new(&[("a.md", "[x]()\n")]);
    let findings = repo.cached(&[], "a.md").findings();
    let key = repo.stored().remove(0).0;
    for damage in [
        format!("{key} {{").as_bytes(),
        format!("{key} {{}}").as_bytes(),
        format!("{key} ").as_bytes(),
        b"\xff",
    ] {
        fs::write(repo.facts(), damage).expect("damaged");
        let run = repo.cached(&[], "a.md");
        assert!(run.stderr.starts_with("tackbox-mdlint: warning: "));
        assert_eq!((run.code, run.stdout.lines().count()), (1, 1));
        assert_eq!(repo.cached(&[], "a.md").findings(), findings);
        assert_eq!(repo.stored().len(), 1);
    }
}

#[test]
fn an_unusable_cache_does_not_change_the_verdict() {
    let repo = Repo::new(&[("a.md", "# A\n"), ("b.md", "[x]()\n"), ("file", "")]);
    for (file, code) in [("a.md", 0), ("b.md", 1)] {
        let run = repo.lint(&[], &["--cache-dir", "file", file]);
        assert_eq!(run.code, code);
        assert!(
            run.stderr
                .starts_with("tackbox-mdlint: warning: no cache: ")
        );
    }
    // A directory in the place of the file can be neither read nor replaced.
    fs::create_dir_all(repo.facts()).expect("created");
    let run = repo.cached(&[], "b.md");
    assert_eq!(run.code, 1);
    assert!(run.stderr.starts_with("tackbox-mdlint: warning: "));
}

#[test]
fn a_failure_is_not_remembered() {
    let repo = Repo::new(&[("a.md", "[x](b.md#b)\n")]);
    for _ in 0..2 {
        assert_eq!(repo.cached(&["F b.md"], "a.md").code, 2);
    }
    repo.write("b.md", "# B\n");
    assert_eq!(repo.cached(&["F b.md"], "a.md").findings(), [""; 0]);
}
