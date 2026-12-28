use std::collections::HashMap;
use std::fs;
use std::panic;
use std::path::{Path, PathBuf};
use std::rc::Rc;

use crate::cache::{self, Cache, warn};
use crate::facts::Facts;

/// Includes link targets outside the lint scope.
pub struct Documents {
    root: PathBuf,
    cache: Option<Cache>,
    known: HashMap<String, Result<Rc<Facts>, String>>,
}

impl Documents {
    pub fn new(root: &Path, cache_dir: Option<&Path>) -> Self {
        let cache = cache_dir.and_then(|dir| {
            Cache::open(dir)
                .inspect_err(|error| warn(&format!("no cache: {error}")))
                .ok()
        });
        Self {
            root: root.to_owned(),
            cache,
            known: HashMap::new(),
        }
    }

    /// `path` is relative to the repository root.
    pub fn facts(&mut self, path: &str) -> Result<Rc<Facts>, String> {
        if let Some(known) = self.known.get(path) {
            return known.clone();
        }
        let facts = self.load(path).map(Rc::new);
        self.known.insert(path.to_owned(), facts.clone());
        facts
    }

    fn load(&mut self, path: &str) -> Result<Facts, String> {
        let bytes = fs::read(self.root.join(path)).map_err(|error| error.to_string())?;
        let Some(cache) = &mut self.cache else {
            return parse(&bytes);
        };
        let key = cache::key(&bytes);
        match cache.get(&key) {
            Ok(Some(facts)) => return Ok(facts),
            Ok(None) => {}
            Err(error) => warn(&format!("damaged cache entry for {path}: {error}")),
        }
        let facts = parse(&bytes)?;
        if let Err(error) = cache.add(key, &facts) {
            warn(&format!("{path} is not cached: {error}"));
        }
        Ok(facts)
    }

    pub fn save(self) {
        if let Some(Err(error)) = self.cache.map(Cache::save) {
            warn(&format!("cache not saved: {error}"));
        }
    }
}

// A parser panic must not discard findings from other files.
fn parse(bytes: &[u8]) -> Result<Facts, String> {
    match panic::catch_unwind(|| Facts::parse(bytes)) {
        Ok(facts) => facts.map_err(|error| error.to_string()),
        Err(_) => Err("the Markdown parser panicked".to_owned()),
    }
}
