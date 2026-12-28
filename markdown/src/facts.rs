//! Cached facts must depend only on document bytes, not on paths or other files.

use std::collections::BTreeSet;

use percent_encoding::percent_decode_str;
use pulldown_cmark::LinkType;
use rumdl_lib::config::MarkdownFlavor;
use rumdl_lib::lint_context::LintContext;
use rumdl_lib::rule::{LintError, Rule};
use rumdl_lib::rules::md051_link_fragments::MD051Config;
use rumdl_lib::rules::{MD011NoReversedLinks, MD042NoEmptyLinks, MD051LinkFragments};
use rumdl_lib::workspace_index::FileIndex;
use serde::{Deserialize, Serialize};

use crate::charset;

/// `#top` and GitHub's line links, which name no heading.
const BUILT_IN_FRAGMENTS: &str = r"^(top|L\d+|L\d+(C\d+)?-L\d+(C\d+)?)$";

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub enum Check {
    ReversedLink,
    EmptyLink,
    LocalFragment,
    Reference,
    Chars,
    Link,
}

impl Check {
    pub fn names(self) -> (&'static str, &'static str) {
        match self {
            Self::ReversedLink => ("MD011", "no-reversed-links"),
            Self::EmptyLink => ("MD042", "no-empty-links"),
            Self::LocalFragment => ("MD051", "link-fragments"),
            Self::Reference => ("MD052", "reference-links-images"),
            Self::Chars => ("MD-CHARS", "declared-chars"),
            Self::Link => ("MD-LINK", "link-integrity"),
        }
    }
}

#[derive(Clone, Serialize, Deserialize)]
pub struct Finding {
    pub line: usize,
    pub column: usize,
    pub check: Check,
    pub message: String,
}

/// Positions refer to the use, not the definition, of a reference link or image.
#[derive(Serialize, Deserialize)]
pub struct Link {
    pub line: usize,
    pub column: usize,
    pub path: String,
    pub fragment: Option<String>,
}

#[derive(Serialize, Deserialize)]
pub struct Facts {
    pub findings: Vec<Finding>,
    pub links: Vec<Link>,
    pub anchors: BTreeSet<String>,
}

impl Facts {
    pub fn parse(bytes: &[u8]) -> Result<Self, LintError> {
        let decoded = String::from_utf8_lossy(bytes);
        let text = decoded.strip_prefix('\u{feff}').unwrap_or(&decoded);
        let ctx = LintContext::new(text, MarkdownFlavor::Standard, None);
        let lines: Vec<&str> = text.split('\n').collect();
        let local_fragments = MD051LinkFragments::from_config_struct(MD051Config {
            ignore_case: false,
            ignored_pattern: Some(BUILT_IN_FRAGMENTS.to_owned()),
            ..MD051Config::default()
        });

        let mut findings = charset::check(&ctx, text, &lines);
        findings.extend(undefined_references(&ctx, &lines));
        // Rule::check ignores in-file switches; rumdl's own runner obeys them.
        let rules: [(Check, &dyn Rule); 3] = [
            (Check::ReversedLink, &MD011NoReversedLinks),
            (Check::EmptyLink, &MD042NoEmptyLinks::new()),
            (Check::LocalFragment, &local_fragments),
        ];
        for (check, rule) in rules {
            findings.extend(rule.check(&ctx)?.into_iter().map(|warning| Finding {
                line: warning.line,
                column: utf16_column(&lines, warning.line, warning.column - 1),
                check,
                message: warning.message,
            }));
        }

        let mut index = FileIndex::new();
        local_fragments.contribute_to_index(&ctx, &mut index);
        Ok(Self {
            findings,
            links: links(&ctx, &lines),
            anchors: index.anchor_names(false).map(str::to_owned).collect(),
        })
    }
}

/// Editors count columns in UTF-16 units, rumdl in characters.
fn utf16_column(lines: &[&str], line: usize, chars_before: usize) -> usize {
    let before = lines[line - 1].chars().take(chars_before);
    1 + before.map(char::len_utf16).sum::<usize>()
}

// rumdl's MD052 skips entire sections such as Example and labels that look like code.
fn undefined_references(ctx: &LintContext, lines: &[&str]) -> Vec<Finding> {
    ctx.broken_links()
        .iter()
        .filter(|broken| matches!(broken.link_type, LinkType::Reference | LinkType::Collapsed))
        .map(|broken| {
            let (line, column) = ctx.offset_to_line_col(broken.span.start);
            Finding {
                line,
                column: utf16_column(lines, line, column - 1),
                check: Check::Reference,
                message: format!("Reference '{}' is not defined", broken.reference),
            }
        })
        .collect()
}

fn links(ctx: &LintContext, lines: &[&str]) -> Vec<Link> {
    let links = ctx.links().iter();
    let links = links.map(|link| (link.line, link.start_col, link.link_type, &link.url));
    let images = ctx.images().iter();
    let images = images.map(|image| (image.line, image.start_col, image.link_type, &image.url));
    links
        .chain(images)
        .filter(|&(line, _, _, _)| line > ctx.front_matter_end_line())
        // rumdl also lists e-mail autolinks and `[[wiki links]]`, which name no path.
        .filter(|(_, _, kind, _)| {
            matches!(
                kind,
                LinkType::Inline | LinkType::Reference | LinkType::Collapsed | LinkType::Shortcut
            )
        })
        .filter_map(|(line, chars_before, _, url)| {
            let (path, fragment) = destination(url)?;
            Some(Link {
                line,
                column: utf16_column(lines, line, chars_before),
                path,
                fragment,
            })
        })
        .collect()
}

/// The decoded path and fragment, or `None` when the URL names no relative path.
fn destination(url: &str) -> Option<(String, Option<String>)> {
    if url.starts_with('/') || has_scheme(url) {
        return None;
    }
    let (before, fragment) = match url.split_once('#') {
        Some((before, fragment)) => (before, Some(fragment)),
        None => (url, None),
    };
    let path = before.split_once('?').map_or(before, |(path, _)| path);
    if path.is_empty() {
        return None;
    }
    let decode = |text: &str| percent_decode_str(text).decode_utf8_lossy().into_owned();
    let fragment = fragment.filter(|fragment| !fragment.is_empty());
    Some((decode(path), fragment.map(decode)))
}

fn has_scheme(url: &str) -> bool {
    url.split_once(':').is_some_and(|(scheme, _)| {
        scheme.starts_with(|c: char| c.is_ascii_alphabetic())
            && scheme
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '.' | '-'))
    })
}
