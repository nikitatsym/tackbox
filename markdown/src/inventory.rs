//! Use Git's inventory: ignored files can exist locally but not in a clean clone.

use std::collections::BTreeMap;
use std::ops::Bound;

enum Kind {
    File,
    Symlink,
    Gitlink,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Target {
    File,
    /// Accept directories, symlinks and submodule contents without checking fragments.
    Unchecked,
    Missing,
}

pub struct Inventory(BTreeMap<String, Kind>);

impl Inventory {
    /// Reads `<kind>\t<path>` lines.
    pub fn parse(list: &str) -> Result<Self, String> {
        let entries = list.lines().filter(|line| !line.is_empty()).map(|line| {
            let (kind, path) = match line.split_once('\t') {
                Some(("F", path)) => (Kind::File, path),
                Some(("L", path)) => (Kind::Symlink, path),
                Some(("G", path)) => (Kind::Gitlink, path),
                _ => return Err(format!("invalid link target {line:?}")),
            };
            Ok((path.to_owned(), kind))
        });
        entries.collect::<Result<_, _>>().map(Self)
    }

    pub fn find(&self, path: &str) -> Target {
        match self.0.get(path) {
            Some(Kind::File) => Target::File,
            Some(Kind::Symlink | Kind::Gitlink) => Target::Unchecked,
            None if path.is_empty() || self.in_gitlink(path) || self.is_directory(path) => {
                Target::Unchecked
            }
            None => Target::Missing,
        }
    }

    fn in_gitlink(&self, path: &str) -> bool {
        path.match_indices('/')
            .any(|(end, _)| matches!(self.0.get(&path[..end]), Some(Kind::Gitlink)))
    }

    /// Git records no directories: one exists when an entry lies under it.
    fn is_directory(&self, path: &str) -> bool {
        let prefix = format!("{path}/");
        self.0
            .range::<str, _>((Bound::Excluded(prefix.as_str()), Bound::Unbounded))
            .next()
            .is_some_and(|(entry, _)| entry.starts_with(&prefix))
    }
}

/// Resolves `path` against `directory`, or returns `None` when it leaves the root.
pub fn join(directory: &str, path: &str) -> Option<String> {
    let mut parts: Vec<&str> = Vec::new();
    for part in directory.split('/').chain(path.split('/')) {
        match part {
            "" | "." => {}
            ".." => {
                parts.pop()?;
            }
            _ => parts.push(part),
        }
    }
    Some(parts.join("/"))
}
