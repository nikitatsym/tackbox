mod cache;
mod charset;
mod documents;
mod facts;
mod inventory;

use std::collections::BTreeSet;
use std::env;
use std::ffi::OsString;
use std::fs;
use std::io::{self, BufWriter, Write};
use std::path::{self, Path, PathBuf};
use std::process::ExitCode;

use serde::Serialize;

use documents::Documents;
use facts::{Check, Finding, Link};
use inventory::{Inventory, Target, join};

const VERSION: &str = match option_env!("TACKBOX_VERSION") {
    Some(version) => version,
    None => "dev",
};

fn main() -> ExitCode {
    run().unwrap_or_else(|message| {
        eprintln!("tackbox-mdlint: {message}");
        ExitCode::from(2)
    })
}

fn run() -> Result<ExitCode, String> {
    let args = env::args_os()
        .skip(1)
        .map(OsString::into_string)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|arg| format!("argument is not UTF-8: {}", arg.display()))?;
    if args.iter().any(|arg| arg == "--version") {
        println!("tackbox-mdlint {VERSION}");
        return Ok(ExitCode::SUCCESS);
    }
    let options = Options::parse(args)?;
    let inventory = Inventory::parse(&read_list(&options.link_targets)?)
        .map_err(|error| format!("{}: {error}", options.link_targets.display()))?;
    let mut documents = Documents::new(&options.repo_root, options.cache_dir.as_deref());

    let mut out = BufWriter::new(io::stdout().lock());
    let mut code = 0;
    for file in &options.files {
        let report = check(file, &options.repo_root, &inventory, &mut documents);
        for failure in &report.failures {
            eprintln!("tackbox-mdlint: {file}: {failure}");
        }
        code = code.max(report.exit_code());
        write_report(&mut out, file, &report, options.machine).map_err(cannot_write)?;
    }
    out.flush().map_err(cannot_write)?;
    documents.save();
    Ok(ExitCode::from(code))
}

fn cannot_write(error: io::Error) -> String {
    format!("cannot write the report: {error}")
}

struct Options {
    machine: bool,
    files: Vec<String>,
    repo_root: PathBuf,
    link_targets: PathBuf,
    cache_dir: Option<PathBuf>,
}

impl Options {
    fn parse(args: Vec<String>) -> Result<Self, String> {
        let mut machine = false;
        let mut files = Vec::new();
        let (mut repo_root, mut link_targets, mut cache_dir) = (None, None, None);
        let mut args = args.into_iter();
        while let Some(arg) = args.next() {
            let mut value = || {
                let value = args.next().ok_or_else(|| format!("{arg} needs a value"));
                value.map(PathBuf::from)
            };
            match arg.as_str() {
                "--machine" => machine = true,
                "--repo-root" => repo_root = Some(value()?),
                "--link-targets-from" => link_targets = Some(value()?),
                "--cache-dir" => cache_dir = Some(value()?),
                "--files-from" => files.extend(
                    read_list(&value()?)?
                        .lines()
                        .filter(|line| !line.is_empty())
                        .map(str::to_owned),
                ),
                option if option.starts_with("--") => {
                    return Err(format!("unknown option {option}"));
                }
                _ => files.push(arg),
            }
        }
        let (Some(repo_root), Some(link_targets)) = (repo_root, link_targets) else {
            return Err(
                "--repo-root <dir> and --link-targets-from <list-file> are required \
                        (the cross-file link rule needs the whole-tree target inventory)"
                    .to_owned(),
            );
        };
        if files.is_empty() {
            return Err("no files supplied".to_owned());
        }
        Ok(Self {
            machine,
            files,
            repo_root,
            link_targets,
            cache_dir,
        })
    }
}

fn read_list(path: &Path) -> Result<String, String> {
    fs::read_to_string(path).map_err(|error| format!("{}: {error}", path.display()))
}

#[derive(Default)]
struct Report {
    findings: Vec<Finding>,
    failures: BTreeSet<String>,
}

