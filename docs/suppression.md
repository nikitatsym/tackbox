# Suppression markers, approvals, and excluded code

The README's [Exceptions](../README.md#exceptions) section is the overview;
this file holds the details.

## Markers

A marker is `<keyword>: <reason>` carried by the language's
ordinary comment token:

- Go, Java, JS/TS, [Rust](rules.md#rust): a `//` line comment. Block comments
  are never markers, except for [`dup-ok`](rules.md#duplication-dup001-dup002-dup003).
- Python: a `#` comment.
- Svelte: inside `<script>` blocks the `//` form works as in JS/TS;
  the template adds two forms - a `//` comment inside a `{...}`
  expression (line-adjacent, as ever) and an HTML comment
  immediately above an element or a suppression directive (see
  [Svelte template markers](../js/README.md#svelte-template-markers)).

The keywords that suppress a finding are `no-report`, `parse-skip`,
`nil-return`, `test-skip`, `check-skip`, and `dup-ok`. Placement per rule (above the `try`,
standalone above the block, directly above the statement) is each rule's own
contract. A marker suppresses only with a reason of at least 10 characters
(D009).

For `test-skip` and `check-skip`, a reason may continue on adjacent
standalone comment lines. The marker line itself must meet the minimum
length and is the only line copied into the approval. A blank line or
intervening code ends the comment block.

A skip or expected failure needs `test-skip` above the call, mark,
annotation or attribute in every language. Keep the framework reason for
people reading the test output; it cannot replace the marker or its approval.
For example, in `test_device.py`:

```python
def test_device():
    if not device_available():
        # test-skip: needs a physical USB device
        pytest.skip("no device")
```

The approval line is `test_device.py#test_device: test-skip: needs a physical USB device`.

### Inline directives

`check-skip` covers one directive, not a block of directives. Put the marker
in a standalone comment immediately above the line where the directive
starts, even if the directive trails code. A reason in the directive does
not replace the marker. In a Svelte template use an HTML comment above the
directive. A file-wide disable needs the same approval as a one-line disable.

```python
# check-skip: exercise rejection of invalid input
validate(42)  # type: ignore[arg-type]
```

```go
// check-skip: external driver calls this entry point
func entry() {} //nolint:unused
```

```java
// check-skip: the library exposes only a raw class token
@SuppressWarnings("unchecked")
```

```rust
// check-skip: the plugin loader finds this symbol by name
#[cfg_attr(test, allow(dead_code))]
```

For a negative type test:

```ts
// check-skip: the API must reject file paths
// @ts-expect-error a byte array is required
createSchema('file')
```

At file scope in `tests/schema.ts` the approval line is
`tests/schema.ts: check-skip: the API must reject file paths`. Approval
excuses the directive; it does not switch inline configuration back on.
In particular, ESLint ignores `eslint-disable` for **all** rules in a run
with `noInlineConfig: true`, including the project's own rules. A separate
run follows that tool's configuration. See [direct ESLint integration](../js/README.md#direct-eslint-integration).

The [language references](rules.md) list the recognized forms. Scanner
ignores (`nosem`, `nosemgrep`, `noopengrep`, `ast-grep-ignore`, `NOSONAR`)
are checked in Python, Go, Java, Rust, JS, TS and Svelte. Formatter switches
are not suppressions. A directive can still work after an explanation in
one comment, for example `# best effort  # noqa: BLE001`. Some scanners
recognize a keyword anywhere in the comment, even in prose. The checks
recognize syntax, not whether the project actually runs the tool.

### Marker inventory

The approvals check inventories every comment that contains one of those
keywords, or `long-comment`, followed by a colon - anywhere in the comment,
whatever the reason length - so each needs a manifest line even where it
suppresses nothing. Svelte template expressions are matched as text.
`long-comment` suppresses no rule. `tackbox escapes` matches the same keywords
in raw source instead ([escapes](escapes.md)).

### Unused markers (MARK001)

`tackbox lint` and the post-edit hook flag markers that suppress no finding.
Remove the marker and its approval together. For an unapproved marker,
the approval diagnostic replaces MARK001.

Every rule that honors the marker must have checked the file. A failed or
skipped check, a parse error or a Go build constraint can prevent a verdict.
If the same engine still reports a finding in the file, fix it first: the
marker may just be misplaced.

`dup-ok` requires a comparison of all eligible files, since the other copy
may be outside the lint scope. If jscpd skips any code (files over 1 MB,
non-UTF-8 files or `jscpd:ignore`), no `dup-ok` marker gets MARK001.
MARK001 skips `long-comment` and `//` markers in Svelte template expressions.

## Approval manifest

The format and example are in the [README](../README.md#approval-manifest);
`--draft` and the exit codes are under [Commands](../README.md#commands).

The chain walks functions, classes, methods, Rust modules, traits and
`impl` blocks, or Markdown headings, joined by `.`; an entry with no `#`
sits at file scope. In Rust, `impl A` contributes `A` and `impl Close for A`
contributes `<A as Close>`, so `lib.rs#io.A.close` and
`lib.rs#io.<A as Close>.close` are distinct. Generic arguments stay in the
address, with whitespace removed from the type and trait names.
Anonymous scopes (lambdas, arrows, closures, IIFEs) appear as 8-hex content hashes; Java
overloads carry a parameter-type signature; same-name siblings take
an `@k` ordinal. Repeat the line for each identical occurrence.

Every marker needs a covering entry and every entry a live marker; an entry
without one is an orphan. `tackbox lint` reports both under an
`approvals (whole tree):` header. To adopt tackbox in a repo that already
carries markers, generate the lines with `tackbox approvals --draft`, review
them line by line, and commit.

Only markers in files an engine would lint participate in the check
(D012): a marker in a Go `testdata/` path or a non-lintable fixture
extension (a `.java.txt`) is dead text - no entry needed, no
question - while the `.tackbox/reporters` gate stays unconditional.

Removing a manifest line is free; a marker whose text, scope, or count
changes needs its entry updated. In an agent session the file tools change
the manifest only through its full new text, and the owner approves each line
it adds. A shell or eval call that names the manifest is refused unless it
only reads it, a guardrail on literal names
([agent hook](agent-hook.md#session-and-gates)). A write that does not name it
still reaches the tree, where the whole-tree check establishes that markers and
entries agree, not that the owner approved them.

Approval messages show the suppressed rule's text or identify an
[unused marker](#unused-markers-mark001) when possible. Otherwise check the
marker yourself: `tackbox approvals` alone runs no engines.
Each inconsistency takes one line; no message supplies
an approval entry to copy. Suppressed findings stay out of ordinary lint
output, its exit status, and codequality.

## Generated and vendored code

Findings in generated or vendored files are not fixable in the file (they
belong in the generator), and a marker cannot survive regeneration, so tackbox
reads the host's own attributes from `.gitattributes` the way GitHub and
GitLab do, with no exclude surface of its own.

A file is excluded when `git check-attr` reports one of the three attributes
as set. For the [README example](../README.md#generated-and-vendored-code),
`gen/**` excludes everything under `gen/`; `vendor/**` the same for
vendored. `=false` re-includes a single file inside an excluded tree
(`gen/keep.go` is linted normally); `-attr` and `!attr` also leave a file in.
Only `set` / `=true` excludes.

The exclusion covers everything: per-file engines, the erclint Go
package run (a mixed package's excluded file is compiled but its
findings drop; a compile break still fails loudly), duplication, the
CodeClimate report, and the marker inventory - an excluded file's
markers are dead, so a manifest entry addressing one orphans. A lint
run whose scope touches excluded files prints one summary line counting
the excluded files in that scope (absent at zero):

```text
excluded by attributes: 12 files in scope (tackbox escapes lists all)
```

Hosts collapse excluded-file diffs, so reviewers must expand them. Agent
sessions: [agent hook](agent-hook.md#session-and-gates).

`tackbox doctor` adds an informational `attributes` section (never a
check, no exit-code effect) naming local conditions that can make a
run diverge from a clean CI clone - an `info/attributes` or an
untracked/index-hidden `.gitattributes` carrier mentioning the
attributes, or a neutralized attribute source override.
