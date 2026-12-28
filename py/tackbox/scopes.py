"""Resolve suppression markers to named-scope addresses.

Shell and PowerShell reuse their lint parsers; ast-grep supplies the other
outlines (D015). All byte offsets refer to the decoded text encoded as UTF-8.

Identity schema (D014), in one place:
- scope of a marker = innermost scope whose byte span contains the marker start;
- chain = every containing scope, outermost first, joined by `.`;
- a named scope contributes its (possibly synthesized) name, an anonymous scope
  its content hash `<h...>`;
- Go receiver methods prefix the receiver type; JS/TS functions assigned in a
  const/let/var declarator lift the variable name; Java method segments carry a
  normalized parameter-type signature; same-name siblings take an `@k` ordinal;
- a file whose own-language parse has ERROR nodes refuses resolution.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from . import engines, proc, psparse, shelllint, sources
from .store import EnginesStoreError


def ast_grep_exe() -> str:
    """The ast-grep engines.tool() resolves; one it cannot resolve is a ScopesError."""
    try:
        return str(engines.tool("ast-grep").path)
    except EnginesStoreError as e:
        raise ScopesError(f"cannot resolve ast-grep: {e}") from e


class ScopesError(RuntimeError):
    """A parser could not be run (absent binary, crash) - a CLI infra error."""


@dataclass(frozen=True)
class ResolvedMarker:
    address: str  # serialized `path` (file scope) or `path#chain`
    marker: str  # exact marker text (`keyword: reason`, through end of line)
    line: int  # 1-based line of the marker occurrence in the file
    textual: bool = False  # Svelte template text may not be a comment


@dataclass
class FileResult:
    markers: list[ResolvedMarker] = field(default_factory=list)
    # True: the file's own-language parse has ERROR nodes; markers/entries for it
    # are unverifiable and must be reported as unresolvable, never guessed.
    unresolvable: bool = False


# Internal per-unit result: chain (segments) + marker text + line, address-free
# (the caller owns the file path). A code unit is a whole file or one Svelte
# script block.
@dataclass
class _Sub:
    markers: list[tuple[list[str], str, int, int]] = field(default_factory=list)  # chain,text,line,byte
    textual: list[tuple[list[str], str, int, int]] = field(default_factory=list)
    unresolvable: bool = False


@dataclass(frozen=True)
class SvelteScript:
    """One JavaScript/TypeScript script body in physical Svelte coordinates."""

    start_byte: int
    end_byte: int
    language: str


# -- language dispatch -----------------------------------------------------

_EXT_LANG = {
    ".py": "python",
    ".go": "go",
    ".java": "java",
    ".rs": "rust",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".md": "markdown",
    ".svelte": "svelte",
}

# Non-JavaScript scripts a `.svelte` `lang` attribute selects.
_SVELTE_SCRIPT_LANG = {"ts": "typescript", "typescript": "typescript"}


def _ext(path: str) -> str:
    dot = path.rfind(".")
    return path[dot:] if dot >= 0 else ""


def language_for(rel_path: str) -> str | None:
    return _EXT_LANG.get(_ext(rel_path.replace("\\", "/")))


# -- ast-grep invocation (the engine seam) ---------------------------------


def _rule(rid: str, lang: str, body: str) -> str:
    return f"id: {rid}\nlanguage: {lang}\n{body}"


def _ast_scan(content: str, ruleset: str) -> list[dict]:
    """Run one ast-grep scan over `content` on stdin; return the JSON matches.

    Each rule in `ruleset` tags its matches with `ruleId`. Content is fed on
    stdin with the language fixed by the rules - ast-grep does not register the
    `.svelte` extension and silently matches nothing on such paths, so a path is
    never handed to it."""
    # Native ignores must not hide findings or approvals in any language.
    original = content.encode("utf-8")
    source = original.replace(b"ast-grep-ignore", b"ast-grep-ignorX")
    try:
        completed = proc.run_bytes(
            [ast_grep_exe(), "scan", "--stdin", "--inline-rules", ruleset, "--json=compact"],
            input=source,
            capture_output=True,
        )
    except OSError as e:
        raise ScopesError(f"cannot run ast-grep: {e}") from e
    # 0 = matches, 1 = no matches; anything else is a real engine failure.
    if completed.returncode not in (0, 1):
        err = proc.decode(completed.stderr).strip()
        raise ScopesError(f"ast-grep scan failed ({completed.returncode}): {err}")
    out = proc.decode(completed.stdout).strip()
    if not out:
        return []
    try:
        matches = json.loads(out)
    except json.JSONDecodeError as e:
        raise ScopesError(f"parse ast-grep JSON: {e}") from e
    if source is not original:
        for match in matches:
            start, end = _bspan(match)
            match["text"] = original[start:end].decode("utf-8")
    return matches


def _bspan(m: dict) -> tuple[int, int]:
    b = m["range"]["byteOffset"]
    return b["start"], b["end"]


def _mv(m: dict, key: str) -> dict:
    return m["metaVariables"]["single"][key]


# -- identity-schema serialization -----------------------------------------

_SEG_ESCAPE = {"\\": "\\\\", ".": "\\.", "#": "\\#", ":": "\\:", "@": "\\@"}
_PATH_ESCAPE = {"\\": "\\\\", "#": "\\#", ":": "\\:"}


def _escape(s: str, table: dict[str, str]) -> str:
    return "".join(table.get(ch, ch) for ch in s)


def escape_segment(name: str) -> str:
    return _escape(name, _SEG_ESCAPE)


def escape_path(rel_path: str) -> str:
    # Dots stay literal: `.` separates chain segments, not path characters.
    return _escape(rel_path, _PATH_ESCAPE)


def _address(rel_path: str, chain: list[str]) -> str:
    base = escape_path(rel_path.replace("\\", "/"))
    return f"{base}#{'.'.join(chain)}" if chain else base


def _anon_hash(node_text: str) -> str:
    """`<h...>`: sha256 over the anonymous node's text with each maximal run of
    whitespace collapsed to one space and the leading/trailing run stripped,
    lowercase hex truncated to 8."""
    normalized = " ".join(node_text.split())
    return f"<h{hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:8]}>"


# -- scope-node model ------------------------------------------------------


@dataclass
class _Scope:
    start: int
    end: int
    base: str  # serialized segment WITHOUT the ordinal suffix


def _apply_ordinals(scopes: list[_Scope]) -> dict[int, str]:
    """Serialized segment per scope, with `@k` ordinals for same-name siblings.

    Siblings = scopes sharing the innermost containing scope (their parent) and
    an identical serialized base. The k-th (k>=2) in document order takes `@k`.
    """
    def parent_of(i: int) -> int:
        s = scopes[i]
        best, best_span = -1, None
        for j, o in enumerate(scopes):
            if j == i:
                continue
            if o.start <= s.start and s.end <= o.end and (o.start, o.end) != (s.start, s.end):
                span = o.end - o.start
                if best_span is None or span < best_span:
                    best, best_span = j, span
        return best

    parents = {i: parent_of(i) for i in range(len(scopes))}
    groups: dict[tuple[int, str], list[int]] = {}
    for i, s in enumerate(scopes):
        groups.setdefault((parents[i], s.base), []).append(i)
    serialized: dict[int, str] = {}
    for members in groups.values():
        members.sort(key=lambda i: (scopes[i].start, scopes[i].end))
        for k, i in enumerate(members, start=1):
            serialized[i] = scopes[i].base if k == 1 else f"{scopes[i].base}@{k}"
    return serialized


def _chain_for(cbyte: int, scopes: list[_Scope], serialized: dict[int, str]) -> list[str]:
    containing = [i for i, s in enumerate(scopes) if s.start <= cbyte < s.end]
    containing.sort(key=lambda i: (scopes[i].start, -scopes[i].end))  # outer -> inner
    return [serialized[i] for i in containing]


# -- marker extraction ------------------------------------------------------


def _markers_in(node_text: str, node_start_byte: int, node_start_line: int,
                marker_re: re.Pattern[str],
                only_ranges: list[tuple[int, int]] | None = None) -> list[tuple[str, int, int]]:
    """(marker text, marker start byte, 1-based line) for each marker occurrence
    in a comment node. Marker text = the match through end of its line, stripped
    - the exact `keyword: reason` occurrence text. When `only_ranges` is given,
    a marker counts only if its start falls inside one (used for markdown, where
    the marker must sit inside an HTML comment)."""
    out: list[tuple[str, int, int]] = []
    for m in marker_re.finditer(node_text):
        if only_ranges is not None and not any(s <= m.start() < e for s, e in only_ranges):
            continue
        eol = node_text.find("\n", m.start())
        text = node_text[m.start(): len(node_text) if eol < 0 else eol].strip()
        byte = node_start_byte + len(node_text[: m.start()].encode("utf-8"))
        line = node_start_line + node_text.count("\n", 0, m.start())
        out.append((text, byte, line))
    return out


# Markdown's block grammar leaves code spans opaque inside inline nodes.
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_BACKTICKS_RE = re.compile(r"`+")
_MD_INLINE_TOKEN_RE = re.compile(
    r"\\[!-/:-@\[-`{-~]"
    r"|<!--.*?-->|<\?.*?\?>|<!\[CDATA\[.*?\]\]>|<![A-Z]+[ \t\n\r\f]+[^>]*>"
    r"|</[A-Za-z][A-Za-z0-9-]*[ \t\n\r\f]*>"
    r"|<[A-Za-z][A-Za-z0-9-]*(?:[ \t\n\r\f]+[A-Za-z_:][A-Za-z0-9_.:-]*"
    r"""(?:[ \t\n\r\f]*=[ \t\n\r\f]*(?:[^ \t\n\r\f"'=<>`]+|'[^']*'|"[^"]*"))?)*"""
    r"[ \t\n\r\f]*/?>|`+",
    re.DOTALL,
)


def _mask_code_spans(text: str) -> str:
    # Escapes can shorten an opener; closing runs stay raw even inside HTML.
    closing: dict[int, list[int]] = {}
    for run in reversed(list(_BACKTICKS_RE.finditer(text))):
        length = run.end() - run.start()
        if length not in closing:
            closing[length] = []
        closing[length].append(run.end())
    parts = []
    end = position = 0
    while token := _MD_INLINE_TOKEN_RE.search(text, position):
        position = token.end()
        if not token.group().startswith("`"):
            continue
        ends = closing.get(token.end() - token.start())
        while ends and ends[-1] <= position:
            ends.pop()
        if ends:
            close = ends[-1]
            parts.extend((text[end:token.start()], " " * (close - token.start())))
            end = position = close
    return "".join((*parts, text[end:])) if parts else text


# -- per-language rule sets (strictly separate; a kind unknown to a grammar
#    zeroes the whole rule) -------------------------------------------------

_DECL_KINDS = {
    "python": ["function_definition", "class_definition"],
    "rust": ["mod_item", "trait_item", "function_item", "function_signature_item"],
    "go": ["function_declaration", "method_declaration", "method_elem", "type_spec"],
    "java": ["class_declaration", "interface_declaration", "enum_declaration",
             "record_declaration", "method_declaration", "constructor_declaration"],
    "typescript": ["function_declaration", "class_declaration", "method_definition",
                   "internal_module", "abstract_class_declaration"],
    "tsx": ["function_declaration", "class_declaration", "method_definition",
            "internal_module", "abstract_class_declaration"],
    "javascript": ["function_declaration", "class_declaration", "method_definition"],
}
_ANON_KINDS = {
    "python": ["lambda"],
    "rust": ["closure_expression"],
    "go": ["func_literal"],
    "java": ["lambda_expression", "object_creation_expression", "static_initializer"],
    "typescript": ["arrow_function", "function_expression", "object", "generator_function"],
    "tsx": ["arrow_function", "function_expression", "object", "generator_function"],
    "javascript": ["arrow_function", "function_expression", "object", "generator_function"],
}
_COMMENT_KINDS = {
    "python": ["comment"],
    "rust": ["line_comment", "block_comment"],
    "go": ["comment"],
    "java": ["line_comment", "block_comment"],
    "typescript": ["comment"],
    "tsx": ["comment"],
    "javascript": ["comment"],
}
_LIFT_LANGS = frozenset({"typescript", "tsx", "javascript"})


def _any_kinds(kinds: list[str]) -> str:
    return "rule:\n  any:\n" + "".join(f"    - kind: {k}\n" for k in kinds)


def _code_ruleset(lang: str) -> str:
    rules = [
        _rule("decls", lang, _any_kinds(_DECL_KINDS[lang]) + "  has: {field: name, pattern: $NAME}"),
        _rule("anon", lang, _any_kinds(_ANON_KINDS[lang])),
        _rule("comment", lang, _any_kinds(_COMMENT_KINDS[lang])),
        _rule("err", lang, "rule:\n  kind: ERROR"),
    ]
    if lang in _LIFT_LANGS:
        rules.append(_rule("obj", lang, "rule:\n  kind: object"))
        rules.append(_rule("lift", lang,
            "rule:\n  kind: variable_declarator\n  all:\n"
            "    - has: {field: name, pattern: $NAME}\n"
            "    - has: {field: value, pattern: $VAL}"))
    if lang == "rust":
        rules.append(_rule("impl", lang, """rule:
  kind: impl_item
  all:
    - has: {field: type, pattern: $TYPE}
    - any:
        - has: {field: trait, pattern: $TRAIT}
        - not: {has: {field: trait, regex: '.'}}"""))
    if lang == "go":
        rules.append(_rule("method", lang,
            "rule:\n  kind: method_declaration\n  all:\n"
            "    - has: {field: name, pattern: $NAME}\n"
            "    - has: {field: receiver, pattern: $RECV}"))
    if lang == "java":
        rules.append(_rule("method", lang,
            "rule:\n  any:\n    - kind: method_declaration\n    - kind: constructor_declaration\n"
            "  all:\n    - has: {field: name, pattern: $NAME}\n"
            "    - has: {field: parameters, pattern: $PARAMS}"))
        rules.append(_rule("param", lang, "rule:\n  kind: formal_parameter\n  has: {field: type, pattern: $T}"))
        # spread_parameter has no `type` field; the varargs type is the text up to
        # and including `...` (the sole place `...` appears in a parameter).
        rules.append(_rule("vararg", lang, "rule:\n  kind: spread_parameter"))
    return "\n---\n".join(rules)


def _go_receiver_type(recv_text: str) -> str:
    tokens = recv_text.strip("()").split()
    return tokens[-1].lstrip("*") if tokens else "?"


def _java_signature(params_span: tuple[int, int], params: list[dict], varargs: list[dict]) -> str:
    types: list[tuple[int, str]] = []
    for p in params:
        sp = _bspan(p)
        if params_span[0] <= sp[0] and sp[1] <= params_span[1]:
            types.append((sp[0], "".join(_mv(p, "T")["text"].split())))
    for p in varargs:
        sp = _bspan(p)
        if params_span[0] <= sp[0] and sp[1] <= params_span[1]:
            text = p["text"]
            cut = text.find("...")
            head = text[: cut + 3] if cut >= 0 else text
            types.append((sp[0], "".join(head.split())))
    types.sort()
    return "(" + ",".join(t for _, t in types) + ")"


def _resolve_code(content: str, lang: str, marker_re: re.Pattern[str]) -> _Sub:
    """Resolve one code unit (a whole file, or one extracted Svelte script)."""
    matches = _ast_scan(content, _code_ruleset(lang))
    by_rule: dict[str, list[dict]] = {}
    for m in matches:
        by_rule.setdefault(m["ruleId"], []).append(m)
    if by_rule.get("err"):
        return _Sub(unresolvable=True)

    scopes: list[_Scope] = []
    span_to_scope: dict[tuple[int, int], _Scope] = {}
    for d in by_rule.get("decls", []):
        sp = _bspan(d)
        s = _Scope(sp[0], sp[1], escape_segment(_mv(d, "NAME")["text"]))
        scopes.append(s)
        span_to_scope[sp] = s

    for impl in by_rule.get("impl", []):
        target = "".join(_mv(impl, "TYPE")["text"].split())
        trait = impl["metaVariables"]["single"].get("TRAIT")
        if trait:
            target = f"<{target} as {''.join(trait['text'].split())}>"
        scopes.append(_Scope(*_bspan(impl), escape_segment(target)))

    obj_spans = {_bspan(o) for o in by_rule.get("obj", [])}
    anon_spans: dict[tuple[int, int], _Scope] = {}
    for a in by_rule.get("anon", []):
        sp = _bspan(a)
        if sp in span_to_scope:
            continue
        s = _Scope(sp[0], sp[1], _anon_hash(a["text"]))
        scopes.append(s)
        anon_spans[sp] = s

    # Go: rewrite the method segment as Receiver.name.
    if lang == "go":
        for meth in by_rule.get("method", []):
            sp = _bspan(meth)
            if sp in span_to_scope:
                recv = _go_receiver_type(_mv(meth, "RECV")["text"])
                span_to_scope[sp].base = escape_segment(recv) + "." + escape_segment(_mv(meth, "NAME")["text"])

    # Java: overlay the normalized parameter-type signature onto method segments.
    if lang == "java":
        params, varargs = by_rule.get("param", []), by_rule.get("vararg", [])
        for meth in by_rule.get("method", []):
            sp = _bspan(meth)
            if sp in span_to_scope:
                pspan = _mv(meth, "PARAMS")["range"]["byteOffset"]
                sig = _java_signature((pspan["start"], pspan["end"]), params, varargs)
                span_to_scope[sp].base = escape_segment(_mv(meth, "NAME")["text"] + sig)

    # JS/TS: const-lift an anonymous function (not an object) to the variable name.
    if lang in _LIFT_LANGS:
        for lift in by_rule.get("lift", []):
            val = _mv(lift, "VAL")["range"]["byteOffset"]
            vspan = (val["start"], val["end"])
            if vspan in anon_spans and vspan not in obj_spans:
                anon_spans[vspan].base = escape_segment(_mv(lift, "NAME")["text"])

    comments = (sources.Comment(_bspan(c)[0], c["range"]["start"]["line"] + 1, c["text"])
                for c in by_rule.get("comment", []))
    return _addressed(scopes, comments, marker_re)


def _addressed(scopes: list[_Scope], comments: Iterable[sources.Comment], marker_re: re.Pattern[str]) -> _Sub:
    serialized = _apply_ordinals(scopes)
    sub = _Sub()
    for comment in comments:
        chain = _chain_for(comment.start, scopes, serialized)
        for text, byte, line in _markers_in(comment.text, comment.start, comment.line, marker_re):
            sub.markers.append((chain, text, line, byte))
    return sub


# -- shell and PowerShell (outlines from their own analyzers) --------------


def _resolve_script(raw: bytes, content: str, language: str, marker_re: re.Pattern[str]) -> _Sub:
    data = content.encode("utf-8")
    try:
        outline = (psparse.outline(raw) if language == sources.POWERSHELL
                   else shelllint.outline(engines.erclint_exe(), data, language))
    except (EnginesStoreError, shelllint.ShellLintError, OSError, subprocess.CalledProcessError) as e:
        raise ScopesError(f"cannot parse {language} source: {e}") from e
    if not isinstance(outline, sources.Outline):
        return _Sub(unresolvable=True)
    scopes = [
        _Scope(scope.start, scope.end, escape_segment(scope.name) if scope.name is not None
               else _anon_hash(data[scope.start:scope.end].decode("utf-8")))
        for scope in outline.scopes
    ]
    return _addressed(scopes, outline.comments, marker_re)


# -- markdown (outline by a level stack, not containment) ------------------


def _md_level(text: str) -> int:
    t = text.strip("\n")
    stripped = t.strip()
    if stripped.startswith("#"):
        return len(re.match(r"#+", stripped).group(0))
    lines = t.splitlines()
    if len(lines) >= 2 and set(lines[-1].strip()) == {"="}:
        return 1
    if len(lines) >= 2 and set(lines[-1].strip()) == {"-"}:
        return 2
    return 99


def _md_title(text: str) -> str:
    t = text.strip("\n")
    if t.lstrip().startswith("#"):
        return t.strip().lstrip("#").strip()
    return t.splitlines()[0].strip()


def _resolve_markdown(content: str, marker_re: re.Pattern[str]) -> _Sub:
    # Inline nodes need code-span masking; raw HTML blocks do not.
    ruleset = "\n---\n".join([
        _rule("headings", "markdown", "rule:\n  any:\n    - kind: atx_heading\n    - kind: setext_heading"),
        _rule("comment", "markdown", "rule:\n  kind: html_block"),
        _rule("inline", "markdown", "rule:\n  kind: inline"),
    ])
    matches = _ast_scan(content, ruleset)
    headings, comments = [], []
    for m in matches:
        (headings if m["ruleId"] == "headings" else comments).append(m)
    headings.sort(key=lambda h: _bspan(h)[0])

    # Global pass: serialized title (with @k ordinal) per heading, keyed by the
    # outline stack it sits under.
    stack: list[tuple[int, str]] = []
    ser: list[tuple[int, int, str]] = []  # (start, level, serialized)
    counts: dict[tuple[tuple[str, ...], str], int] = {}
    for h in headings:
        level, title = _md_level(h["text"]), _md_title(h["text"])
        while stack and stack[-1][0] >= level:
            stack.pop()
        parent = tuple(s for _, s in stack)
        counts[(parent, title)] = counts.get((parent, title), 0) + 1
        k = counts[(parent, title)]
        s = escape_segment(title) if k == 1 else f"{escape_segment(title)}@{k}"
        stack.append((level, s))
        ser.append((_bspan(h)[0], level, s))

    def chain_at(pos: int) -> list[str]:
        st: list[tuple[int, str]] = []
        for start, level, s in ser:
            if start > pos:
                break
            while st and st[-1][0] >= level:
                st.pop()
            st.append((level, s))
        return [s for _, s in st]

    sub = _Sub()
    for c in comments:
        node_text = c["text"]
        cstart = _bspan(c)[0]
        cline = c["range"]["start"]["line"] + 1
        visible = _mask_code_spans(node_text) if c["ruleId"] == "inline" else node_text
        ranges = [(m.start(), m.end()) for m in _HTML_COMMENT_RE.finditer(visible)]
        for text, byte, line in _markers_in(node_text, cstart, cline, marker_re, only_ranges=ranges):
            sub.markers.append((chain_at(byte), text, line, byte))  # outline chain at the marker
    return sub


# -- Svelte (html container parse + script extraction) ---------------------

# raw_text is scoped to script elements: tree-sitter-html also emits raw_text for
# <style> content, and feeding CSS to the JS/TS parser would refuse the file
# (ERROR nodes). <style> takes no marker - excluded from the inventory.
_SVELTE_HTML_RULES = "\n---\n".join([
    _rule("raw", "html", "rule:\n  kind: raw_text\n  inside: {kind: script_element}"),
    _rule("comment", "html", "rule:\n  kind: comment"),
])
_SVELTE_STYLE_RE = re.compile(rb"<style\b[^>]*>.*?</style>", re.DOTALL | re.IGNORECASE)


def _svelte_scripts_from_matches(
    data: bytes, matches: list[dict]
) -> list[SvelteScript]:
    out: list[SvelteScript] = []
    for script in (m for m in matches if m["ruleId"] == "raw"):
        b = script["range"]["byteOffset"]
        start, end = b["start"], b["end"]
        tag = data[data.rfind(b"<script", 0, start): start].decode(
            "utf-8", errors="replace"
        )
        m = re.search(r'\blang\s*=\s*[\'"]?([A-Za-z0-9]+)', tag)
        lang = _SVELTE_SCRIPT_LANG.get(
            m.group(1).lower() if m else "", "javascript"
        )
        out.append(SvelteScript(start, end, lang))
    return out


def svelte_scripts(content: str) -> list[SvelteScript]:
    """Return physical script-body byte ranges through the shared HTML seam."""
    data = content.encode("utf-8")
    return _svelte_scripts_from_matches(
        data, _ast_scan(content, _SVELTE_HTML_RULES)
    )


def _resolve_svelte(raw: bytes, marker_re: re.Pattern[str]) -> _Sub:
    content = raw.decode("utf-8", errors="replace")
    # ast-grep parses `content`, so its byte offsets index this re-encoded
    # buffer - never `raw`, where an invalid byte re-encodes wider (U+FFFD).
    data = content.encode("utf-8")
    matches = _ast_scan(content, _SVELTE_HTML_RULES)
    scripts = _svelte_scripts_from_matches(data, matches)
    html_comments = [m for m in matches if m["ruleId"] == "comment"]

    sub = _Sub()
    covered: list[tuple[int, int]] = []
    for s in scripts:
        start, end = s.start_byte, s.end_byte
        covered.append((start, end))
        script_sub = _resolve_code(
            data[start:end].decode("utf-8", errors="replace"),
            s.language,
            marker_re,
        )
        if script_sub.unresolvable:
            return _Sub(unresolvable=True)  # a script that does not parse refuses the file
        for chain, text, _local_line, local_byte in script_sub.markers:
            line = data.count(b"\n", 0, start + local_byte) + 1
            sub.markers.append((chain, text, line, start + local_byte))

    # Template HTML-comment markers (AST-precise) anchor at file scope.
    for c in html_comments:
        cstart = c["range"]["byteOffset"]["start"]
        cline = c["range"]["start"]["line"] + 1
        for text, byte, line in _markers_in(c["text"], cstart, cline, marker_re):
            sub.markers.append(([], text, line, byte))

    # In-expression `//` markers in the remaining (non-script, non-style,
    # non-html-comment) text, scanned textually (a superset, over-ask direction).
    # Blanking keeps newlines so byte line numbers stay accurate; script and
    # html-comment regions are blanked so their markers are not double-counted.
    blanked = bytearray(data)
    for c in html_comments:
        b = c["range"]["byteOffset"]
        covered.append((b["start"], b["end"]))
    for mm in _SVELTE_STYLE_RE.finditer(data):
        covered.append((mm.start(), mm.end()))
    for start, end in covered:
        for i in range(start, end):
            if blanked[i] != 0x0A:
                blanked[i] = 0x20
    scan = bytes(blanked)
    for hit in re.finditer(rb"//", scan):
        eol = scan.find(b"\n", hit.start())
        rest = scan[hit.start() + 2: len(scan) if eol < 0 else eol].decode("utf-8", errors="replace")
        mk = marker_re.search(rest)
        if mk is not None:
            sub.textual.append(([], rest[mk.start():].strip(), scan.count(b"\n", 0, hit.start()) + 1, hit.start()))
    return sub


# -- public resolution -----------------------------------------------------


def resolve_file(root: Path, rel: str, marker_re: re.Pattern[str]) -> FileResult:
    """Resolve `root/rel`'s markers to addresses, or flag it unresolvable.

    Always parses: a file with no marker text still refuses resolution on
    ERROR nodes, so a manifest entry naming a broken file reports the file
    as unresolvable, not itself as an orphan. Callers keep tree scans cheap
    with the has_marker_text prefilter."""
    path = root / rel
    if not path.is_file():
        return FileResult()
    return resolve_content(rel, path.read_bytes(), marker_re)


def resolve_content(rel: str, raw: bytes, marker_re: re.Pattern[str]) -> FileResult:
    """Resolve a worktree or revision's bytes with the same scope identity."""
    script = sources.language(rel, raw)
    lang = script or language_for(rel)
    content = sources.decode(raw, script)
    if lang is None or content is None:  # binary: no marker text to resolve
        return FileResult()

    if script is not None:
        sub = _resolve_script(raw, content, script, marker_re)
    elif lang == "markdown":
        sub = _resolve_markdown(content, marker_re)
    elif lang == "svelte":
        sub = _resolve_svelte(raw, marker_re)
    else:
        sub = _resolve_code(content, lang, marker_re)

    if sub.unresolvable:
        return FileResult(unresolvable=True)
    out = FileResult()
    for markers, textual in ((sub.markers, False), (sub.textual, True)):
        out.markers += [ResolvedMarker(_address(rel, chain), text, line, textual)
                        for chain, text, line, _byte in markers]
    return out


def has_marker_text(root: Path, rel: str, marker_re: re.Pattern[str]) -> bool:
    path = root / rel
    if not path.is_file():
        return False
    raw = path.read_bytes()
    text = sources.decode(raw, sources.language(rel, raw))
    return text is not None and marker_re.search(text) is not None
