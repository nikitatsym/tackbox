# Suppression markers, approvals, and excluded code

[When to use a marker](../README.md#exceptions)

## Markers

A marker is `<keyword>: <reason>` carried by the language's
ordinary comment token:

- Go, Java, JS/TS, [Rust](rules.md#rust): a `//` line comment. Block comments
  are never markers, except for [`dup-ok`](rules.md#duplication-dup001-dup002-dup003).
- Python, [shell](rules.md#shell), [PowerShell](rules.md#powershell): `#`.
- Svelte: inside `<script>` blocks the `//` form works as in JS/TS;
  the template adds two forms - a `//` comment inside a `{...}`
  expression (line-adjacent, as ever) and an HTML comment
  immediately above an element or a suppression directive (see
  [Svelte template markers](../js/README.md#svelte-template-markers)).

The keywords are `no-report`, `parse-skip`, `nil-return`, `test-skip`,
`check-skip` and `dup-ok`. A marker needs a reason of at least 10 characters
(D009). Placement depends on the rule. For example, Python's TBX001 points
to the `try`, but `# no-report: <reason>` goes inside the `except` block,
directly above its first statement.

For `test-skip` and `check-skip`, a reason may continue on adjacent
standalone comment lines. The marker line itself must meet the minimum
length and is the only line copied into the approval. A blank line or
intervening code ends the comment block.

A recognized skip or expected failure needs `test-skip` above the call, mark,
annotation or attribute. Keep the framework reason for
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
are checked in Python, Go, Java, Rust, JS, TS and Svelte. Shell and PowerShell
cover only ShellCheck's `disable` and the `SuppressMessage` attribute respectively.
Formatter switches are not suppressions. A directive can follow an explanation
(`# best effort  # noqa: BLE001`); some scanners recognize a keyword even in
prose. The checks recognize syntax, not whether the project runs the tool.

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

Every rule that honors the marker must have checked the file. A skipped or
failed check, SH001, PS000, other parse errors or a Go build constraint can
prevent a verdict. Fix any other findings from that engine first: the marker
may just be misplaced.

`dup-ok` requires a comparison of all eligible files, since the other copy
may be outside the lint scope. If jscpd skips any code (files over 1 MB,
non-UTF-8 files or `jscpd:ignore`), no `dup-ok` marker gets MARK001.
MARK001 skips `long-comment` and `//` markers in Svelte template expressions.

## Approval manifest

At the repository root, `.tackbox/approvals` holds one line per approved
occurrence: the file path, the chain of scopes and the exact marker text.

```text
py/app/svc.py#Handler.process: no-report: caller logs the failure
js/src/boot.ts#init.<h4f2a9c1e>: no-report: splash fallback, reported upstream
tools/gen.mjs: parse-skip: config validated upstream
```

The chain walks functions, classes, methods, PowerShell enums, Rust modules,
traits and `impl` blocks, or Markdown headings, joined by `.`; an entry with
no `#` sits at file scope. In Rust, `impl A` contributes `A` and
`impl Close for A` contributes `<A as Close>`, so `lib.rs#io.A.close` and
`lib.rs#io.<A as Close>.close` are distinct. Generic arguments stay in the
address, with whitespace removed from the type and trait names.
Anonymous scopes (lambdas, arrows, closures, IIFEs, PowerShell script blocks)
appear as 8-hex content hashes; Java overloads carry a parameter-type
signature; same-name siblings take an `@k` ordinal. Repeat the line for each
identical occurrence.

Every marker needs a covering entry and every entry a live marker; an entry
without one is an orphan. `tackbox lint` reports both under an
`approvals (whole tree):` header. To adopt tackbox in a repo that already
carries markers, generate the lines with [`tackbox approvals --draft`](cli.md#approvals)
and review them one by one with the owner before committing.

Only markers in lintable files count (D012). A Go `testdata/` file, a
`.java.txt` fixture or a `.sh` file for an [unknown interpreter](rules.md#shell)
needs no entry. The `.tackbox/reporters` gate is unconditional.

Update the entry when a marker's text, scope or count changes. The
[agent hook](agent-hook.md#session-and-gates) asks before adding lines, not
removing them. In Oh My Pi an agent can ask for
[one marker](agent-hook.md#asking-for-one-marker). The whole-tree check
establishes that markers and entries agree, not that the owner approved them.

Each inconsistency gets one line, never a manifest entry to copy. When known,
`tackbox lint` names the suppressed finding or [unused marker](#unused-markers-mark001).
`tackbox approvals` runs no lint engines. Suppressed findings do not affect
ordinary lint output, exit status or the Code Quality report.

## Generated and vendored code

Regenerating a file can erase a marker. To exclude generated or vendored
files, set `linguist-generated`, `gitlab-generated` or `linguist-vendored`
in `.gitattributes`, as you would for GitHub or GitLab:

```text
gen/**       linguist-generated
vendor/**    linguist-vendored
gen/keep.go  linguist-generated=false
```

Use `dir/**`, not `dir/`: a trailing slash does not match a directory tree in
`.gitattributes`. Only `set` or `true` from `git check-attr` excludes a file.
Here `gen/keep.go` stays in scope. `-attr` and `!attr` also leave a file in.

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
