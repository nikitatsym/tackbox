"""Only fetch and doctor build the Android parser: compilation can outlast the hook timeout."""

from __future__ import annotations

import functools
import importlib
import sys
from importlib import metadata
from types import ModuleType

from . import engines, store

NAME = "tree-sitter-pwsh"
RUNTIME = "tree-sitter"
# Must match setup.py and the Android manifest entry.
VERSION = "0.38.1 with tree-sitter 0.27.0"


def build() -> None:
    pin = engines.tool_pins().get(NAME)
    if pin is not None:
        store.ensure_tool(NAME, pin)


def resolve() -> engines.Tool:
    """Resolve without building. Both package versions affect cached findings."""
    pin = engines.tool_pins().get(NAME)
    if pin is None:
        try:
            grammar = metadata.distribution(NAME)
            version = f"{grammar.version} with {RUNTIME} {metadata.version(RUNTIME)}"
        except metadata.PackageNotFoundError as error:
            raise store.EnginesStoreError(
                f"the PowerShell parser needs the Python package {error.name}, a dependency of tackbox "
                f"that is not installed; reinstall tackbox"
            ) from error
        return engines.Tool(NAME, grammar.locate_file("tree_sitter_pwsh"), version, "python")
    version = f"{pin['version']} with {RUNTIME} {pin['runtime']['version']}"
    if not store.tool_entry(NAME, pin).is_dir():
        raise store.EnginesStoreError(
            f"the PowerShell parser {NAME} {version} is not built for this Python; run `tackbox fetch`"
        )
    entry = store.ensure_tool(NAME, pin)
    return engines.Tool(NAME, entry, version, "store", entry)


@functools.cache
def load() -> tuple[ModuleType, object]:
    tool = engines.tool(NAME)
    writes_no_bytecode = sys.dont_write_bytecode
    if tool.entry is not None:
        sys.path.insert(0, str(tool.entry))
        # Bytecode cached in the entry would read as a change after install.
        sys.dont_write_bytecode = True
    try:
        runtime = importlib.import_module("tree_sitter")
        language = runtime.Language(importlib.import_module("tree_sitter_pwsh").language())
    except (ImportError, ValueError) as error:
        remedy = "reinstall tackbox" if tool.entry is None else f"remove {tool.entry} and run `tackbox fetch`"
        raise store.EnginesStoreError(
            f"cannot load the PowerShell parser {NAME} {tool.version} from {tool.path}: {error}; {remedy}"
        ) from error
    finally:
        sys.dont_write_bytecode = writes_no_bytecode
    return runtime, language
