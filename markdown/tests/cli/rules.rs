use super::{Repo, lint_text};

const REVERSED: &str = "(click)[http://example.com]";
const EMPTY: &str = "[text]()";
const NO_ANCHOR: &str = "[x](#no-such-heading)";
const UNDEFINED: &str = "[text][missing]";

fn rules(findings: &[String]) -> Vec<&str> {
    let names = findings.iter().map(|finding| finding.split(' ').nth(1));
    names.map(|name| name.expect("a rule name")).collect()
}

#[test]
fn each_link_rule_tells_a_defect_from_its_correct_form() {
    for (bad, rule, good) in [
        (
            REVERSED,
            "MD011/no-reversed-links",
            "[click](http://example.com)",
        ),
        (EMPTY, "MD042/no-empty-links", "[text](http://example.com)"),
        (NO_ANCHOR, "MD051/link-fragments", "[x](#heading)"),
        (UNDEFINED, "MD052/reference-links-images", "[text][ref]"),
    ] {
        let page = |link| format!("# Heading\n\n{link}\n\n[ref]: http://example.com\n");
        let findings = lint_text(&page(bad));
        assert_eq!(rules(&findings), [rule], "{findings:?}");
        assert!(findings[0].starts_with("a.md:3:1 "), "{findings:?}");
        assert_eq!(lint_text(&page(good)), [""; 0]);
    }
}

#[test]
fn every_use_of_an_undefined_label_is_a_finding() {
    let undefined = |line: usize, column: usize, label: &str| {
        format!(
            "a.md:{line}:{column} MD052/reference-links-images Reference '{label}' is not defined"
        )
    };
    let text = "[a][gone] ![b][gone] \u{1f680} [Gone][]\n\n## Example\n\n[`E`][std::E] [x][a, b]\n\n\
                | cell |\n|---|\n| [c][gone] |\n\n[two\nlines][gone]\n";
    assert_eq!(
        lint_text(text),
        [
            undefined(1, 1, "gone"),
            undefined(1, 11, "gone"),
            undefined(1, 25, "Gone"),
            undefined(5, 1, "std::E"),
            undefined(5, 15, "a, b"),
            undefined(9, 3, "gone"),
            undefined(11, 1, "gone"),
        ]
    );
}

#[test]
fn brackets_that_are_no_reference_pass() {
    // A lone `[text]` can be plain text, so without a definition it is not judged.
    for text in [
        "[plain] ![plain] [ ] [x]",
        "one[^1][^2]\n\n[^1]: a\n[^2]: b",
        "`[a][code]` <b title=\"[a][attribute]\">b</b> $a[b][c]$",
        "```\n[a][fence]\n```\n\n    [a][indented]",
        "<!-- [a][comment] -->\n\n<div>\n[a][html]\n</div>",
        "\\[a\\]\\[escaped\\]",
        "---\nk: \"[a][yaml]\"\n---\n",
        "[a][Known  Label] [known label][]\n\n[known label]: http://example.com",
    ] {
        assert_eq!(lint_text(&format!("{text}\n")), [""; 0], "{text:?}");
    }
}

#[test]
fn local_fragments_are_exact_but_top_and_line_links_pass() {
    let text = "# Heading\n\n[a](#top) [b](#L42) [c](#L2-L4) [d](#L2C3-L4C5)\n";
    assert_eq!(lint_text(text), [""; 0]);
    for fragment in ["Heading", "l42", "L12C2"] {
        let findings = lint_text(&format!("# Heading\n\n[x](#{fragment})\n"));
        assert_eq!(rules(&findings), ["MD051/link-fragments"], "{fragment}");
    }
}

#[test]
fn style_is_not_checked() {
    let long = "word ".repeat(40);
    assert_eq!(lint_text(&format!("{long}\n* a\n- b\n\n\n\n")), [""; 0]);
}

#[test]
fn neither_comments_nor_project_configuration_turn_a_rule_off() {
    let defects = format!("{REVERSED} {EMPTY} {NO_ANCHOR} {UNDEFINED} [y](gone.md) \u{2014}");
    let declared = "<!-- tackbox: chars=ascii -->";
    let plain = lint_text(&format!("{declared}\n\n\n\n{defects}\n"));
    assert_eq!(plain.len(), 6);

    for switch in [
        "<!-- rumdl-disable -->",
        "<!-- rumdl-disable-file -->",
        "<!-- rumdl-disable-next-line -->",
        "<!-- markdownlint-disable -->",
        "<!-- markdownlint-disable-file -->",
        "<!-- prettier-ignore -->",
    ] {
        let text = format!("{declared}\n\n{switch}\n\n{defects}\n");
        assert_eq!(lint_text(&text), plain, "{switch}");
    }

    let repo = Repo::new(&[
        ("a.md", &format!("{declared}\n\n\n\n{defects}\n")),
        (".markdownlint.json", r#"{"default": false}"#),
        (".rumdl.toml", "[global]\nexclude = [\"a.md\"]\n"),
    ]);
    assert_eq!(repo.lint(&["F a.md"], &["a.md"]).findings(), plain);
}
