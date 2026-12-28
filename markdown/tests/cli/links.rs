use super::{PRIVET, Repo};

fn broken(line: usize, column: usize, detail: &str) -> String {
    format!("a.md:{line}:{column} MD-LINK/link-integrity Broken relative link target [{detail}]")
}

fn lint(text: &str, targets: &[&str]) -> Vec<String> {
    Repo::new(&[("a.md", text)])
        .lint(targets, &["a.md"])
        .findings()
}

#[test]
fn the_inventory_decides_what_exists() {
    let missing = |target: &str| {
        vec![broken(
            1,
            1,
            &format!("link target does not exist: {target}"),
        )]
    };
    for (link, targets, expected) in [
        ("[x](b.md)", vec!["F b.md"], vec![]),
        ("[x](b.md)", vec!["F c.md"], missing("b.md")),
        ("![x](b.png)", vec!["F b.png"], vec![]),
        ("![x](b.png)", vec![], missing("b.png")),
        ("[x](sub)", vec!["F sub/b.md"], vec![]),
        ("[x](sub/)", vec!["L sub/b.md"], vec![]),
        ("[x](sub)", vec!["G sub/module"], vec![]),
        (
            "[x](sub)",
            vec!["F sub-b.md", "F subs/b.md"],
            missing("sub"),
        ),
        ("[x](.)", vec!["F a.md"], vec![]),
        ("[x](b.md#any)", vec!["L b.md"], vec![]),
        ("[x](mod/b.md#any)", vec!["G mod"], vec![]),
        ("[x](module/b.md)", vec!["G mod"], missing("module/b.md")),
        ("[x](./sub/../b.md)", vec!["F b.md"], vec![]),
        ("[x](b%20c.md)", vec!["F b c.md"], vec![]),
        ("[x](<b c.md>)", vec!["F b c.md"], vec![]),
        ("[x](b&amp;c\\(1\\).md)", vec!["F b&c(1).md"], vec![]),
        ("[x](b.md?plain=1)", vec!["F b.md"], vec![]),
        ("[x](B.md)", vec!["F b.md"], missing("B.md")),
    ] {
        assert_eq!(lint(link, &targets), expected, "{link} in {targets:?}");
    }
}

#[test]
fn a_file_on_disk_outside_the_inventory_is_missing() {
    let repo = Repo::new(&[("a.md", "[x](ignored.md)\n"), ("ignored.md", "# i\n")]);
    assert_eq!(
        repo.lint(&["F a.md"], &["a.md"]).findings(),
        [broken(1, 1, "link target does not exist: ignored.md")]
    );
}

#[test]
fn a_target_outside_the_root_is_a_finding() {
    for path in ["../b.md", "%2e%2e/b.md", "sub/../../b.md"] {
        let decoded = path.replace("%2e", ".");
        assert_eq!(
            lint(&format!("[x]({path})\n"), &["F b.md"]),
            [broken(
                1,
                1,
                &format!("link target escapes the repository root: {decoded}")
            )]
        );
    }
}

#[test]
fn other_schemes_and_absolute_paths_are_not_checked() {
    let text = "[t](tel:+123) [d](data:text/plain,hi) [h](http://example.com/x) [p](//host/x) \
                [r](/root.md) <https://example.com> <a@example.com> [[Wiki]]\n";
    assert_eq!(lint(text, &[]), [""; 0]);
}

#[test]
fn a_fragment_names_an_anchor_of_the_target() {
    let target = format!(
        "# Step 1: Go!\n\n# {PRIVET}\n\n# Dup\n\n# Dup\n\nSetext\n===\n\n\
         <a name=\"named\"></a>\n\n<div id=\"Marker\"></div>\n\n```\n# Code\n```\n"
    );
    let repo = Repo::new(&[("b.md", &target)]);
    let lower = PRIVET.to_lowercase();
    let encoded: String = lower.bytes().map(|byte| format!("%{byte:02X}")).collect();
    for fragment in [
        "step-1-go",
        &lower,
        &encoded,
        "dup",
        "dup-1",
        "setext",
        "named",
        "Marker",
        "top",
        "",
    ] {
        repo.write("a.md", format!("[x](b.md?v=1#{fragment})\n"));
        let findings = repo.lint(&["F b.md"], &["a.md"]).findings();
        assert_eq!(findings, [""; 0], "{fragment}");
    }
    for fragment in ["no-such", "dup-2", "Setext", "marker", "code", "L3"] {
        repo.write("a.md", format!("[x](b.md#{fragment})\n"));
        let detail = format!("link fragment not found in target: b.md#{fragment}");
        assert_eq!(
            repo.lint(&["F b.md"], &["a.md"]).findings(),
            [broken(1, 1, &detail)]
        );
    }
}

#[test]
fn findings_of_an_unchecked_target_stay_out_of_the_report() {
    let repo = Repo::new(&[
        ("a.md", "[x](b.md#b)\n"),
        ("b.md", "# B\n\n[empty]() [y](gone.md)\n"),
    ]);
    let run = repo.lint(&["F a.md", "F b.md"], &["a.md"]);
    assert_eq!(run.findings(), [""; 0]);
}

#[test]
fn a_finding_stands_where_the_target_is_used() {
    let text = "[full][r] ![image][r]\n\n[r][] and [r]\n\n[![alt](in.png)](out.md)\n\n\
                \u{1f680} [two\nlines](far.md)\n\n[r]: gone.md\n[unused]: nowhere.md\n";
    let missing =
        |line, column, path| broken(line, column, &format!("link target does not exist: {path}"));
    assert_eq!(
        lint(text, &[]),
        [
            missing(1, 1, "gone.md"),
            missing(1, 11, "gone.md"),
            missing(3, 1, "gone.md"),
            missing(3, 11, "gone.md"),
            missing(5, 1, "out.md"),
            missing(5, 2, "in.png"),
            missing(7, 4, "far.md"),
        ]
    );
}

#[test]
fn only_rendered_links_count() {
    let text = "---\nsee: \"[x](yaml.md)\"\n---\n\n<!-- [x](comment.md) -->\n\n`[x](code.md)`\n\n\
                ```\n[x](fence.md)\n```\n";
    assert_eq!(lint(text, &[]), [""; 0]);
}

#[test]
fn paths_resolve_against_the_directory_of_the_document() {
    let repo = Repo::new(&[("docs/a.md", "[x](b.md) [y](../b.md) [z](missing.md)\n")]);
    let findings = repo.lint(&["F docs/b.md", "F b.md"], &["docs/a.md"]);
    assert_eq!(
        findings.findings(),
        [
            "docs/a.md:1:24 MD-LINK/link-integrity Broken relative link target \
             [link target does not exist: docs/missing.md]"
        ]
    );
}
