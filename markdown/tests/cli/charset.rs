use super::{PRIVET, Repo, lint_text};

fn finding(line: usize, column: usize, detail: &str) -> String {
    format!(
        "a.md:{line}:{column} MD-CHARS/declared-chars Character outside declared repertoire [{detail}]"
    )
}

fn undeclared(line: usize, column: usize, c: char) -> String {
    let detail = format!(
        "U+{:X} ({c}) is not in the declared character set",
        u32::from(c)
    );
    finding(line, column, &detail)
}

#[test]
fn text_without_a_declaration_may_hold_anything() {
    let text = format!("# notes\n\n{PRIVET} \u{2014} \u{1f680}\n");
    assert_eq!(lint_text(&text), [""; 0]);
}

#[test]
fn every_undeclared_character_is_a_finding() {
    let text = format!("<!-- tackbox: chars=ascii -->\n\n{PRIVET} - \u{2014}\n");
    let mut expected: Vec<String> = PRIVET
        .chars()
        .enumerate()
        .map(|(index, c)| undeclared(3, index + 1, c))
        .collect();
    expected.push(undeclared(3, 10, '\u{2014}'));
    assert_eq!(lint_text(&text), expected);
}

#[test]
fn declared_sets_add_up() {
    let quoted = format!("{PRIVET} \u{2014} \u{ab}{PRIVET}\u{bb}");
    for (sets, body, rejected) in [
        ("ascii", "plain `code` - dash.", None),
        ("cyrillic", PRIVET, None),
        ("ascii,cyrillic", PRIVET, None),
        ("ascii, cyrillic", PRIVET, None),
        ("cyrillic,punct", quoted.as_str(), None),
        ("ascii,cyrillic", "x \u{2014}", Some((3, '\u{2014}'))),
        ("cyrillic,punct", "x \u{1f680}", Some((3, '\u{1f680}'))),
    ] {
        let text = format!("<!-- tackbox: chars={sets} -->\n\n{body}\n");
        let expected: Vec<String> = rejected
            .map(|(column, c)| undeclared(3, column, c))
            .into_iter()
            .collect();
        assert_eq!(lint_text(&text), expected, "{sets}: {body}");
    }
}

#[test]
fn columns_count_utf16_units() {
    let text = "<!-- tackbox: chars=ascii -->\n\nabc\u{1f680}x\u{e9}\n";
    assert_eq!(
        lint_text(text),
        [undeclared(3, 4, '\u{1f680}'), undeclared(3, 7, '\u{e9}')]
    );
}

#[test]
fn an_invalid_declaration_is_the_only_finding() {
    for (list, problem) in [
        ("xx", "unknown character set 'xx'"),
        ("cyrilic", "unknown character set 'cyrilic'"),
        ("", "empty character-set list"),
        ("cyrillic,", "empty character-set list"),
        ("cyrillic,cyrillic", "duplicate set 'cyrillic'"),
    ] {
        let text = format!("<!-- tackbox: chars={list} -->\n\n{PRIVET} \u{2014}\n");
        let detail = format!("tackbox chars marker: {problem}");
        assert_eq!(lint_text(&text), [finding(1, 1, &detail)], "{list}");
    }
}

#[test]
fn a_second_declaration_is_invalid() {
    let marker = "<!-- tackbox: chars=cyrillic -->";
    let detail = "duplicate tackbox chars marker (one marker per file)";
    assert_eq!(
        lint_text(&format!("{marker}\n{marker}\n\u{2014}\n")),
        [finding(2, 1, detail)]
    );
}

#[test]
fn a_declaration_stands_in_the_first_five_physical_lines() {
    let late = "tackbox chars marker must be within the first 5 lines";
    let marker = "<!-- tackbox: chars=ascii -->";
    let dash = '\u{2014}';
    for (before, expected) in [
        ("1\n2\n3\n4\n", undeclared(6, 1, dash)),
        ("1\n2\n3\n4\n5\n", finding(6, 1, late)),
        ("---\na: 1\n---\n\n", undeclared(6, 1, dash)),
        ("---\na: 1\nb: 2\nc: 3\n---\n", finding(6, 1, late)),
    ] {
        let text = format!("{before}{marker}\n{dash}\n");
        assert_eq!(lint_text(&text), [expected], "{before:?}");
    }
}

#[test]
fn the_whole_text_is_checked() {
    let dash = '\u{2014}';
    for (text, line, column) in [
        (
            "---\ntitle: a \u{2014}\n---\n<!-- tackbox: chars=ascii -->\n",
            2,
            10,
        ),
        (
            "<!-- tackbox: chars=ascii -->\n\n<!-- note \u{2014} -->\n",
            3,
            11,
        ),
        (
            "<!-- tackbox: chars=ascii -->\n\n```text\na \u{2014}\n```\n",
            4,
            3,
        ),
        (
            "<!-- tackbox: chars=ascii -->\r\n\r\na\r\n\u{2014}\r\n",
            4,
            1,
        ),
    ] {
        assert_eq!(
            lint_text(text),
            [undeclared(line, column, dash)],
            "{text:?}"
        );
    }
}

#[test]
fn only_a_real_html_comment_declares() {
    let marker = "<!-- tackbox: chars=ascii -->";
    for text in [
        format!("`{marker}` \u{2014}\n"),
        format!("```\n{marker}\n```\n\u{2014}\n"),
        format!("    {marker}\n\n\u{2014}\n"),
        format!("\\{marker} \u{2014}\n"),
        format!("---\na: \"{marker}\"\n---\n\u{2014}\n"),
    ] {
        assert_eq!(lint_text(&text), [""; 0], "{text:?}");
    }
    for text in [
        format!("text {marker} \u{2014}\n"),
        format!("\\\\{marker} \u{2014}\n"),
        "<!--\n  tackbox: chars=ascii\n-->\n\u{2014}\n".to_owned(),
    ] {
        assert_eq!(lint_text(&text).len(), 1, "{text:?}");
    }
}

#[test]
fn a_byte_order_mark_is_not_text_and_a_broken_byte_is() {
    let repo = Repo::new(&[]);
    repo.write(
        "a.md",
        b"\xef\xbb\xbf<!-- tackbox: chars=ascii -->\n\nbad \xff\n",
    );
    assert_eq!(
        repo.lint(&["F a.md"], &["a.md"]).findings(),
        [undeclared(3, 5, '\u{fffd}')]
    );
}
