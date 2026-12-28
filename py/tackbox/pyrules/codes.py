"""Selected flake8 codes, stable rule ids, and default TBX messages."""

from __future__ import annotations

# TBXNNN -> the pre-migration opengrep rule id (parity: findings stay id-for-id).
# TBX009 is retired (secret-name heuristic removed, D001) and must not be reused.
CODE_TO_ID: dict[str, str] = {
    "TBX001": "python-swallowed-exception",
    "TBX002": "python-suppress-exception",
    "TBX003": "python-bare-except",
    "TBX004": "python-reraise-without-cause",
    "TBX005": "python-useless-except",
    "TBX006": "python-import-inside-function",
    "TBX007": "python-exit-in-except",
    "TBX008": "python-test-skip",
    "TBX010": "python-notify-lane",
    "TBX011": "python-reporter-args",
    "TBX012": "python-unused-private",
    "TBX013": "python-check-suppression",
    "E999": "python-syntax-error",
    "F401": "python-unused-import",
    "F841": "python-unused-variable",
}

FLAKE8_CODES = tuple(code for code in CODE_TO_ID if not code.startswith("TBX"))

MESSAGES: dict[str, str] = {
    "TBX001": "let the exception propagate or wrap+reraise via raise ... from e",
    "TBX002": "restructure so the error cannot raise instead of suppressing it",
    "TBX003": "bare except catches KeyboardInterrupt/SystemExit; catch a specific exception type",
    "TBX004": "raise in except without from e discards the traceback; use raise NewError(...) from e",
    "TBX005": (
        "a last except that only re-raises is a no-op; remove this handler, and the try "
        "only if it has no other except or finally"
    ),
    "TBX006": "Import inside a function; move it to module top",
    "TBX007": "sys.exit inside except masks the original error; let the exception propagate",
    "TBX008": "Run the test or approve a test-skip marker; an early return counts as a pass",
    # TBX010 default arm = the notify narrowing gate; the double-lane arm passes
    # its own message via the finding detail.
    "TBX010": (
        "notify in a broad except routes every failure to the user lane and blinds telemetry; "
        "catch a narrow exception type, or use report_error/report_warn; a new # no-report: marker "
        "needs user approval"
    ),
    # TBX011 default arm = msg-static (D007); the dedup_key arms (D008) pass their
    # own message via the finding detail.
    "TBX011": "msg must be a static string literal; dynamic data belongs in cause and tags",
    "TBX013": "remove the directive or approve a check-skip marker above its line",
}
