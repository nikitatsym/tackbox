# tackbox

[![publish](https://github.com/nikitatsym/tackbox/actions/workflows/publish.yml/badge.svg)](https://github.com/nikitatsym/tackbox/actions/workflows/publish.yml)
[![verify-release](https://github.com/nikitatsym/tackbox/actions/workflows/verify-release.yml/badge.svg)](https://github.com/nikitatsym/tackbox/actions/workflows/verify-release.yml)
[![pypi](https://raw.githubusercontent.com/nikitatsym/tackbox/badges/pypi.svg)](https://pypi.org/project/tackbox/)

**Every failure must report, propagate, or explain itself.**

tackbox is a linter for developers and coding agents. It flags local patterns
that hide failures. It does not check whole programs or act as a security
boundary. With [uv](https://docs.astral.sh/uv/) installed, run this at the
root of a Git checkout:

```sh
uvx tackbox@latest lint .
```

Did nobody sign up, or did the mailer lose permission to read the mailing list?
In `recipients.py`, this function returns `[]` either way:

```python
def read_recipients(path):
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
```

`tackbox lint` flags the `try` on line 2: `TBX001 python-swallowed-exception`.
Remove the handler. An empty file still gives `[]`, but a `PermissionError`
now reaches the caller:

```python
def read_recipients(path):
    return path.read_text(encoding="utf-8").splitlines()
```

## Requirements

`uvx` comes with uv. Git must be on `PATH`. Go files need a Go toolchain;
Java files need a Java 17+ runtime. tackbox downloads missing engines on
first use. `@latest` picks up new rules on the next run.
See [supported platforms](docs/distribution.md),
[Android setup](docs/distribution.md#android) and [offline use](docs/distribution.md#offline).

## Rules

tackbox also flags exceptions that lose the original cause, duplicate reports,
skipped tests, disabled checks, unused code, duplication and broken links.
Coverage varies by language:
[Go](go/README.md), [Python](py/README.md), [Java](java/README.md),
[JS / TS / Svelte](js/README.md#rules), [Rust](docs/rules.md#rust),
[shell](docs/rules.md#shell), [PowerShell](docs/rules.md#powershell) and
[Markdown](docs/rules.md#markdown). See [shared rules](docs/rules.md) and
[why they exist](rules/DECISIONS.md).

## Exceptions

You can't disable individual rules or suppress unused bindings. Where a rule
allows an exception, explain it in a [marker](docs/suppression.md#markers)
at the site. Ask the owner to approve each occurrence and record it in
[`.tackbox/approvals`](docs/suppression.md#approval-manifest). Even an approved
[unused marker](docs/suppression.md#unused-markers-mark001) can fail lint.
[Generated and vendored files](docs/suppression.md#generated-and-vendored-code)
are excluded through Git attributes.

## Commands

`uvx tackbox@latest lint . --changed` checks files that differ from HEAD and
approvals across the repository. Run the full check in [pre-commit and CI](docs/cli.md#pre-commit-and-ci).

[Commands and exit codes](docs/cli.md) | [Audit exceptions](docs/escapes.md) |
[ESLint integration](js/README.md#direct-eslint-integration)

## Agent hook

In a Git repository with a root `dev.py`, the hook can ask for approval or
block an edit before it runs. After the edit, it reports findings on added
lines without undoing the change. [Shell and eval checks](docs/agent-hook.md#session-and-gates)
apply even outside these repositories. Keep CI: the hook misses some writes.

Adapters need `uvx` on `PATH`, npm and Node.js `^22.18.0 || >=24.0.0`. They run
the matching Python wheel, not `@latest`. The first edit may download it.
For [Claude Code](docs/agent-hook.md#claude-code) or [Codex](docs/agent-hook.md#codex),
run `npm install --global tackbox@latest` and add the linked host settings.
Codex blocks changes that need approval; the owner makes them by hand.

### Oh My Pi

Run `omp plugin install tackbox`. See [approval dialogs and headless sessions](docs/agent-hook.md#oh-my-pi).
Use `tackbox_approve` to
[ask the owner about one marker](docs/agent-hook.md#asking-for-one-marker).

## Runtime reporting helpers

To report a failure where you handle it, [declare your reporter](docs/rules.md#reporter-recognition)
or call a [Go](go/report/README.md), [JS / TS](js/README.md),
[Python](py/tackbox_report/README.md) or [Java](java/report/README.md) helper.
The linter counts recognized calls as reports. Your application decides when
to call the helpers, how to handle results and [where reports go](docs/report-contracts.md).

## Development

[Build, test and release tackbox](CONTRIBUTING.md). See the [engine notices](engines/licenses/NOTICE.txt).
PMD acknowledgment: This product includes software developed in part by
support from the Defense Advanced Research Project Agency (DARPA).

![tackbox logo](assets/logo-round.png)
