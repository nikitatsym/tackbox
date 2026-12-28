from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache

from . import psgrammar, sources

_QUERY = """
(expandable_here_string_literal (comment) @string_text)
((command_name) @catch_command (#match? @catch_command "^(?i:catch)$"))
(assignment_expression value: (try_statement) @assigned_try)
(comment) @comment
(ERROR) @unparsed
(MISSING) @unparsed
[
  (function_statement)
  (class_statement)
  (class_method_definition)
  (enum_statement)
  (script_block_expression)
] @scope
(catch_clause) @catch
(trap_statement) @trap
(attribute (attribute_name)) @attribute
"""
# An unescaped `$(`, or the end of a here-string.
_CODE_IN_TEXT = re.compile(rb'(?<!`)(?:``)*\$\(|\n"@')
_SAVE_AS = "save it as UTF-8, or as UTF-16 with a byte order mark"


@dataclass(frozen=True)
class Unchecked:
    reason: str
    line: int


@dataclass(frozen=True)
class Script:
    source: bytes  # UTF-8 without a byte order mark; node positions refer to it
    nodes: dict[str, list]  # tree-sitter nodes by capture name in _QUERY

    def text(self, node) -> str:
        return self.source[node.start_byte:node.end_byte].decode("utf-8")


@cache
def _query():
    tree_sitter, language = psgrammar.load()
    return tree_sitter.Query(language, _QUERY)


def parse(raw: bytes) -> Script | Unchecked:
    try:
        text = sources.decode(raw, sources.POWERSHELL, errors="strict")
    except UnicodeDecodeError as error:
        # no-report: the returned reason becomes a PS000 finding or an unresolvable file
        return Unchecked(f"{error}; {_SAVE_AS}", 1)
    if "\0" in text:
        return Unchecked(f"it contains NUL characters; {_SAVE_AS}", 1)
    source = text.encode("utf-8")
    tree_sitter, language = psgrammar.load()
    nodes = tree_sitter.QueryCursor(_query()).captures(tree_sitter.Parser(language).parse(source).root_node)
    if "unparsed" in nodes:
        place = min(nodes["unparsed"], key=lambda node: node.end_byte - node.start_byte)
        return Unchecked("the parser does not support the syntax near this line. It may be valid PowerShell; "
                         "write it another way so the rules can run", place.start_point.row + 1)
    if lost := _lost_handler(nodes):
        return Unchecked("the parser does not see this handler of the assigned `try`. "
                         "Put `catch` on the line where the block before it closes", lost.start_point.row + 1)
    # The grammar reads `#` in here-string text as a comment.
    string_text = nodes.get("string_text", [])
    for node in string_text:
        if code := _CODE_IN_TEXT.search(source, node.start_byte, node.end_byte):
            return Unchecked("the parser takes `#` in here-string text for a comment and does not see the code here. "
                             "Move the text or its `$(...)` into a variable set before the string",
                             source.count(b"\n", 0, code.end()) + 1)
    nodes["comment"] = sorted(set(nodes.get("comment", ())).difference(string_text), key=lambda node: node.start_byte)
    return Script(source, nodes)


def _lost_handler(nodes: dict[str, list]):
    # After an assigned try, the grammar can read a handler on the next line as a command.
    ends = {node.end_byte for node in nodes.get("assigned_try", ())
            if node.named_children[-1].type != "finally_clause"}
    for name in nodes.get("catch_command", ()):
        statement = name
        while statement.parent is not None and statement.parent.type != "statement_list":
            statement = statement.parent
        before = statement.prev_named_sibling
        while before is not None and before.type == "comment":
            before = before.prev_named_sibling
        if before is not None and before.end_byte in ends and statement.start_byte == name.start_byte:
            return name
    return None


def comments(script: Script) -> tuple[sources.Comment, ...]:
    return tuple(sources.Comment(node.start_byte, node.start_point.row + 1, script.text(node))
                 for node in script.nodes.get("comment", ()))


def outline(raw: bytes) -> sources.Outline | Unchecked:
    script = parse(raw)
    if isinstance(script, Unchecked):
        return script
    return sources.Outline(
        tuple(sources.Scope(node.start_byte, node.end_byte, _name(script, node))
              for node in script.nodes.get("scope", ())),
        comments(script),
    )


def _name(script: Script, scope) -> str | None:
    return next((script.text(child) for child in scope.named_children
                 if child.type in ("function_name", "simple_name")), None)
