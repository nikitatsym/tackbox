# tackbox_report -- design notes

Python implementation choices for the direct error-reporting helpers. The
shared cross-language behavior lives in
[../../docs/report-contracts.md](../../docs/report-contracts.md); this file
records only what is specific to the `sentry-sdk` implementation.

## Local sink and levels

The local log uses stdlib `logging` (logger `tackbox.report`, `propagate=False`,
a `_StructFormatter` that appends `err=` / `tags=`). A `logger=` override
redirects it. Panic logs at a custom `FATAL` level (60, above `CRITICAL`),
added via `addLevelName` without renaming `CRITICAL`.

## init passthrough and verify

`init` forwards unknown kwargs to `sentry_sdk.init` (`before_send`, `transport`,
`sample_rate`, ...); the tests use `before_send` to capture events without a
network. `verify` ships the `report.startup` healthcheck and flushes;
`sentry_sdk.flush()` returns `None`, so the helper cannot detect a delivery
timeout and raises only when called before a successful `init`.

## Packaging

A self-contained distribution `tackbox-report` (import package
`tackbox_report`) with its own `pyproject.toml`, published independently of the
`tackbox` linter so a repo can depend on either without the other. Release
procedure: [../../docs/publishing-helpers.md](../../docs/publishing-helpers.md).
Recognition of these verbs by the Python linter is
[../../rules/DECISIONS.md](../../rules/DECISIONS.md) D004/D010.
