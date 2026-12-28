import re
from collections.abc import Iterator
from pathlib import Path

from . import filelint, psparse, sources
from .engines import Finding

_SUPPRESS_MESSAGE = re.compile(r"(system\.)?diagnostics\.codeanalysis\.suppressmessage(attribute)?", re.IGNORECASE)
_MARKER_KINDS = ("no-report", "check-skip")


def _findings(path: str) -> Iterator[Finding]:
    script = psparse.parse(Path(path).read_bytes())
    if isinstance(script, psparse.Unchecked):
        yield Finding(sources.PWSH_UNCHECKED, path, script.line, f"File not checked: {script.reason}")
        return
    markers = _markers_above(script)
    for node, rule, kind, message in sorted(_violations(script), key=lambda item: item[0].start_byte):
        line = node.start_point.row + 1
        marker_line = markers.get(line, {}).pop(kind, None)
        yield Finding(rule, path, line, message, marker_line is not None,
                      kind if marker_line else None, marker_line)


def _violations(script: psparse.Script) -> Iterator[tuple]:
    for node in script.nodes.get("catch", ()):
        if not _statements(node):
            yield node, "PS001", "no-report", "Empty catch hides the error; handle or rethrow it"
    for node in script.nodes.get("trap", ()):
        statements = _statements(node)
        if len(statements) == 1 and script.text(statements[0]).lower() == "continue":
            yield node, "PS002", "no-report", "trap with only continue hides the error; handle or report it"
    for node in script.nodes.get("attribute", ()):
        name = next(child for child in node.named_children if child.type == "attribute_name")
        if _SUPPRESS_MESSAGE.fullmatch(script.text(name)):
            yield (node, "PS003", "check-skip",
                   "Remove the attribute or approve a check-skip marker above its line")


def _statements(handler) -> list:
    block = next(child for child in handler.named_children if child.type == "statement_block")
    return [statement for part in block.named_children if part.type == "statement_list"
            for statement in part.named_children if statement.type not in ("comment", "empty_statement")]


def _markers_above(script: psparse.Script) -> dict[int, dict[str, int]]:
    """Marker lines by kind, keyed by the line right below each block of standalone comments."""
    above: dict[int, dict[str, int]] = {}
    for comment in psparse.comments(script):
        line_start = script.source.rfind(b"\n", 0, comment.start) + 1
        if not comment.text.startswith("#") or script.source[line_start:comment.start].strip():
            continue
        block = above.pop(comment.line, {})
        kind, _, reason = comment.text[1:].strip().partition(":")
        if kind in _MARKER_KINDS and len(reason.strip()) >= 10:
            block[kind] = comment.line
        above[comment.line + 1] = block
    return above


if __name__ == "__main__":
    filelint.run("pslint", _findings)
