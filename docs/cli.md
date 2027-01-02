# tackbox commands

Run these commands at the root of a Git checkout. Here `tackbox` stands for
`uvx tackbox@latest`. See [requirements](../README.md#requirements).

## Lint

```sh
uvx tackbox@latest lint .
uvx tackbox@latest lint src --changed
uvx tackbox@latest lint . --since origin/main
```

`tackbox lint [path]` checks tracked files and untracked files that Git does
not ignore. Give a file or directory relative to the repository root, not a
glob. The default is `.`. Git attributes can [exclude generated and vendored
files](suppression.md#generated-and-vendored-code).

- `--changed` selects files that differ from HEAD, including staged, unstaged
  and untracked files. The second example selects only those under `src/`.
- `--since <ref>` adds the files in `<ref>...HEAD` to that selection. The
  third example covers changes since the branch split from `origin/main`,
  plus local edits. Both options need a commit; `--since` also needs the ref
  and the history to find the merge base.
- `--no-cache` neither reads nor writes cached lint results.

For each selected Go file, `erclint` checks the whole package. Even with
`--changed`, it can report a finding in a file you did not edit.

The [approval check](#approvals) covers the whole tree. A marker without an
approval or an approval without a marker can fail lint outside the selected files.

### Exit codes

- `0`: clean.
- `1`: findings (including inconsistent approvals) or an analyzer failure.
- `2`: no matching files, an unusable `--changed` or `--since`, a setup
  error or a failed check.

The highest status wins, including engine statuses such as `137` for a killed
engine. Read the output even on `1`: findings do not mean every check ran.
If an engine, a Go module or an individual Python, Rust, shell, PowerShell or
Markdown file fails, lint still reports results from the others. If the reader
closes the pipe while lint is writing (`lint | head`), lint exits `141`.

## Pre-commit and CI

Run `uvx tackbox@latest lint .` alongside your project's own linters. If
`dev.py check` runs lint and tests, have it fail on any nonzero status and
call it from both CI and the [pre-commit](https://pre-commit.com/) framework.
For example, in `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: local
    hooks:
      - id: dev-check
        name: dev.py check
        entry: python3
        args: [dev.py, check]
        language: system
        pass_filenames: false
        always_run: true
```

For GitLab Code Quality, `--codequality <path>` also writes findings as a
CodeClimate JSON array. It leaves console output and status unchanged. Each
failed engine scope adds a `tackbox-engine-error` issue of `critical` severity.

```yaml
lint:
  script: uvx tackbox@latest lint . --codequality gl-code-quality.json
  artifacts:
    reports:
      codequality: gl-code-quality.json
```

## Approvals

`tackbox approvals` checks [the manifest](suppression.md#approval-manifest)
against the whole tree without running the lint engines. It checks that the
entries match, not that the owner approved them.

- `0`: consistent.
- `2`: uncovered markers, orphaned entries or files that cannot be resolved.
- `1`: the check could not run.

`tackbox approvals --draft` prints missing lines on stdout for review and
lists orphaned entries on stderr. It neither approves nor edits the manifest.
A complete draft exits `0` even with orphans. Unresolvable files leave the
draft incomplete (`2`); a failure to run exits `1`.

## Audit exceptions

`tackbox escapes [--since <rev>] [--context N]` lists marker text, reporter
declarations, notify and quiet calls, and attribute exclusions as
[JSON](escapes.md). `--since` compares entries with the tree at `<rev>`;
it needs Git 2.40+. The inventory exits `0` even with entries, `1` on failure
(for example, a bad revision or unreadable attributes).

## Check the installation

- `tackbox doctor` checks the installation and shows where engines came from.
  It can download or build missing engines. `0` means all checks passed,
  `1` means a check failed.
- `tackbox fetch` prepares every pinned engine for this platform, including
  the pinned Node.js build where available. Use it before copying the
  [store to an offline machine](distribution.md#offline). `0` means all
  engines are present, `1` means a failure.

## Agent commands

The [agent adapters](../README.md#agent-hook) run `tackbox hook` for Claude
Code or `tackbox hook-protocol` for other hosts. See the
[hook exit codes](agent-hook.md#exit-codes): a successful command can still
return a decision that blocks the edit.
