# pyrules (Python)

Python exception and test-skip rules ship as the `pyrules` flake8 plugin
(`TBX` codes) inside the `tackbox` wheel and run as part of `tackbox lint`
([requirements](../README.md#requirements)).

## Rules

The `pyrules` flake8 plugin and selected pyflakes checks map their codes
to stable rule ids in human, machine, CodeClimate, and hook output. Flake8
runs isolated with `noqa` disabled and the fixed selection `TBX,E999,F401,F841`;
consumer flake8 configuration does not change the bundle.

| Code | Rule | Summary |
| --- | --- | --- |
| TBX001 | swallowed-exception | propagate or wrap via `raise ... from e` |
| TBX002 | suppress-exception | restructure so it can't raise |
| TBX003 | bare-except | catch a specific type, not bare |
| TBX004 | reraise-without-cause | keep the cause via `raise ... from e` |
| TBX005 | useless-except | drop a last `except` that only re-raises |
| TBX006 | import-inside-function | move the import to module top |
| TBX007 | exit-in-except | don't `sys.exit` in except; propagate |
| TBX008 | test-skip | a skipped or xfailed test needs approval |
| TBX010 | notify-lane | notify needs a narrow except type |
| TBX011 | reporter-args | literal msg and dedup key; data in cause/tags |
| TBX012 | unused-private | delete unused module-private code or make a cross-module API public |
| TBX013 | check-suppression | inline check directives need approval |
| E999 | syntax-error | fix the syntax or encoding so Python can parse the file |
| F401 | unused-import | remove unused imports; declare re-exports in `__all__` |
| F841 | unused-variable | remove unused local assignments; only bare `_` is a discard |

Full ids carry the `python-` prefix (e.g. `python-swallowed-exception`).

TBX013 covers `type: ignore`, `ty: ignore`, `pyrefly: ignore`, `noqa`
(including `ruff:` and `flake8:`), pylint `disable`, `disable-next` and
`skip-file`, pyright `ignore`, `off` and disabled diagnostics, mypy
`ignore-errors` and `disable-error-code`, coverage `pragma: no cover` and
`no branch`, `nosec` and [scanner ignores](../docs/suppression.md#inline-directives).
Put `# check-skip: <reason>` immediately above the affected line.

TBX008 requires an approved `# test-skip: <reason>` above the skip:

- pytest `skip`, `importorskip`, `xfail` and `mark.skip`, `mark.skipif`,
  `mark.xfail`, including `pytestmark`, parameter marks and `add_marker`;
- unittest `skip`, `skipIf`, `skipUnless`, `expectedFailure`, `skipTest`
  and direct raises of `SkipTest` or the pytest skip and xfail exceptions.

The check recognizes explicit imports and aliases in the file, not runtime
bindings. A reusable mark needs approval where it is defined.

`contextlib.suppress` is a finding (TBX002); the one
allowlisted use is `asyncio.CancelledError` around `await task` after
`task.cancel()`, where the CancelledError on the await is the confirmation
that the cancel propagated, not an error to log. The notify gate (TBX010) and
the user-lane argument contract - static-literal msg, well-formed
`dedup_key` (TBX011) - apply to the `tackbox_report` verbs recognized
by import origin (D010).

Unused-binding conventions and limits are in
[D021](../rules/DECISIONS.md#d021---unused-bindings-are-a-mandatory-lane-2026-10-10).

## Capture recognition

Python resolves tier-1 by import origin (D010), scoped to the fixed
`tackbox_report` package (`report_error` /
`report_warn` / `report_quiet` / `report_panic` / `notify`): a call
counts only when it resolves through the module's own import bindings -
`from tackbox_report import ...` or `import tackbox_report` (attribute
form included) - so a same-named local def or a foreign import is not
the verb. Tier-2 declarations in `.tackbox/reporters`
([reporter recognition](../docs/rules.md#reporter-recognition)) stay matched
by function name (any same-named call), not by resolving the callee to its
file. The helper library is [tackbox-report](tackbox_report/README.md).
