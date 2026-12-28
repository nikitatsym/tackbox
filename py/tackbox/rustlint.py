"""Structural Rust checks using the same pinned parser as marker resolution."""

import argparse
import json
import re
import sys
import traceback
from collections.abc import Iterator
from pathlib import Path

from . import scopes
from .engines import EngineResult, Finding, recorded_failure


_ATTRIBUTE = r"""
utils:
  target: TARGET
  non-comment:
    not: {any: [{kind: block_comment}, {kind: line_comment}]}
rule:
  any: [{kind: attribute_item}, {kind: inner_attribute_item}]
  has:
    kind: attribute
    any:
      - has: {kind: identifier, matches: target}
      - all:
          - has: {kind: identifier, regex: '^cfg_attr$'}
          - has:
              stopBy: end
              kind: token_tree
              follows: {kind: identifier, regex: '^cfg_attr$', stopBy: {matches: non-comment}}
              has:
                kind: identifier
                matches: target
                # The first argument is a predicate, not an attribute.
                follows: {regex: '^,$', stopBy: {matches: non-comment}}
"""

_SUPPRESSION = r"""
    any:
      - regex: '^(r#)?(allow|expect)$'
      - regex: '^(r#)?coverage$'
        precedes:
          kind: token_tree
          has: {kind: identifier, regex: '^off$'}
"""

_RULES = r"""
id: RS001
language: Rust
message: Discarded Result; handle or propagate the error
utils:
  discard:
    any:
      - pattern: $R.ok()
      - kind: call_expression
        has:
          field: function
          any:
            - regex: '^(::)?std::fs::[a-z_]+$'
            - regex: '^fs::[a-z_]+$'
              inside:
                stopBy: {kind: mod_item}
                has: {matches: std-fs-import}
  std-fs-import:
    kind: use_declaration
    any:
      - pattern: use std::fs;
      - has:
          kind: scoped_use_list
          any:
            - all:
                - has: {field: path, pattern: std}
                - has: {field: list, has: {kind: identifier, regex: '^fs$'}}
            - all:
                - has: {field: path, regex: '^std::fs$'}
                - has: {field: list, has: {kind: self}}
rule:
  any:
    - kind: expression_statement
      has: {matches: discard}
    - kind: let_declaration
      has: {field: pattern, regex: '^_$'}
      any:
        - has: {field: value, matches: discard}
        - all:
            - has: {field: type, regex: '^(?:(?:std|core)::result::)?Result\s*<'}
            - has: {field: value, pattern: $VALUE}
---
id: RS002
language: Rust
message: Empty Err branch; handle or propagate the error
utils:
  err: {regex: '^Err\s*\(\s*(?:\.\.|[a-z_]\w*)\s*,?\s*\)$'}
  empty: {pattern: {context: 'fn f() {}', selector: block}}
rule:
  any:
    - kind: match_arm
      all:
        - has: {field: pattern, matches: err}
        - has: {field: value, any: [{kind: unit_expression}, {matches: empty}]}
    - kind: if_expression
      all:
        - has:
            field: condition
            kind: let_condition
            has: {field: pattern, matches: err}
        - has: {field: consequence, matches: empty}
---
id: RS003
language: Rust
message: Run the test or approve a test-skip marker; an early return counts as a pass
""" + _ATTRIBUTE.replace("TARGET", "{regex: '^(r#)?ignore$'}") + r"""---
id: RS004
language: Rust
message: Parse failure silently selects a default; handle or propagate the error
rule:
  any:
    - pattern: $VALUE.unwrap_or($DEFAULT)
    - pattern: $VALUE.unwrap_or_default()
constraints:
  VALUE:
    any:
      - pattern: $S.parse()
      - pattern: $S.parse::<$T>()
      - pattern: $S.parse().ok()
      - pattern: $S.parse::<$T>().ok()
---
id: RS005
language: Rust
message: Iterator silently drops failed items; handle each error or collect the Results
rule:
  kind: field_identifier
  regex: '^(filter_map|flat_map)$'
  inside:
    kind: field_expression
    inside:
      any:
        - pattern: $ITER.filter_map(Result::ok)
        - pattern: $ITER.filter_map(|$ITEM| $ITEM.ok())
        - pattern: $ITER.flat_map(Result::into_iter)
---
id: RS006
language: Rust
message: Remove the attribute or approve a check-skip marker above its line
""" + _ATTRIBUTE.replace("TARGET", _SUPPRESSION)

_DIRECTIVE = re.compile(r"(?i:\b(?:nosem(?:grep)?|noopengrep)\b)|ast-grep-ignore|NOSONAR")

_RULES_WITH_COMMENTS = _RULES + """---
id: comment
language: Rust
rule:
  any: [{kind: line_comment}, {kind: block_comment}]
"""


_MARKER_KINDS = {"RS003": "test-skip", "RS004": "parse-skip", "RS006": "check-skip"}


def _findings(path: str) -> Iterator[Finding]:
    try:
        content = Path(path).read_text(encoding="utf-8")
        comments = "no-report:" in content or "-skip:" in content or _DIRECTIVE.search(content)
        rules = _RULES_WITH_COMMENTS if comments else _RULES
        matches = scopes._ast_scan(content, rules)
    except (UnicodeError, scopes.ScopesError) as error:
        raise scopes.ScopesError(f"{path}: {error}") from error
    matches.sort(key=lambda m: m["range"]["byteOffset"]["start"])
    markers: dict[str, int] = {}
    block_end = 0
    for match in matches:
        rule = match["ruleId"]
        line = match["range"]["start"]["line"] + 1
        if rule == "comment":
            directive = _DIRECTIVE.search(match["text"])
            if block_end != line - 1:
                markers.clear()
            if directive:
                marker_line = markers.pop("check-skip", None)
                yield Finding("RS006", path, line, "Remove the directive or approve a check-skip marker above its line",
                              marker_line is not None, "check-skip" if marker_line else None, marker_line)
            if match["lines"].lstrip().startswith("//"):
                block_end = line
                prefix, _, reason = match["text"][2:].lstrip().partition(":")
                if prefix in ("no-report", "test-skip", "parse-skip") or (prefix == "check-skip" and not directive):
                    if len(reason.strip()) >= 10:
                        markers[prefix] = line
            continue
        kind = _MARKER_KINDS.get(rule, "no-report")
        marker_line = markers.get(kind) if block_end == line - 1 else None
        yield Finding(rule, path, line, match["message"], marker_line is not None,
                      kind if marker_line else None, marker_line)
        if kind == "check-skip":
            markers.pop(kind, None)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--files-from", type=Path, required=True)
    parser.add_argument("--machine", action="store_true")
    args = parser.parse_args()
    found = False
    failed: list[EngineResult] = []
    for path in args.files_from.read_text(encoding="utf-8").splitlines():
        findings = None
        with recorded_failure("rustlint", [path], failed):
            findings = list(_findings(path))
        if findings is None:
            continue
        for finding in findings:
            if args.machine:
                print(json.dumps(vars(finding)))
            elif not finding.suppressed:
                print(f"{path}:{finding.line}: {finding.rule}: {finding.message}")
            found |= not finding.suppressed
        if args.machine:
            print(json.dumps({"checked": path}))
    for failure in failed:
        sys.stderr.write(failure.stderr)
    return 2 if failed else int(found)


if __name__ == "__main__":
    # The isolated interpreter ignores PYTHONUTF8; the parent decodes both pipes as UTF-8.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        _code = main()
    except Exception as _error:
        # Python exits 1 on a crash, which here means findings.
        traceback.print_exc()
        raise SystemExit(2) from _error
    sys.exit(_code)
