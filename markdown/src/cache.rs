//! One `<sha256> <json>` line per document. Separate files trigger costly Windows antivirus scans.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fmt::Write;
use std::fs;
use std::io::{self, ErrorKind};
use std::path::{Path, PathBuf};
use std::process;

use sha2::{Digest, Sha256};

use crate::facts::Facts;

const MAX_BYTES: usize = 8 << 20;

pub struct Cache {
    path: PathBuf,
    stored: &'static str,
    entries: HashMap<&'static str, &'static str>,
    used: HashSet<&'static str>,
    added: BTreeMap<String, String>,
}

pub fn warn(message: &str) {
    eprintln!("tackbox-mdlint: warning: {message}");
}

pub fn key(bytes: &[u8]) -> String {
    Sha256::digest(bytes)
        .iter()
        .fold(String::with_capacity(64), |mut key, byte| {
            write!(key, "{byte:02x}").expect("writing to a String cannot fail");
            key
        })
}

impl Cache {
    pub fn open(dir: &Path) -> io::Result<Self> {
        fs::create_dir_all(dir)?;
        let path = dir.join("facts.tackbox-mdlint");
        let stored = match fs::read_to_string(&path) {
            Ok(text) => text,
            Err(error) if error.kind() == ErrorKind::NotFound => String::new(),
            Err(error) if error.kind() == ErrorKind::InvalidData => {
                warn(&format!("damaged cache {}: {error}", path.display()));
                String::new()
            }
            Err(error) => return Err(error),
        };
        // The process has one cache and keeps it to the end.
        let stored: &'static str = stored.leak();
        Ok(Self {
            path,
            stored,
            entries: stored
                .lines()
                .filter_map(|line| line.split_once(' '))
                .collect(),
            used: HashSet::new(),
            added: BTreeMap::new(),
        })
    }

    pub fn get(&mut self, key: &str) -> serde_json::Result<Option<Facts>> {
        let Some((&key, json)) = self.entries.get_key_value(key) else {
            return Ok(None);
        };
        let facts = serde_json::from_str(json)?;
        self.used.insert(key);
        Ok(Some(facts))
    }

    pub fn add(&mut self, key: String, facts: &Facts) -> serde_json::Result<()> {
        self.added.insert(key, serde_json::to_string(facts)?);
        Ok(())
    }

    /// Entries this run did not need go last and are the first to fall off.
    pub fn save(self) -> io::Result<()> {
        if self.added.is_empty() {
            return Ok(());
        }
        let (used, idle): (Vec<_>, Vec<_>) = self
            .stored
            .lines()
            .filter_map(|line| line.split_once(' '))
            .filter(|&(key, _)| !self.added.contains_key(key))
            .partition(|(key, _)| self.used.contains(key));
        let added = self.added.iter();
        let added = added.map(|(key, json)| (key.as_str(), json.as_str()));
        let mut text = String::new();
        for (key, json) in added.chain(used).chain(idle) {
            if text.len() + key.len() + json.len() + 2 > MAX_BYTES {
                break;
            }
            text.extend([key, " ", json, "\n"]);
        }
        // The rename keeps a concurrent run from reading half a file.
        let partial = self.path.with_extension(format!("{}.tmp", process::id()));
        let written = fs::write(&partial, text).and_then(|()| fs::rename(&partial, &self.path));
        if written.is_err() && partial.exists() {
            fs::remove_file(&partial)?;
        }
        written
    }
}
