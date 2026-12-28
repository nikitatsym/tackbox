use pulldown_cmark::{Event, Parser};
use rumdl_lib::lint_context::LintContext;
use rumdl_lib::utils::parser_options::rumdl_parser_options_for;

use crate::facts::{Check, Finding};

const LAST_DECLARATION_LINE: usize = 5;

type Set = fn(char) -> bool;

/// Sets add to ASCII, which is always allowed.
fn set(name: &str) -> Option<Set> {
    match name {
        "ascii" => Some(|_| false),
        "cyrillic" => Some(|c| matches!(c, '\u{400}'..='\u{4ff}')),
        // En and em dash, guillemets, ellipsis, curly and low quotes, NBSP.
        "punct" => Some(|c| {
            matches!(
                c,
                '\u{2013}'
                    | '\u{2014}'
                    | '\u{ab}'
                    | '\u{bb}'
                    | '\u{2026}'
                    | '\u{2018}'
                    | '\u{2019}'
                    | '\u{201a}'
                    | '\u{201c}'
                    | '\u{201d}'
                    | '\u{201e}'
                    | '\u{a0}'
            )
        }),
        _ => None,
    }
}

struct Declaration<'a> {
    line: usize,
    column: usize,
    list: &'a str,
}

pub fn check(ctx: &LintContext, text: &str, lines: &[&str]) -> Vec<Finding> {
    let declarations = declarations(ctx, text);
    let Some((first, repeated)) = declarations.split_first() else {
        return Vec::new();
    };
    let invalid = |declaration: &Declaration, detail: &str| {
        finding(declaration.line, declaration.column, detail)
    };
    if !repeated.is_empty() {
        let detail = "duplicate tackbox chars marker (one marker per file)";
        return repeated.iter().map(|it| invalid(it, detail)).collect();
    }
    match allowed_sets(first) {
        Ok(sets) => undeclared(lines, &sets),
        Err(detail) => vec![invalid(first, &detail)],
    }
}

fn finding(line: usize, column: usize, detail: &str) -> Finding {
    Finding {
        line,
        column,
        check: Check::Chars,
        message: format!("Character outside declared repertoire [{detail}]"),
    }
}

fn allowed_sets(declaration: &Declaration) -> Result<Vec<Set>, String> {
    if declaration.line > LAST_DECLARATION_LINE {
        return Err(format!(
            "tackbox chars marker must be within the first {LAST_DECLARATION_LINE} lines"
        ));
    }
    let names: Vec<&str> = declaration.list.split(',').map(str::trim).collect();
    if names.contains(&"") {
        return Err("tackbox chars marker: empty character-set list".to_owned());
    }
    let mut sets = Vec::with_capacity(names.len());
    for (index, name) in names.iter().enumerate() {
        if names[..index].contains(name) {
            return Err(format!("tackbox chars marker: duplicate set '{name}'"));
        }
        let unknown = || format!("tackbox chars marker: unknown character set '{name}'");
        sets.push(set(name).ok_or_else(unknown)?);
    }
    Ok(sets)
}

fn undeclared(lines: &[&str], sets: &[Set]) -> Vec<Finding> {
    let mut findings = Vec::new();
    for (index, line) in lines.iter().enumerate().filter(|(_, it)| !it.is_ascii()) {
        let mut column = 1;
        for c in line.chars() {
            if !c.is_ascii() && !sets.iter().any(|allows| allows(c)) {
                let detail = format!(
                    "U+{:X} ({c}) is not in the declared character set",
                    u32::from(c)
                );
                findings.push(finding(index + 1, column, &detail));
            }
            column += c.len_utf16();
        }
    }
    findings
}

fn declarations<'a>(ctx: &LintContext, text: &'a str) -> Vec<Declaration<'a>> {
    let mut found: Vec<(usize, &str)> = ctx
        .html_comment_ranges()
        .iter()
        .filter_map(|range| Some((range.start, declared_list(&text[range.start..range.end])?)))
        .collect();
    if found.is_empty() {
        return Vec::new();
    }
    // rumdl also lists `\<!-- -->`; only the parser knows it is plain text.
    let body = ctx
        .line_start_byte(ctx.front_matter_end_line() + 1)
        .unwrap_or(text.len());
    let html: Vec<_> = Parser::new_ext(&text[body..], rumdl_parser_options_for(&text[body..]))
        .into_offset_iter()
        .filter(|(event, _)| matches!(event, Event::Html(_) | Event::InlineHtml(_)))
        .map(|(_, range)| body + range.start..body + range.end)
        .collect();
    found.retain(|(start, _)| html.iter().any(|range| range.contains(start)));
    found
        .into_iter()
        .map(|(start, list)| {
            let before = &text[..start];
            let line_start = before.rfind('\n').map_or(0, |newline| newline + 1);
            Declaration {
                line: before.matches('\n').count() + 1,
                column: before[line_start..].encode_utf16().count() + 1,
                list,
            }
        })
        .collect()
}

fn declared_list(comment: &str) -> Option<&str> {
    let inner = comment.strip_prefix("<!--")?.strip_suffix("-->")?.trim();
    let setting = inner.strip_prefix("tackbox:")?.trim_start();
    setting.strip_prefix("chars=")
}
