"""Run flake8 with Tackbox's naming and output conventions."""

from __future__ import annotations

import ast
import json
import sys
import tokenize
import traceback
from collections.abc import Iterator
from contextlib import contextmanager

from flake8 import checker
from flake8.exceptions import PluginExecutionFailed
from flake8.formatting.base import BaseFormatter
from flake8.formatting.default import Default
from flake8.main.application import Application
from flake8.processor import FileProcessor
from flake8.violation import Violation
from pyflakes.checker import Importation

from .checker import Plugin
from .codes import CODE_TO_ID, FLAKE8_CODES, MESSAGES


class _CountingFormatter(BaseFormatter):
    emitted = 0

    def handle(self, error):
        self.emitted += 1
        super().handle(error)


class _HumanFormatter(_CountingFormatter, Default):
    def format(self, error):
        if error.code in FLAKE8_CODES:
            error = error._replace(text=f"{CODE_TO_ID[error.code]}: {error.text}")
        return super().format(error)


class _MachineFormatter(_CountingFormatter):
    def format(self, error):
        rule = CODE_TO_ID[error.code]
        message = error.text.removeprefix(rule + ": ")
        return json.dumps({
            "file": error.filename, "line": error.line_number,
            "rule": rule, "message": message,
        })


class _FileChecker(checker.FileChecker):
    plugin: Plugin | None = None

    def _make_processor(self) -> FileProcessor:
        # flake8 otherwise hides read errors and falls back to Latin-1.
        try:
            with tokenize.open(self.filename) as source:
                lines = source.readlines()
        except (LookupError, UnicodeError) as error:
            # Python treats invalid source encodings as syntax errors.
            raise SyntaxError(str(error)) from error
        return FileProcessor(self.filename, self.options, lines)

    def run_check(self, plugin, **arguments):
        checked = super().run_check(plugin, **arguments)
        if isinstance(checked, Plugin):
            self.plugin = checked
        return checked


def _side_effect_imports(tree: ast.AST) -> set[tuple[int, str]]:
    return {
        (node.lineno, f"'{Importation(alias.asname, node, alias.name, is_lazy=False).imported_name}'"
                      " imported but unused")
        for node in ast.walk(tree)
        # An unused lazy import has no side effects.
        if isinstance(node, ast.Import) and not getattr(node, "is_lazy", False)
        for alias in node.names if alias.asname and alias.asname.startswith("_")
    }


def _check(filename: str) -> tuple[tuple, list | None]:
    """Suppressed findings are None if TBX never ran, empty if no marker was used."""
    plugins, options = checker._mp
    file_checker = _FileChecker(filename=filename, plugins=plugins, options=options)
    name, results, statistics = file_checker.run_checks()
    if any(code == "F401" for code, *_ in results):
        kept = _side_effect_imports(file_checker.processor.build_ast())
        results = [item for item in results if item[0] != "F401" or (item[1], item[3]) not in kept]
    plugin = file_checker.plugin
    suppressed = None if plugin is None else [found for found in plugin.findings if found[-1] is not None]
    return (name, results, statistics), suppressed


@contextmanager
def _outcomes(manager: checker.Manager) -> Iterator[Iterator[tuple]]:
    """flake8's default runner discards all results if one file fails."""
    with checker._mp_prefork(manager.plugins, manager.options):
        pool = checker._try_initialize_processpool(manager.jobs, manager.argv) if manager.jobs > 1 else None
        if pool is None:
            yield map(_check, manager.filenames)
            return
        with pool:
            yield pool.imap(_check, manager.filenames)


def _failure(error: Exception) -> str:
    """Keep tracebacks for unexpected analyzer errors."""
    reason = error.original_exception if isinstance(error, PluginExecutionFailed) else error
    expected = isinstance(reason, (OSError, RecursionError, MemoryError))
    lines = traceback.format_exception_only(reason) if expected else traceback.format_exception(error)
    return "".join(lines).rstrip()


def run(files: list[str], flags: list[str], machine: bool) -> int:
    """Return 1 for findings, 2 if a file could not be checked."""
    app = Application()
    app.initialize([*flags, *files])
    app.formatter = formatter = (_MachineFormatter if machine else _HumanFormatter)(app.options)
    app.make_guide()
    app.make_file_checker_manager([*flags, *files])
    manager = app.file_checker_manager
    manager.start()
    code = 0
    checked = {}
    with _outcomes(manager) as outcomes:
        for filename in manager.filenames:
            try:
                result, suppressed = next(outcomes)
            except (OSError, SyntaxError, RecursionError, MemoryError, PluginExecutionFailed) as error:
                # no-report: each becomes a failure or a finding, and the other files are checked
                if isinstance(error, SyntaxError):
                    formatter.handle(Violation("E999", filename, 1, 1, f"{type(error).__name__}: {error}", None))
                else:
                    print(f"pyrules: cannot check {filename}: {_failure(error)}", file=sys.stderr)
                    code = 2
            else:
                manager.results.append(result)
                if suppressed is not None:
                    checked[filename] = suppressed
    app.report()
    if machine:
        for filename, suppressed in checked.items():
            for line, _col, rule, detail, kind, marker_line in suppressed:
                print(json.dumps({
                    "file": filename, "line": line, "rule": CODE_TO_ID[rule],
                    "message": detail or MESSAGES[rule], "suppressed": True,
                    "marker_kind": kind, "marker_line": marker_line,
                }))
            print(json.dumps({"checked": filename}))
    return max(code, int(formatter.emitted > 0))