impl Report {
    fn exit_code(&self) -> u8 {
        match (self.failures.is_empty(), self.findings.is_empty()) {
            (false, _) => 2,
            (true, false) => 1,
            (true, true) => 0,
        }
    }
}

fn check(file: &str, root: &Path, inventory: &Inventory, documents: &mut Documents) -> Report {
    let mut report = Report::default();
    let source = repo_relative(root, file)
        .and_then(|source| documents.facts(&source).map(|facts| (source, facts)));
    let (source, facts) = match source {
        Ok(known) => known,
        Err(failure) => {
            report.failures.insert(failure);
            return report;
        }
    };
    report.findings.clone_from(&facts.findings);
    let directory = source.rsplit_once('/').map_or("", |(parent, _)| parent);
    for link in &facts.links {
        match broken(link, directory, inventory, documents) {
            Ok(None) => {}
            Ok(Some(detail)) => report.findings.push(Finding {
                line: link.line,
                column: link.column,
                check: Check::Link,
                message: format!("Broken relative link target [{detail}]"),
            }),
            Err(failure) => {
                report.failures.insert(failure);
            }
        }
    }
    report
        .findings
        .sort_by_key(|finding| (finding.line, finding.column, finding.check));
    report
}

fn broken(
    link: &Link,
    directory: &str,
    inventory: &Inventory,
    documents: &mut Documents,
) -> Result<Option<String>, String> {
    let Some(target) = join(directory, &link.path) else {
        return Ok(Some(format!(
            "link target escapes the repository root: {}",
            link.path
        )));
    };
    match (inventory.find(&target), &link.fragment) {
        (Target::Missing, _) => Ok(Some(format!("link target does not exist: {target}"))),
        (Target::File, Some(fragment)) if target.ends_with(".md") => {
            let facts = documents
                .facts(&target)
                .map_err(|error| format!("link target {target}: {error}"))?;
            let known = fragment == "top" || facts.anchors.contains(fragment);
            Ok((!known).then(|| format!("link fragment not found in target: {target}#{fragment}")))
        }
        (Target::File | Target::Unchecked, _) => Ok(None),
    }
}

// Preserve Git's spelling when the on-disk case differs.
fn repo_relative(root: &Path, file: &str) -> Result<String, String> {
    let absolute = |path: &Path| path::absolute(path).map_err(|error| error.to_string());
    let canonical = |path: &Path| fs::canonicalize(path).map_err(|error| error.to_string());
    let file = Path::new(file);
    let inside = match absolute(file)?.strip_prefix(absolute(root)?) {
        Ok(inside) => inside.to_owned(),
        // The root and the working directory can name one place through a symlink.
        Err(_) => canonical(file)?
            .strip_prefix(canonical(root)?)
            .map_err(|_| "outside the repository root".to_owned())?
            .to_owned(),
    };
    let inside = inside.to_str().ok_or("path is not UTF-8")?;
    let inside = inside.replace(path::MAIN_SEPARATOR, "/");
    join("", &inside).ok_or_else(|| "outside the repository root".to_owned())
}

#[derive(Serialize)]
struct FindingRecord<'a> {
    file: &'a str,
    line: usize,
    rule: &'a str,
    message: &'a str,
}

#[derive(Serialize)]
struct CheckedRecord<'a> {
    checked: &'a str,
}

fn write_report(
    out: &mut impl Write,
    file: &str,
    report: &Report,
    machine: bool,
) -> io::Result<()> {
    for finding in &report.findings {
        let (rule, alias) = finding.check.names();
        let (line, message) = (finding.line, &finding.message);
        if machine {
            let record = FindingRecord {
                file,
                line,
                rule,
                message,
            };
            serde_json::to_writer(&mut *out, &record)?;
            writeln!(out)?;
        } else {
            let column = finding.column;
            writeln!(out, "{file}:{line}:{column} {rule}/{alias} {message}")?;
        }
    }
    if machine && report.failures.is_empty() {
        serde_json::to_writer(&mut *out, &CheckedRecord { checked: file })?;
        writeln!(out)?;
    }
    Ok(())
}
