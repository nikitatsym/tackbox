# Cross-language rules

The per-language rule references are [Go](../go/README.md),
[Java](../java/README.md), [Python](../py/README.md), [Rust](#rust), and
[JS / TS / Svelte](../js/README.md#rules).

## Core policy

Every language applies the same model; [Go](../go/README.md#rules) shows it
rule by rule with examples.

- Every failure path (a Go err-branch, a `catch` / `except`) must propagate,
  capture, or carry an explicit `no-report: <reason>` marker.
- A parse failure that falls back to a default needs `parse-skip: <reason>`
  unless the error is handled. In Go (ERC002), capturing or propagating the
  error counts for parsers that return one; a nil result such as
  `net.ParseIP`'s needs a capture on the nil branch
  ([Go reference](../go/README.md#rules)). In JS / TS
  ([`no-parse-fallback`](../js/README.md#rules)) only propagating counts, so
  reporting and then returning a default is a finding.
- A terminal exit must be preceded by a capture or carry `no-report` (Go,
  Java); JS and Python flag an exit inside a catch.
- A bare nil return (Go) must carry `nil-return: <reason>` or use a
  `(val, ok)` / `(val, err)` result.
- A single failure path may not both capture and propagate (Go, Java, JS).
- The dedupKey must be a well-formed literal; in Go, capture-call
  arguments must additionally not carry raw user input (a
  `*http.Request` field).
- A `notify` (user lane only, no capture) may terminate a failure path
  only when it is narrowed: a narrow catch type (Java/Python) or an
  additional condition inside the branch (Go/JS). An unconditional
  notify in a broad catch routes every failure to a toast and blinds
  telemetry - a finding. A single path may not both capture and notify
  (error/warn already reach the user, so the pair double-shows). A
  `notify` is validated like a capture: static-literal msg, well-formed
  literal dedupKey.
- A skip, conditional skip or expected failure needs an approved
  [`test-skip` marker](suppression.md#markers). A reason in the call or
  annotation does not count. Focused tests (`it.only`, `fit`) are an
  unconditional error.
- An inline check suppression needs an approved
  [`check-skip` marker](suppression.md#inline-directives), including a
  directive at the end of a line of code.

## Rust

Rust checks read `.rs` syntax without building the crate or running Cargo.

- **RS001** flags a discarded `.ok()` statement (`save().ok();` or
  `let _ = save().ok();`), a direct `std::fs` function call discarded as a
  statement or with `let _` (including `fs::` with a visible standard module
  import), and a discard explicitly typed `Result<...>`. Returning `.ok()` as
  the value of a block or using the `Option` is not a discard. A plain
  `let _ = save();` could discard anything, so it is not checked.
- **RS002** flags an empty `if let Err(...)` body or an unguarded `Err(...)`
  match arm returning `{}` or `()`. Comments alone do not count as handling.
  The checks cover `_`, `..`, and simple variable bindings, not specific
  error variants or the behavior of nonempty handlers.
- **RS003** flags `#[ignore]` and `#[ignore = "..."]`, including inside
  nested `cfg_attr`. Put the marker above the outer attribute. A `cfg`
  predicate alone is not a test skip.
- **RS004** flags `.parse().unwrap_or(...)` and `.parse().unwrap_or_default()`,
  including explicit type arguments or an intervening `.ok()`. Invalid input
  silently becomes a valid value. Handle the error or propagate it with `?`.
- **RS005** flags `.filter_map(Result::ok)`, `.filter_map(|x| x.ok())` and
  `.flat_map(Result::into_iter)`. Each error silently removes an item.
  Handle each result or use `collect::<Result<Vec<_>, _>>()?` to fail on error.
- **RS006** flags `allow`, `expect` and `coverage(off)` attributes, including
  crate-level `#![...]` and nested `cfg_attr` forms, and scanner ignores.
  Put `// check-skip: <reason>` above the outer attribute or directive.

For an intentional exception, put `// no-report: <reason>` (RS001, RS002,
RS005), `// test-skip: <reason>` (RS003) or `// parse-skip: <reason>` (RS004)
in the standalone line comment block immediately above the reported line
and [approve the marker](suppression.md).
These checks do not resolve types, expand macros, or recognize reporters.

## Duplication (DUP001, DUP002, DUP003)

Duplication is checked across Go, Python, Java, Rust, and the JS family (`.js`,
`.jsx`, `.mjs`, `.cjs`, `.ts`, `.tsx`, `.mts`, `.cts`, `.svelte`); Markdown is excluded,
since prose repetition is not a defect.

- **DUP001** flags a duplicated block - a clone of at least 50 tokens
  that spans at least 5 lines; its first and last lines may match only
  in part. Only one side of the pair is held to the 5 lines: the other
  may hold the same tokens on fewer. Both ends are reported, each a
  finding at its own site, naming the counterpart block and the token
  count.
- **DUP002** flags a native `jscpd:ignore` marker. That channel would
  bypass the gated suppression below, so its presence alone is a
  finding; remove it.
- **DUP003** flags a `dup-ok` marker that became unnecessary because
  its callable-header clone is filtered automatically. Remove the
  marker and its matching approval together. For other unused `dup-ok`
  markers, see [MARK001](suppression.md#unused-markers-mark001).

A pair repeated wholly inside two callable headers is filtered
automatically when both complete clone endpoints fit reliable syntax
boundaries ([D019](../rules/DECISIONS.md#d019---callable-header-duplicate-pairs-are-filtered-structurally-2026-07-25)).

Suppress one clone with a standalone `// dup-ok: <reason>` comment
directly above the block - a `#` or a single-line `/* ... */` comment
works per language. The reason must be at least 10 characters (D009),
and a trailing comment after code does not count. `dup-ok` above one
end drops only that end; above both ends it drops the whole clone.
Use it only for justified clones that survive automatic header
filtering. A matching approval confirms that a marker is authorized;
it does not make a redundant marker valid, so DUP003 remains until
both source marker and approval are removed.

## Reporter recognition

Capture helpers are recognized by origin, not by name - tier-1; see
[Go](../go/README.md#capture-and-propagation),
[JS / TS / Svelte](../js/README.md#reporter-recognition),
[Java](../java/README.md#capture-recognition), and
[Python](../py/README.md#capture-recognition).
The same languages also honor a function declared in a repo-root
`.tackbox/reporters` file (`file#function: reason`) - tier-2. A
declaration names a report sink - it is not an exclude: it disables no
rule, and a declared call is honored only when the caught error flows
into its arguments. Even with cached results, lint requires all declared
files to exist. It checks symbols only for the selected languages.

A `[usage]` declaration (`file#function [usage]: reason`) names the
opposite lane: a deliberate user-facing diagnostic exit, e.g. a CLI
`usage()` helper. It is never a capture. Its calls are clean outside
err-branches (nothing failed - no marker needed) and a finding inside
one (wrong sink for a failure path), regardless of arguments. Only
erclint (ERC003) consumes usage sinks, so a `[usage]` declaration on a
non-Go file is rejected - a dead line would be silent.
