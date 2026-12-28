mod cache;
mod charset;
mod invocation;
mod links;
mod rules;

use std::fs;
use std::path::PathBuf;
use std::process::{Command, Output};

use tempfile::TempDir;

const PRIVET: &str = "\u{41f}\u{440}\u{438}\u{432}\u{435}\u{442}";

struct Repo {
    dir: TempDir,
}

struct Run {
    code: i32,
    stdout: String,
    stderr: String,
}

impl From<Output> for Run {
    fn from(output: Output) -> Self {
        Self {
            code: output.status.code().expect("the binary was not killed"),
            stdout: String::from_utf8(output.stdout).expect("stdout is UTF-8"),
            stderr: String::from_utf8(output.stderr).expect("stderr is UTF-8"),
        }
    }
}

impl Run {
    fn findings(self) -> Vec<String> {
        assert_eq!(self.stderr, "");
        let findings: Vec<String> = self.stdout.lines().map(str::to_owned).collect();
        assert_eq!(self.code, i32::from(!findings.is_empty()));
        findings
    }
}

impl Repo {
    fn new(files: &[(&str, &str)]) -> Self {
        let repo = Self {
            dir: TempDir::new().expect("a temporary directory"),
        };
        for (name, text) in files {
            repo.write(name, text);
        }
        repo
    }

    fn path(&self, name: &str) -> PathBuf {
        self.dir.path().join(name)
    }

    fn write(&self, name: &str, text: impl AsRef<[u8]>) {
        let path = self.path(name);
        fs::create_dir_all(path.parent().expect("a parent directory")).expect("created");
        fs::write(path, text).expect("written");
    }

    /// `targets` holds `<kind> <path>` entries.
    fn command(&self, targets: &[&str]) -> Command {
        let list: String = targets
            .iter()
            .map(|target| target.replacen(' ', "\t", 1) + "\n")
            .collect();
        self.write(".targets", list);
        let mut command = binary();
        command
            .current_dir(self.dir.path())
            .arg("--repo-root")
            .arg(self.dir.path())
            .arg("--link-targets-from")
            .arg(self.path(".targets"));
        command
    }

    fn lint(&self, targets: &[&str], args: &[&str]) -> Run {
        let output = self.command(targets).args(args).output();
        output.expect("the binary starts").into()
    }
}

fn binary() -> Command {
    Command::new(env!("CARGO_BIN_EXE_tackbox-mdlint"))
}

fn lint_text(text: &str) -> Vec<String> {
    Repo::new(&[("a.md", text)])
        .lint(&["F a.md"], &["a.md"])
        .findings()
}
