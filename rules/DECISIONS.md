# tackbox rule decisions

Canonical record of load-bearing rule decisions. One entry per
decision. A commit that changes rule behavior must add or amend an
entry here. This file is the authority: the specs state the intent,
the per-language READMEs render it for users, git messages are not a
decision home.

Entry format: Rules affected / Decision (present tense) / short
rationale / named gaps. No history, no examples, no plan or session
references. Amending an entry rewrites it to the present state and
bumps the date in its heading - git keeps the old text; appended
amendment paragraphs are not a form. Runtime-helper library contracts
live in docs/report-contracts.md (D002/D003/D005 moved there, ids
kept).

## Scope

tackbox enforces a minimal, structural discipline across a fixed set of
lanes, each decidable from the source without value or taint analysis and
uniform in intent across languages:

- failure-handling shape - how code handles an error (swallow, chain,
  terminal, capture recognition);
- test integrity - skipped tests and expected failures need approval;
  focused tests are forbidden;
- check integrity - inline suppression directives need approval (D026, D027);
- duplication - copy-paste blocks across files (the DUP engine);
- declared-charset conformance - a Markdown file whose codepoints must
  match the character repertoire it declares (D017);
- document link integrity - a relative Markdown link or image must
  resolve to an existing in-repo target, and a fragment into a target
  Markdown file must name a real heading or HTML anchor (D018);
- unused bindings - unused imports, local bindings, selected parameters, and
  private declarations, using language analyzers and reference checks (D021).

Inclusion test for a candidate rule in the failure-handling / test lanes:

- About the SHAPE of error handling or test integrity -> in.
  About the CONTENT of a value (is this data a secret, is it PII, is
  the business logic correct) -> out.
- Decidable from the AST without value or taint analysis -> in.
  Needs to know what a value contains -> out.

Out of scope, by design: secret detection, PII scanning, business
correctness, Markdown and prose style, and the choice of natural
language. Those are a dedicated tool's job (a secret scanner on values, a
type checker, business tests) or a review convention, not tackbox's. A
new lane is added only by its own decision entry here, never inferred
from the word "convention".

## Design principles

Every mechanism (rule, gate, helper contract, tooling) is judged
against these; a decision that trades one away must name the trade.

- The paved road is self-service; stepping off it costs human
  attention. Adopting a blessed verb needs no ceremony (D004, D010);
  a marker, a tier-2 declaration, or a lane opt-out draws a reason
  and an approval question (D009, D011).
- The paved road is cheaper than the bypass. If evading a rule is
  less work than following it, the rule is broken - fix the road, not
  the fine.
- The bypass surface is enumerable. Everything off the road is
  greppable and lands in one inventory command (D013); a bypass that
  cannot be listed does not exist as a sanctioned mechanism.
- Gate strength is proportional to observability loss. notify drops
  telemetry, so it is hard-gated (D006); quiet keeps telemetry and
  needs no gate (D004 amendment); a marker no engine reads is dead
  and draws no question (D012).
- Inclusion test for a new mechanism: it must not make the bypass
  cheaper. A config flag, a bulk suppression, an unrecorded approval
  cache all lower the cost of stepping off the road - out, unless the
  lost attention or observability is priced back in elsewhere.

## D001 - secret-name fingerprint removed (2026-07-13)

Rules affected: ERC006 secret-arm (Go), JV008 (Java),
no-secret-in-report (JS), TBX009 (Python).

Decision: remove the identifier-name secret heuristic entirely. It
flagged a reporter argument whose identifier name contained a
substring from {token, password, key, secret, cookie}.

Rationale: out of scope (see Scope) - it inspects value content, not
error-handling shape, and it is undecidable from a name. It was also
the sole source of cross-engine divergence (four separate, unequal
implementations; only Go could exclude type names, and only via type
info) and of false-positive churn (`tokens`, `publicKey`, `TokenKind`
all matched by substring). No proven real catch across the consumer
history; real secret-leak prevention was done by header/body scrubbing
and review.

Kept - the other two arms of ERC006, structural, not name-based:

- user-input arm: a reporter argument may not carry raw `*http.Request`
  input (`r.URL.Path`, `r.Body`, `r.Header.Get`). Go only, where it is
  type-precise; its concern is telemetry-grouping hygiene (unbounded
  cardinality) plus incidental privacy. Other languages get grouping
  hygiene from the literal-dedupKey rule instead.
- dedupKey arm: the tier-1 capture call must carry a well-formed
  string-literal dedupKey (`area.suffix[:id]`).

Privacy still holds as a principle (no secret values in
message/tags/dedupKey) but is enforced by scrubbing and review, not by
a name lint.

## D002 - per-name fingerprints for direct panic (2026-07-17)

Library contract, moved to docs/report-contracts.md (id kept). Not a
lint rule; its boundary with ERC006 arm 3 is recorded there.

## D003 - concurrency-isolated capture in go/report (2026-07-13)

Library contract, moved to docs/report-contracts.md (id kept).

## D004 - runtime helper capture APIs are tier-1 reporters (2026-07-17)

Rules affected: TBX001 (python swallow), JV001 (java swallow), JV005
(exit), JV006 (double capture), and every rule sharing capture
recognition.

Decision: the runtime capture helpers' public capture APIs are
recognized as tier-1 reporters: a consumer's catch that hands the
caught error to one is credited with no `no-report` marker and no
`.tackbox/reporters` entry - adopting the blessed path costs zero
lint ceremony. Tier-1 recognition covers direct reporting verbs. The
capture set is error / warn / quiet / panic in each language's naming;
quiet skips only the user lane, so it is a capture and carries the
dedupKey-shape validation where the engine has it. notify is never a
capture - whether notify terminates a failure path is D006's
separately gated decision.

Recognition per language:

- Go: `go/report` by import origin.
- JS: `tackbox/report` by import origin.
- Python: `tackbox_report` by file-local import origin; mechanics and
  kill semantics in D010.
- Java: `nl.tsym.tackbox.report.Report` by source-only origin
  (package + class), the same machinery javalint uses for slf4j,
  System.Logger, and tier-2 declared reporters. A same-named Report
  from another package or the consumer's own file resolves to a
  different origin and is not credited. Report's methods are static,
  so a fully-qualified static call is a real capture;
  tier1-eligibility is not required.

Argument-flow is required everywhere: the caught error must reach the
call. Recognition only loosens - it credits more capture sites - so
it cannot introduce a swallow finding. JV006 counts a recognized
Report capture as a capture (report + rethrow is a double capture),
as it counts slf4j and declared reporters.

Scope unchanged (D001): capture-shape recognition, decidable from the
AST and imports, not value or content analysis.

## D005 - dedup rate-limits telemetry, never the user lane (2026-07-14)

Library contract, moved to docs/report-contracts.md (id kept): the
telemetry rate window, the never-suppressed user lane, and the
per-sink order live there.

## D006 - notify is a gated err-branch terminal (2026-07-15)

Rules affected: the swallow rules of every engine (ERC001, JV001,
TBX001, no-swallow-catch) gain a notify arm; new per-engine gate
rules; the double-capture family gains a double-lane arm.

Decision: a `notify` call (user lane only, no capture) is a valid
terminal for a failure path under three structural gates:

- argument-flow: the caught error must reach notify's arguments (the
  same machinery that credits a capture);
- narrowing: the notify path must be provably narrower than the
  failure branch itself. Java/Python: a narrow catch type - not
  Exception / RuntimeException / Throwable / Error / BaseException /
  bare. Go/JS (no typed catch): notify must sit under an additional
  condition inside the err-branch/catch; the complement path is still
  checked by the existing swallow rules.
- exclusivity (double-lane): notify plus any capture verb on the same
  path is a finding - error/warn already reach the user lane, so the
  pair double-shows the user.

An unconditional notify-only in a broad catch is a finding: it would
let everything route to toasts and blind the telemetry. Rationale:
gate strength is proportional to observability loss - notify drops
the only channel the operator sees, hence the hard gate; quiet keeps
telemetry and needs none (D004 amendment).

notify is never credited as a capture. It IS validated like one:
static literal msg (D007) and well-formed literal dedupKey (D008).

## D007 - user-lane msg must be a static literal (2026-07-15)

Rules affected: valid-error-report (JS, already enforced); new arms
in erclint, javalint, pyrules.

Decision: the msg argument of the user-lane verbs - error / warn /
notify - must be a static string literal in every language. msg is
what the user sees and what titles the issue; dynamic data belongs in
cause and tags. The length bounds (15-200) stay JS-only, where the
toast UX defined them. quiet and panic are exempt: quiet is
telemetry-only, panic takes a name, not a msg.

## D008 - literal dedupKey validation goes cross-language (2026-07-15)

Rules affected: ERC006 arm 3 (Go), valid-dedup-key (JS), TBX011
(Python), JV010 (Java).

Decision: every tier-1 verb call - error / warn / quiet / notify -
must carry a static string-literal dedupKey of the form
`area.suffix[:identifier]`, in all four engines. The key is the
Sentry fingerprint, the rate-limit bucket, and the user-lane
coalescing key (D005) - dedup stands on it in every lane, so its
validation cannot stay a Go/JS privilege. Python validates on
origin-resolved calls (D010).

The notify gate (D006) and the argument contracts (D007/D008) exempt
test files in every engine - Go `_test.go`, Java `src/test/`, JS
`*.test.* / *.spec.* / __tests__ / tests/`, Python `test_* /
*_test.py / tests/ / conftest.py` - tests legitimately use dynamic
keys (per-worker keys in concurrency tests). The test-skip rules keep
running in tests everywhere.

## D009 - suppression-marker reasons have a minimum length (2026-12-24)

Rules affected: the marker parsers of every engine (no-report /
parse-skip / nil-return / test-skip / check-skip / dup-ok markers).

Decision: a suppression marker's reason must be at least 10
characters after trimming. Non-empty was too cheap: `ok` / `todo`
passed as reasons. No keyword bans - a stop-word list is a content
heuristic with false positives (a todo-list app: the D001 lesson);
length is a structural nudge, and the substance is judged by review
and the approval gate. All languages require an approved `test-skip`
marker for a skip or expected failure. A reason in the framework's own
syntax can explain a missing test in the runner output but never enters
D011's marker inventory. Accepting it instead would bypass approval.

## D010 - Python tier-1 recognition by import origin (2026-07-17)

Rules affected: TBX001 (swallow credit), TBX010 (notify gate,
double-lane), TBX011 (reporter args) - every pyrules site that
recognized tier-1 verbs by bare name. Tier-2 declared reporters are
unchanged.

Decision: pyrules recognizes the tier-1 verbs (report_error /
report_warn / report_quiet / report_panic) and notify by file-local
import origin, not by name. A call counts only when it resolves,
through the module's own import bindings, to the tackbox_report
package:

- `from tackbox_report import report_error [as x]` binds the local
  name; `import tackbox_report [as tr]` binds the module, and
  attribute calls through it (`tr.report_error(...)`) resolve - calls
  a bare-name model cannot credit.
- Kill semantics (ruff's ordered-binding model): a later module-level
  rebinding of the bound name (def / class / assignment / any binding
  statement) or `del` kills the binding from that point; a function
  parameter or local binding shadows it inside that scope; a call
  before the import gets no credit. One source-order pass, position
  sensitive. A def in a try/except ImportError fallback kills too -
  the conservative direction: over-flag, never hide.
- `from tackbox_report import *` binds the five verbs (the exporter
  is our own fixed package, so the star is enumerable); a star import
  from any other module binds nothing and kills nothing - a clobber
  via a star re-export is an accepted, greppable residual.
- The resolver core is vendored from bandit (Apache-2.0, notice
  retained): the import alias map plus dotted-attribute resolution.
  The kill layer is ours, specified by ruff's binding kinds - no
  third-party per-file resolver ships the rebinding-kill semantics
  this rule stands on.

Consequences:

- No reserved names. A consumer's own module-level `def notify` (or
  report_error) is just a function: never credited, not gated by
  TBX010, not validated by TBX011. The de-facto call-site reservation
  D006-D008 introduced for bare `notify(...)` disappears.
- The shadow attack self-defeats: a local def named like a verb kills
  the binding, calls stop being credited, and the swallow rules fire
  on the silent catch. No def-site rule needed.
- TBX011's local-defs exemption is obsolete (origin resolution makes
  it precise) and is removed.

The tackbox_report package itself (a tackbox_report path segment,
`_is_owner_file`) self-credits: its own top-level defs of the verbs are
the origin, so internal routing keeps its swallow credit (D004's marker
retirement stands). The tackbox_report package self-credits only its
direct reporting verbs. TBX010/TBX011 do not bind the tackbox_report
owner; they constrain consumer call sites, while the package owns its
internal direct-reporting implementation. It builds its own dedup keys
by design - report_panic's `panic:<name>` fingerprint (D002) is a
package-internal construction, not a consumer call site. Consumer repos
never lint the installed package, so the segment rule is inert outside
this repo.

Tier-2 stays name-based (declared name + argument flow + dead-symbol
validation): origin for tier-2 would need module-path-to-file
resolution - Python's genuinely messy half (src layouts, namespace
packages, relative imports) - for names the consumer already declares
consciously in a user-gated file. Accepted residual gap: a same-named
def in another file still shadows a tier-2 name; the D004 caveat now
applies to tier-2 only.

Facades: a consumer module that re-exports helper verbs
(`from tackbox_report import report_error` in app/reporting.py)
breaks file-local tier-1 origin for its importers; the fix is
declaring the facade in `.tackbox/reporters`. Tier-2 validation
therefore loosens from "top-level def" to "top-level def or a
top-level import binding of the declared name". Plain assignments
stay invalid.

## D011 - suppression approval is a committed manifest (2026-12-14)

Rules affected: none. This is a `tackbox hook` / `tackbox lint`
contract; rule behavior and marker semantics are unchanged.

Decision: approval of a suppression marker is an explicit, versioned
record: one line in `.tackbox/approvals` per approved occurrence -
address plus exact marker text (identity schema: D014). The
invariant is bidirectional and the check is a pure function of the
tree: every marker in the tree's inventory must be covered by an
entry, every entry must match a live marker (an orphan is an error),
and a file that refuses scope resolution is reported as
unresolvable, never guessed. One predicate serves every surface:
folded into `tackbox lint`'s verdict (findings semantics, nonzero
exit - CI and `dev.py check` inherit the wall), the standalone
`tackbox approvals` subcommand (0 consistent / 2 inconsistent / 1
infra; `--draft` emits entry lines for uncovered markers and gates
nothing). These commands always cover the whole tree regardless of lint
scope - a scope-following CI check would be a bypass; the lint section
is always headed `approvals (whole tree):`. Agent hooks consume the same
predicate for session debt only, as specified in D020.

The approval act rides on the manifest itself: a full new text of the
manifest that adds a line draws the pre-edit ask, quoting the entry;
removals are free; a multi-entry addition draws one all-or-nothing ask
(the permission decision is per-edit and indivisible). A manifest edit
that is not a full new text, and deleting or moving the manifest, are
refused before they run: the ask must show exactly the lines that
land. Markers in code
are free text: planting one - Edit, sed, merge, anything - never
asks; it makes the tree inconsistent. `dev.py check` and CI report
that inconsistency statelessly, even after a commit made with
`--no-verify`. Hooks enforce only the session delta (D020). Checkout
or merge of a branch whose markers are covered by its own manifest
is silent - approvals travel with the tree.

The marker inventory (the check) is AST-precise - comment nodes whose
text matches the marker regex, so a lookalike inside a string literal
does not participate. The pre-edit gate parses no markers: it compares
the manifest's full new text line by line with the current file.

Rationale: approval inferred from events (HEAD position - committed
means approved - or hook-event sequences) re-asks about
approved-but-uncommitted markers and cannot see writes that bypass
the tool loop; an explicit record is consistent the moment the line
lands, needs no state, and puts every approval in the diff where
review reads it.

Residuals, named: (A1) the manifest records the claim of approval,
not proof of consent - a forged line is review's to catch, as a
loud, attributable diff; (A2) in permission modes that auto-approve
edits (`bypassPermissions`, possibly `acceptEdits`) the ask may not
surface - the line still lands as a visible diff, review owns as A1;
(A3) relocation of an approved marker within its scope (within the
file, for file-scope markers) is undetected - identity is
scope-grained, and a reason lying about its new context is review's
signal; (A4) an unapproved marker still suppresses its ordinary finding
until resolved - the approvals renderer carries its rule text, session
hooks constrain further edits (D020), and check/CI hold the tree gate;
(A5) the user's own terminal commits bypass agent hooks - CI owns them;
(A6) editing an anonymous body renames its
hash segment and re-asks everything beneath - over-ask by design;
(A7) engine-version drift can change resolved chains - the pin
(D015) plus fixtures make it a visible, reviewed bump; (A8) the
Svelte template HTML-comment marker suppresses within the whole
element that follows - wider than line-adjacent, accepted
deliberately.

## D012 - only lintable files' markers participate (2026-07-23)

Rules affected: none. A `tackbox hook` / `tackbox lint` contract;
engine dispatch is unchanged.

Decision: the marker inventory behind the approvals check (D011)
covers only files the engine dispatch would lint (extension match
plus the engine's own path filter, e.g. Go's testdata/ convention).
The Markdown chars marker is not a suppression (D017), so it is not in
the inventory. A marker in a
file no engine lints is dead text: nothing reads it, so it needs no
approval, and an entry for it would approve a no-op. An
attribute-excluded file (D016) is outside the source set entirely, so
its markers leave the inventory the same way and a manifest entry
addressing it orphans until removed. The `.tackbox/reporters` gate is
exempt from the predicate and stays unconditional - the file itself is
unlintable by design.

The predicate is evaluated against the current tree. Planting a
marker in a dead file (fixture.py.txt) is free and stays dead; the
move that brings it live (mv to fixture.py) puts it in the inventory
uncovered. Session hooks report the transition under D020, while
`dev.py check` and CI enforce the whole tree.

Fixture space thus needs no entries: Go analyzer fixtures (dropped
by the Go engines' path filter) and non-lintable fixture extensions
(java's .java.txt) are inert, while consumer tests (`_test.go`,
`src/test/`, `test_*.py`, `*.test.js`) are lintable, so their
markers need approval - test-skip suppression there is live. A
path-name exemption (a testdata/ segment) would be unsound wherever
an engine does lint such a path; lintability is sound by
construction, and it is the same predicate the lint dispatch itself
applies - one scope everywhere.

Residual, named: a tackbox release that widens an engine's file set
can turn dead markers live without a mutation event - that is our
own release review's job; files generated at runtime by tests are
outside a static model - escape-inventory tooling, not the gate, is
the net for both.

## D013 - tackbox escapes: the bypass surface in one command (2026-07-21)

Rules affected: none. This is the escapes-command contract; rules and
gates are unchanged.

Decision: `tackbox escapes` prints the repo's bypass surface as JSON
on stdout - the harness-agnostic interface. Entries: suppression
markers with their reasons, `.tackbox/reporters` declarations, notify
/ quiet call sites (each with file, line, and a context window of
surrounding source, default 3 lines, `--context N`), and one
`attribute-excluded` entry `{kind, file, attribute}` per set attribute
of every attribute-excluded file (D016). The scan covers the included
lintable files (the D012 predicate) plus the root `.tackbox/reporters`;
an excluded file's own markers are dead, so it surfaces only as its
`attribute-excluded` entries. Verb-site detection is textual per
language - an inventory may over-report, it is observability, not a
lint. The counts block includes an
`attribute-excluded` count of unique files. Total ordering over mixed
entries is pinned: sort key `(file, kind, kind-subkey)`, subkey
`(line, text)` for the line-bearing kinds and `(attribute,)` for
`attribute-excluded`. `--since <rev>` prints only entries new against
that revision by content identity (kind, file, text/attribute):
over-reports on moved code, never a silent drop; the baseline is
attribute-aware (attributes as of the rev via the seam's source
override, so a removed attribute re-activates its markers as new and an
unchanged attribute adds no noise), which needs git >= 2.40 - older git
is a named infra error on the `--since` path only. Exit 0 with entries
present - the inventory is not a gate; nonzero only for infra errors.

Rationale: the paved road is enforced by rules and gates; everything
that legitimately steps off it (a marker, a tier-2 declaration, a
quiet or notify lane choice) must be enumerable in one cheap command
that review tooling of any harness can consume.

## D014 - approval-manifest identity schema (2026-07-19)

Rules affected: none. The carrier-independent address schema behind
D011. All reads go through one provider seam
(`load_approvals(root)`); the committed file is the first backend,
not the contract - an external approval store would implement the
same schema and bring its own consent act.

Decision: an entry is
`<repo-relative path>#<scope-chain>: <exact marker text>`; without
`#<chain>`, the address is file scope (module-level code, Markdown
outside any heading). The exact marker text is the full
`keyword: reason` occurrence text; a changed reason is a different
entry. Multiplicity is repeated identical lines; document order
pairs the k-th occurrence with the k-th entry, and the tails beyond
the shorter side report as uncovered or orphaned.

A marker's scope is the innermost scope containing its byte
position; the gap between declarations belongs to the parent (a
comment line above a `def` addresses the parent). A chain joins
segments with `.`, innermost last. A segment is the declaration's
name; an anonymous scope contributes a content-hash segment
`<h1a2b3c4d>`: sha256 over the UTF-8 bytes of the anonymous body's
text with every maximal whitespace run collapsed to one ASCII space
and the ends stripped, lowercase hex, truncated to 8. The chain
continues through anonymous segments; named declarations inside
them keep their names.

Name synthesis: a Go method's receiver type
prefixes its name (`Server.Handle`); a JS/TS anonymous function
assigned directly in a `const`/`let`/`var` declarator takes the
variable's name. Rust `impl` segments use the target type and, for trait
implementations, the trait (D025). Java method segments carry a parameter-type
signature `name(int,int)`, normalized by whitespace collapse only -
types as written in source. Markdown chains are the heading outline
(ATX + setext, built by a level stack); fenced code is inert.
Same-name siblings of any kind disambiguate by a document-order
ordinal: the first keeps the bare name, the k-th is `name@k`.

Encoding is injective: within a segment the characters
`\` `.` `#` `:` `@` are backslash-escaped; within the path only
`\` `#` `:` are (dots stay literal). An entry line splits at the
first unescaped colon-space; the address splits at the first
unescaped `#`.

Svelte: the top-level script blocks are located by an html parse of
the file - never regex - and resolved as JS/TS per the `lang`
attribute with byte offsets mapped back; chains inside follow the
JS/TS rules. Markers outside script anchor at file scope; `<style>`
content takes no markers (no rule dispatches there). A file whose
language parse has ERROR nodes refuses resolution: its markers and
entries report as unresolvable, never guessed; for `.svelte` only
the extracted scripts' parse counts - ERROR nodes in the html
container parse are expected on every real component and exempt.

Named gaps: an anonymous-body edit renames the hash segment (D011
A6); inserting an earlier same-name sibling renumbers later
ordinals - accepted last-resort churn; Svelte snippet blocks are not
yet named scopes - file scope is the coarse address.

## D015 - outline engine: ast-grep, pinned, behind a seam (2026-10-27)

Rules affected: none. The tooling decision behind D014's scope
resolution.

Decision: scope outlines come from ast-grep 0.51.4. Host wheels depend on
`ast-grep-cli==0.51.4`; Android bundles the same version built from its pinned
crate because ast-grep-cli publishes no Android wheel. The canonical
executable is `ast-grep`, never the `sg` alias, which conflicts with the Linux
setgroups utility. It is invoked as a subprocess with `--json`
behind an internal contract: declarations and comments with ranges
per file, chain assembly in Python by range containment. Swapping
the engine is a local change; the manifest format encodes nothing
engine-specific. Per-language rule sets are strictly separate - a
kind unknown to a grammar zeroes the whole rule, so rule-set
validity is pinned by fixtures per language. Svelte is not an
ast-grep language and gets no custom grammar: the html container
parse plus script extraction (D014) covers it, and since ast-grep
does not recognize the `.svelte` extension (such paths silently
match nothing), Svelte content is always fed via stdin with an
explicit language. The pin makes resolution deterministic; a
version bump is a reviewed change (D011 A7). `tackbox doctor`
verifies presence and the pinned version.

Rejected: ANTLR - grammar decay across the five target languages,
10-30x Python runtime, build coupling, error recovery unfit for
dirty worktrees, v5 unready. py-tree-sitter with the language
pack - its Svelte grammar returns script content as raw_text (the
same two-phase work, no gain) and reintroduces per-platform grammar
binaries via a runtime download - more dependency and less
determinism.

## D016 - generated/vendored exclusion rides .gitattributes (2026-12-18)

Rules affected: none. A source-set / `tackbox lint` / `tackbox hook`
contract; rule behavior and marker semantics are unchanged.

Decision: a committed file carrying a generated or vendored git
attribute is excluded from the whole lint. The honored set is exactly
three - `linguist-generated`, `gitlab-generated`, `linguist-vendored`;
a path is excluded when `git check-attr` reports any as `set` or
`true`, while `false`, `unset`, and `unspecified` leave it in. No
other attribute participates. Resolution goes through
`git check-attr -z --stdin` over the candidate list (paths via stdin,
ARG_MAX-safe), never a manual pattern parse; it reads the worktree, so
untracked files resolve by path the same as tracked. Excluded files
leave the per-file engines' argv before dispatch and leave the marker
inventory (the D012 cascade); erclint still compiles a dispatched
mixed Go package whole and drops the excluded file's findings
post-run, while a compile break stays loud.

Rationale: generated code sometimes must be committed, its findings
are not fixable in the file (they are fixed in the generator), and a
marker cannot survive regeneration - the granular marker + manifest
channel physically cannot cover it. tackbox follows the declaration
that already lives in the git plane rather than adding a surface of
its own: `.gitattributes` has external consumers (host diff folding,
language stats), is reviewed in ordinary diffs, and should exist in a
repo with committed codegen regardless of tackbox - the same move as
the approvals manifest riding the Edit gate (reuse a controlled
channel, own nothing new). The outermost fix stays organizational and
out of scope: generated code should normally not be committed at all;
this serves the forced residue.

Rejected alternatives: a tackbox-own exclude surface
(`.tackboxignore`, config globs) - a new channel whose only consumer
is bypass, asserting nothing and checkable against nothing.
Generated-header verification (`DO NOT EDIT` / `@generated`
cross-check) - a heuristic, not verification: it dies on generators
that emit no marking, and "attribute without header" has no good
resolution. A provenance firewall (attr.tree / `GIT_ATTR_SOURCE`
detection, info/attributes and macro scans, carrier and index-state
preflights) - rolled back deliberately: tackbox is a guardrail, not a
security boundary (D011 A1), against the lazy agent every exotic path
is dominated by the accepted opaque-channel residual (R2), and the firewall's
false-positive surface (merge conflicts, sparse checkout) hit
legitimate work.

Guardrail doctrine, what replaced the firewall: sanitization over
detection - the check-attr subprocess runs with `GIT_ATTR_NOSYSTEM=1`,
`core.attributesFile` neutralized, `GIT_ATTR_SOURCE` dropped, and a
trailing `-c attr.tree=` (fixed semantics, verified on git 2.50.1: it
neutralizes any preceding `attr.tree`, which would otherwise redirect
reading to the committed tree and make an approved worktree edit
silently inert). Effect visibility over provenance proof - a
scope-local lint summary line counts excluded files in scope, `tackbox
escapes` lists the whole excluded population (the `attribute-excluded`
kind, D013), and an informational `tackbox doctor` section names the
local divergence conditions. The firewall's reproduced git behaviors
live on there as diagnostics, not as errors.

Named residuals: (R1) local-only attribute sources (`info/attributes`,
untracked or index-hidden carriers) make a local run diverge from a
clean-CI run in analyzable directions - local widening is local-green
CI-red (the wall holds, CI resolves from a fresh sanitized clone),
local narrowing is merely stricter than CI, a committed macro applies
identically both places; the doctor section names the sources, nothing
blocks. (R2) the pre-edit asks cover only the agent's file-edit tools,
with literal attribute names: a `.gitattributes` change must be a full new
text, compared with the current file; a bash or eval call that names a
`.gitattributes` outside plain reads is refused (D023), but a shell write that
does not name it, unenumerated MCP tools, checkout, and merge can add or widen
exclusion rules, the shell can write into excluded targets, and an Edit
referencing a pre-existing macro widens without the ask - by design (no second
manifest); the integrated change stays in the
commit/PR diff, the summary line and escapes name the population, and
review owns the rest (hosts collapse excluded diffs - reviewers must
expand them). A green check shows such a rule is in effect, not that the
owner approved it: only the ask or a review of the diff does. (R3) the
textual pre-edit comparison over-asks on lookalikes inside `.gitattributes`;
superset on literal names. (R4) host
attribute spellings drift; the honored set is pinned here - extending
it is a plan-level change, not an executor call.

## D017 - declared-charset conformance lane (2026-07-23)

Rules affected: the Markdown character rule, now MD-CHARS /
declared-chars; its semantics are inverted from the former strict-ASCII
default.

Decision: a Markdown file's character repertoire is checked only when the
file declares one, and the declaration widens nothing it does not name.
An `<!-- tackbox: chars=... -->` HTML comment within the first five lines
lists named character sets, comma-joined (union); with a marker present,
every codepoint in the file must fall in the always-allowed ASCII base
(U+0000-U+007F, the Markdown syntax alphabet) or in one of the declared
sets, else it is a finding. With no marker, the charset is not checked at
all - the pre-flip strict-ASCII default is gone.

Sets are named by repertoire, not by language (a set proves nothing about
the prose's language, so a language name would mislead): `ascii` (adds
nothing - its role is to declare the check with no extension), `cyrillic`
(the U+0400-U+04FF block), `punct` (typographic punctuation: em/en dash,
guillemets, ellipsis, curly and low quotes, NBSP). Russian prose declares
`chars=cyrillic,punct`; a grep-friendly zone declares `chars=cyrillic`. A
new set is one added entry on real need. Negation ("everything but X") is
unsupported: it breaks the allowlist model, and "almost anything goes"
asserts nothing.

Marker parsing: tokens are trimmed (a space after a comma is allowed); an
empty token, a duplicate set, an unknown set, a duplicate marker, or a
marker below the fifth line is an invalid declaration - a finding on the
marker itself, and the content charset is then not checked (no default to
fall back to; a broken declaration does not pass silently).

The marker strengthens the check rather than weakening it, so it is not a
suppression: it stays out of the marker inventory (D012), the approvals
manifest, the hook Pre gate, and `tackbox escapes` - it is not a bypass
and draws no approval. Named residual: removing a chars marker drops the
check silently for the linter; it is a visible diff and review's to own.

The style markdownlint preset (its `default: true` rule bank - line
length, heading style, and the rest) is off: it was scope picked up by
accident. The Markdown engine keeps only the four link-reference
built-ins (MD011, MD042, MD051, MD052) plus this charset rule; Markdown
and prose style are not enforced.

Formulation: ASCII base plus explicit per-document script declaration;
natural-language choice remains a review convention.

## D018 - document link integrity lane (2026-07-23)

Rules affected: a new Markdown rule, MD-LINK / link-integrity, alongside the
MD051 built-in.

Decision: a relative Markdown link or image target must exist inside the repo,
and a fragment into a target Markdown file must name a real anchor. The rule is
cross-file only - MD051 (enabled) already holds a file's own fragments. It is
fully offline: a target carrying any RFC3986 URI scheme
(`^[a-zA-Z][a-zA-Z0-9+.-]*:` - http, mailto, tel, data, ...) or an absolute
path is out of scope, and no external URL is ever resolved.

Existence is decided against a link-target inventory, not `fs.exists`: a link to
a gitignored file is broken in a clean clone, so it is a finding. The inventory
is built from the raw git listing before source-set filtering (which drops the
symlinks and gitlinks the inventory must record) and rides a list-file to the
wrapper. Its kinds:

- F: a source-set file, taken BEFORE attribute exclusion (D016) - an
  attribute-excluded file is a valid link target, since a target existing does
  not mean it is linted;
- L: a tracked symlink - its target exists, is not dereferenced, and its
  fragment is not checked;
- G: a gitlink root - a target under it is skipped.

A link to a directory is valid when the inventory holds any entry under that
prefix (hosts render such links). Anchor and target semantics follow the MD051 /
GitHub contract, not a private approximation: percent-encoded paths are decoded
before matching, a query before the fragment is dropped, and a target's anchors
are its heading slugs (the GitHub slugger, with the -1/-2 duplicate suffixes and
unicode headings - legal since the charset flip, D017) plus HTML `id=` /
`<a name=>` anchors, with `#top` always valid. markdownlint does not export its
fragment helper, so the slugger is ported and pinned by fixtures.

The wrapper (`tackbox-mdlint`, public on npm) takes `--link-targets-from` and
`--repo-root`, both mandatory - a call missing either is a usage error (exit 2).
There is no silent fall-back that drops the cross-file rule when the inventory
is absent, and no implicit root (cwd would break a call from a subdirectory; the
inventory's own directory is a temp dir). Both flags are an approved breaking
change to the bin, whose only caller is the tackbox CLI.

The Markdown engine is cacheable=False (the jscpd precedent): a per-file digest
cannot express the dependency on a target's content or the inventory's
composition, so it always re-lints - a warm cache never hides a target renamed
out from under a link.

There is no suppression for this lane: an escape is a semantically foreign
marker here, and a real need would be its own marker kind with the full
hook/approvals wiring, added by its own decision.

Named residuals: (L1) a submodule's contents are unverifiable from the
superproject - a target under a gitlink is skipped, not resolved. (L2) a scoped
run and the hook check a file's OUTGOING links against the whole-tree inventory
but do not re-check INCOMING links to an edited file (editing only b.md leaves a
now-dangling a.md -> b.md#old unseen); the authority is the full `dev.py check`
/ CI, which with cacheable=False always re-lints every Markdown file. (L3)
removing a link, like removing a target, is a visible diff review owns.

## D019 - callable-header duplicate pairs are filtered structurally (2026-07-25)

Rules affected: DUP001 and new DUP003. DUP002 and the existing Java file-header
special case are unchanged.

Decision: a jscpd clone pair is silently removed from DUP001 if and only if
both complete endpoints are wholly contained in reliably AST-derived,
half-open non-body callable-header zones. The zone begins at the first callable
token after external decorators or declaration annotations and includes
modifiers, names, generics, parameters, return/result/throws/where clauses,
and the required separator, body opener, arrow, or bodyless terminator. It
ends before the first body token. Containment is whole-zone and pair-level:
one contained endpoint never suppresses the other.

The automatic filter is not an escape: marker-free code emits no finding,
approval entry, escapes entry, count, or annotation in human, machine,
CodeClimate, or hook output. Missing or partial coordinates, empty or inverted
ranges, unsupported or ambiguous forms, parse results without a reliable
boundary, one-sided containment, and any endpoint reaching a body token remain
ordinary DUP001. Infrastructure failures in report parsing, AST extraction, or
the explicit same-run handoff fail loudly.

All syntax nested in the reliable header boundary is treated alike. Defaults,
destructuring, computed keys or callable names, and parameter or return
annotations can execute arbitrary logic and are still filterable when the
complete pair stays in headers. This false-clean residual is accepted in
exchange for one cheap structural boundary; Tackbox does not attempt purity or
effect analysis. Java declaration annotations that are interleaved after a
modifier make that callable zone-less because one contiguous interval cannot
exclude the annotation while retaining both modifiers; leading declaration
annotations remain external.

`dup-ok` remains the gated suppression for legitimate clones that survive
this filter. A direct-adjacent marker is DUP003 when it would suppress an
automatically filtered endpoint and is not also a candidate for any surviving
clone endpoint. Usage is accumulated across the complete report, and one
marker position yields at most one DUP003:

```text
DUP003: dup-ok is unnecessary for an automatically filtered callable-header pair
```

The diagnostic requires removing the marker and matching approval together.
There is deliberately no legacy grandfathering: an approved marker can become
red after an upgrade. `tackbox approvals` remains only the D011 consistency
checker, so marker plus matching entry can be consistent there while full
lint, check, and CI fail with DUP003. Marker without approval also gets the
existing uncovered-marker result; approval without marker gets the existing
orphan result. D028 covers other unused `dup-ok` markers.

Rationale: repeated callable contracts are language scaffolding, while a clone
that reaches even the first implementation token is still refactoring
pressure. Requiring both complete endpoints avoids turning a structural fact
on one side into a whole-pair exemption. Named residuals: executable header
logic can be filtered; coordinate or grammar uncertainty is false red; a clone
including an empty block's closing delimiter stays red; grammar drift can
change which forms have reliable zones; the same-run report/zone handoff has a
normal edit race; silent filtering has no operational inventory by product
choice.

## D020 - hooks enforce session debt, not existing tree debt (2026-12-27)

Rules affected: none. Marker semantics and the whole-tree approvals
consistency gates in `tackbox lint`, `tackbox approvals`, pre-commit, and CI
are unchanged.

Decision: a hook's session is the worktree difference from HEAD, including
staged changes and untracked files. Every line of an untracked file is
added; without HEAD, every source file is added. Session approvals debt is
an uncovered marker on an added line, an orphan on an added manifest line,
or an orphan whose matching marker was deleted from HEAD.
For repeated identities, unchanged occurrences consume approval capacity
before added lines; prepending a duplicate cannot shift new debt into HEAD.

Pre-edit/write checks the targets of each mutated repository independently.
It blocks the entire call if one repository has debt and any target there is
outside its fix set: whole marker or unresolvable files, files referenced by
orphaned approvals, and `.tackbox/approvals`. A call may repair debt in one
repository while editing a clean repository; debt never transfers across that
boundary. Edits within a fix set still pass through the existing approval gates
on the approvals manifest, reporters, git attributes, excluded files, and root
`dev.py`. The green pre path inventories changed files only; engines run only
for uncovered debt when a refusal needs its underlying rule text.

Post-edit/write reports lint findings on added lines and session debt for
the touched files. A post finding is a tool error after a mutation, never
a claim that the mutation was blocked. Bash, eval, and opaque channels run
no approvals checks after the call; before it, bash and eval text that names a
gate file passes only as plain reads (D023). An unknown post target keeps
its unverified-mutation warning, without an unrelated whole-tree check.

Engines retain suppressed findings with the original rule text, a
suppressed flag, marker kind, and marker line. These are not ordinary
diagnostics and do not affect lint output, exit status, or codequality.
Their sole presentation channel is the shared approvals renderer, matched
by file, marker line, and kind: one actionable line per inconsistency.
It names the suppressed rule, identifies an unused marker (D028), or asks
whether the marker is needed. It never prints an approval entry to copy.
Multiple rules suppressed by one marker share one line. Markdown code spans
are examples, not HTML-comment markers; an unclosed backtick run is literal.

Rationale: old inconsistencies belong to the tree gates. Attributing them
to every tool result trains agents to ignore feedback and falsely claims
to undo writes. The pre refusal stops unrelated edits while leaving a
human-gated route to repair the current debt. Commits do not approve
markers; they only change which debt belongs to the session. The tree gates
check consistency, not approval: a marker and a manifest line that agree pass
them whoever wrote the line. Owner approval is the pre-edit ask alone (D023).

## D021 - unused bindings are a mandatory lane (2026-10-10)

Rules affected: `@typescript-eslint/no-unused-vars` and
`no-unused-private-class-members` (JS/TS/Svelte), F401 /
`python-unused-import`, F841 / `python-unused-variable`, TBX012 /
`python-unused-private` (Python), ERC010 / U1000 and ERC011 / unusedparams
(Go), JV011-014 (Java).

Decision: the fixed bundle runs unused-binding checks for every consumer,
including tests, through the existing human, machine, CodeClimate, and hook
channels. Rule coverage is documented in the [Python reference](../py/README.md),
[Java reference](../java/README.md),
[Go reference](../go/README.md#unused-declarations-erc010), and
[JS/TS/Svelte reference](../js/README.md#rules). Python re-exports are declared
in `__all__`; redundant import aliases and strings recognized by TBX012 do
not exempt F401. Flake8 and pyflakes versions are pinned; changing either
is a reviewed rule change.

TBX012 checks whether module-private names are referenced in their own file;
it does not prove whole-program reachability. Candidates are module-scope
`_`-prefixed functions, classes, type aliases, single-name assignments, and
annotated assignments with values. Module scope includes control-flow bodies
but excludes function and class bodies. Imports belong to F401. Unpacking,
loop, with, except, walrus, and match targets, annotation-only declarations,
and dunders are excluded. Bare `_` is allowed as an assignment target, not as
a replacement name for a dead function, class, or type alias. Each name gets
one finding at its first binding. A recognized reference counts for every
binding of that name.

Loads, deletes, and augmented assignments count as uses without resolving
scope or control flow. References inside a declaration's own body or a type
alias's own value do not make that name used. Decorators, defaults,
annotations, bases, and class keyword arguments can establish a use.
Decorated declarations and classes with possible definition-time effects
count as used. The class check includes non-object bases, class
keywords, member decorators, global/nonlocal statements, non-literal field
values (including descriptors), calls in definition-time parts, and writes or
deletes through attributes or subscripts; nested class bodies are inspected.
Exact strings count only in explicit name-access positions (`getattr` and
related calls, `globals`/`vars` keys, and module-level literal `__all__` lists
or tuples, including concatenation and augmented assignment). Forward-reference
strings are parsed in annotations, explicit type aliases, `cast` type
arguments, and `TypeVar` bounds/constraints. Subscript slices parse bare
strings, type names, attributes, nested subscripts, and union-type operands,
not arbitrary expressions such as concatenation, lambdas, or conditionals.
Recognized `Literal` values and `Annotated` metadata are excluded; import
aliases are recognized. Comments, docstrings, and ordinary strings do not count.

A private name used by another production module loses its leading underscore;
an unused declaration is deleted while preserving assignment or
definition-time effects. Imports from tests do not establish production use.
Tests reset state in fixtures rather than through test-only production hooks.
`__all__` declares a production API, not permission to retain a test-only hook.
For object lifetimes, prefer an explicit owner to a discard binding; the
checks do not establish whether an unread binding keeps an object alive.

ERC011 checks parameters of unexported functions and methods, including blank
(`_`) and unnamed parameters when their signatures are not constrained. A
same-name declaration in a build-excluded file of the same package constrains
blank/unnamed parameters across builds; named parameters remain checked.
Its exclusions, argument-removal requirements, and JSON package-variant selection
are defined in the [Go rule reference](../go/README.md#unused-parameters-erc011).

Python parameters are not checked. Parameter names and callable signatures
are part of the API and may be required by frameworks, overrides, or access
to local variables through a frame. File-local analysis cannot establish
that a private callable has no external signature constraints, and Python
does not compiler-check parameter removal.

A naming convention applies only when a signature or binding form requires
an unused binding; otherwise the binding is removed. JS/TS/Svelte permit `_`
prefixes only on required unused parameters. A loop binding required by syntax
can use bare `_`; other declarations cannot use `_` as a discard name.
Optional caught bindings are omitted and unused array-destructuring targets
are replaced with holes. Object destructuring can omit unused keys when the
rest binding is used. Side-effect imports are binding-free. Java permits `_`
prefixes only for enhanced-for targets and try-with-resources bindings;
ordinary unused locals are reported regardless of name, including `_`,
`ignored*`, and `unused*`.
Discarded Java return values use a call without an assignment. Python locals
use only bare `_`, not an `_name` prefix; side-effect imports use
underscore-prefixed aliases on plain imports, not on from-imports or on `lazy`
imports, which never run while unused. Optional caught
bindings are omitted. Go uses the blank identifier for required bindings and
side-effect imports; an unconstrained private parameter is removed instead.
Java unnecessary imports are removed. Dead private declarations and members
have no name exemption. The lane has no suppression marker,
approval-manifest entry, opt-in, transition mode, or per-rule switch.

Rationale: abandoned bindings and omitted uses are structural concerns.
Existing language analyzers check reachability; Python's module-private check
uses references within one file and can run in the edit hook. Required-binding
conventions do not add another approval path.

Named gaps: TBX012 can miss shadowed loads, unreachable branches, rebindings,
mutually recursive dead groups, callees reached only from dead private code,
same-file test-function references, non-registering decorators, inert subclasses
of non-object bases, write-only augmented counters, unrelated-object name-access
strings, dictionary-key strings parsed as types, and non-protocol dunders.
Dynamic discovery is not resolved: nonliteral access can still produce a
finding, requiring a production API name. The class check does not prove
the absence of all definition-time effects. Pyflakes excludes public
module-level assignments and some loop and destructuring bindings.
Go's test-reference, build-configuration, and overlapping-rule limits are
documented in the [Go reference](../go/README.md#unused-declarations-erc010).
PMD retains framework and serialization exemptions and resolves only JDK
classes, not javalint's bundled libraries. Without a consumer classpath,
unused type and static wildcard imports are not diagnosed, but duplicate
and redundant imports are checked. JV013 does not report a method in two
uncertain cases. A private overload is kept when its declaring class has
another same-name method and the file contains a same-name, matching-arity call
whose PMD overload resolution failed or whose argument type is unresolved. When
PMD cannot resolve a method reference such as `Outer::method`, the methods of
that name declared in the class the reference names are kept, wherever the
reference stands; stock PMD keeps them only when that class directly encloses
the reference ([pmd#7579](https://github.com/pmd/pmd/issues/7579)). A dead
method can remain undiagnosed around such uncertain uses; fully resolved uses do
not hide dead methods. None of these checks proves reflective reachability.

The [hook contract](../docs/agent-hook.md) and [D020](#d020---hooks-enforce-session-debt-not-existing-tree-debt-2026-12-27)
define diff-scoped presentation. Pure deletions and whole-file writes lint
the whole file; replacements with nonempty additions can miss newly unused
declarations on untouched lines. Go package analysis can find an unused
sibling declaration that the hook's target and line filters omit.
`dev.py check` and CI are the full-source gate within the stated language
and build-configuration limits.

## D022 - returned Go error data establishes propagation (2026-10-10)

Rules affected: ERC001 and ERC002.

Decision: ERC001 and ERC002 credit an error returned directly or retained in
returned typed data, including composite values and pointers, nested and
embedded fields, slice elements, and generic fields after substitution. The
retaining slot must be assignable to `error`; concrete error implementations
and interfaces embedding `error` qualify. A visible typed carrier boxed to
`any` qualifies, but an `any`-typed error slot or opaque interface does not.

`fmt.Errorf` credits only error-typed operands selected by `%w`, including
explicit argument indexes. `errors.Join` and accumulated joins retain their
error operands. A successful `errors.As` target also counts until overwritten;
this trusts its error-chain contract rather than proving object identity.
Constructor calls, including external constructors and calls taking a typed
carrier as an argument or receiver, trust the constructor's preservation
contract only after that argument qualifies under the same carrier rules.
Available scalar-error helper bodies may supply conservative summaries.
Assignments before return follow the same rules. Discarded carriers,
overwritten fields or accumulators, and string-only error representations
do not qualify. Capture and suppression contracts are unchanged.

Rationale: returning diagnostic data or an accumulated error passes failures
to the caller; reporting inside a loop or changing a UI message's result type
is not required merely to establish propagation.

Named gaps: constructor and `errors.As` preservation are explicit trust,
not whole-program proof. Dynamic format strings and opaque interface values
are not inspected. Unknown mutation through calls, closures, asynchronous
work, or aliases can prevent recognition. Propagation does not prove that
the caller reports the error to a user or telemetry sink.

## D023 - hooks refuse bash and eval text that may write a gate file (2026-12-18)

Rules affected: none. A `tackbox hook` / `tackbox hook-protocol` contract;
marker semantics and the whole-tree gates are unchanged.

Decision: before a bash or eval call runs, the hook reads its text. A gate
name counts as a whole path component in any ASCII letter case -
`.tackbox/approvals`, `.tackbox/reporters`, the `.tackbox` directory as the
last component, before a glob, or before `.` components (`.tackbox/./.`), a
`.gitattributes` in any directory. Other files inside `.tackbox` and names
that merely contain a gate name (`backup.gitattributes`,
`.tackbox/approvals.bak`) are not gate files. In text the core and the JS
prefilters share one pattern, which takes any character but a name character
as a component's end, so eval code that opens `file@.gitattributes` names
`.gitattributes`. Eval code that names a gate file is refused. Shell text
that names one is parsed as Bash with `mvdan.cc/sh/v3/syntax`, linked into
erclint (`erclint -shell-syntax`), and passes only when the whole text is
plain reads: simple commands in lists and pipes, each a reader on a fixed
list or a read-only git subcommand, no word with a parameter expansion, a
command substitution, an arithmetic expansion, a process substitution or an
extended glob, no here-document, and no redirection but `<` naming a gate
file. That is not every Bash expansion: a glob, a tilde, and braces pass.
Simple commands without that syntax or a here-document that are not all
plain reads are refused for the gate files their words name, each word's
value read by the characters that end a path, a glob, an option value, or a
program token; only there is `file@.gitattributes` one file name. Anything
else that names one is refused without further analysis, text that does not
parse included; a parser that cannot run blocks the call as unverified. The
check reads text, not a repository, so it holds in every directory. The
refusal names the host's remedy: the file's full new text through the write
tool, or for Codex the owner by hand; a shell removal of a gate line is
refused like any write.
OMP, Codex, and Claude Code start the core only for text that names a gate
file; on Claude Code `tackbox-claude-hook` decodes the event before Python
starts, and before a call it denies a matched event it cannot decode and one
the started core does not answer.

What it guarantees: a hint, not a protection or a security boundary (D011
A1). It catches the ordinary ways an agent writes a gate file from a shell and
names the right route; deliberate tricks are out of scope. Owner approval
exists only as the pre-edit ask on the file tools. `dev.py check` and CI
establish that the tree is consistent - each marker covered by a manifest
line, each line by a marker - not that the owner approved the lines.

Rationale: the pre-edit ask is worth nothing while a shell call beside it
appends the same line silently. Reading these files is the common shell use,
so refusing every mention would cost too much; one positive rule over the
whole parsed text refuses every ordinary write in little code, and a false
refusal of an unusual read costs the agent one more call. erclint ships in
every platform wheel, so the parser adds no artifact. Code has no comparably
small read vocabulary, so eval is refused on the name alone.

Rejected alternatives: parsing shell by hand - a flat token stream loses which
word a substitution belongs to and which word a redirection targets; bashlex -
it rejects valid Bash and drops an unquoted here-document's substitutions from
its tree; tree-sitter-bash - it builds partial trees on errors, rejects
`${ ;}`, and has no Android wheel; `bash -n` - it reports syntax, not
structure; following names through expansions and refusing text that could
redefine a reader - it hunts deliberate tricks a hint need not catch.

Named gaps: (T1) a write that reaches a gate file without naming it - a glob,
a recursive search-and-replace, checkout, merge, apply, a script file, a name
built at run time - is not seen; the tree gates own its consistency. (T2) a
name split by quotes or escapes inside it (`.git''attributes`) or joined to
`-`, `+`, or `~` (`${f:-.gitattributes}`), and a path through `..` inside
`.tackbox` (`.tackbox/x/../approvals`), are not seen. (T3) false refusals:
gate-naming text that does anything besides plain reads (`cd`, `echo`,
`|| true`, `git push`, `[[ ]]`, a loop, a variable, a here-document such as a
commit message on stdin), `file@.gitattributes` in eval code or beside that
dynamic syntax, a read through a command off the list (`sed -n`, `find`),
any eval read, and a `.gitattributes` write in a repository without
tackbox. (T4) shell writes into excluded files and a root `dev.py` removal
through the shell stay unguarded: generators run in the shell, and every
check run names `dev.py`. (T5) the
reader list trusts its commands: programs a reader or git runs from its
options or configuration (`rg --pre`, `git -c`, a pager, an external diff,
hooks) and a reader the same text redirects through `PATH` are not inspected.
(T6) the text is read as Bash; another shell may read the same text
differently.

## D024 - engines from upstream, runtimes from the system, no republishing (2026-12-19)

Rules affected: none. A distribution decision: which executables run the
rules and where they come from.

Decision: tackbox publishes only its own code. The `tackbox` wheel carries
the CLI, the Go analyzers, `javalint.jar`, the rules, and the pins of the
third-party engines; it ships no third-party binary or package. Every
third-party engine runs at its exactly pinned version, fetched from its
upstream source on first use and verified by sha256 into a per-user store
keyed by the pin's digest: opengrep from its GitHub release (the Windows zip
with its DLLs), jscpd from its npm platform package, the npm packages of
`engines/vendor/package-lock.json` through `npm ci --ignore-scripts`, and
ast-grep through upstream's `ast-grep-cli` wheel. Runtimes and toolchains
come from the system when they fit: a PATH Node.js in
`^22.18.0 || >=24.0.0` runs the npm packages, else the pinned
nodejs.org build is fetched like an engine; installing the packages uses the
npm beside the chosen Node.js or on PATH, else that build's npm. Where
upstream ships no build for a platform (Android: Node.js, jscpd, ast-grep),
the system supplies it: Termux's Node.js and npm, and the pinned crates.io
crates built with the system Rust toolchain. A store entry is used only when
its record names its pin and its files are present, and every engine runs by
the absolute path tackbox resolved, so nothing falls back to a tool on PATH.
`TACKBOX_USE_INSTALLED=1` is the only way to run tools already on PATH
instead; it is never automatic, and tackbox prints each tool it then uses
with its version against the pin. The shipped license texts cover only the
libraries compiled into tackbox's own analyzers.

Rationale: republishing made tackbox the distributor of code it does not
change, with that code's license obligations, two PyPI projects and their
release pipeline, and a publish step between an upstream release and its
use. Pins and hashes keep the versions exact without any of that.

Named gaps: (G1) a first run needs network access to GitHub, nodejs.org and
the npm registry, and on Android crates.io; offline use copies a store that
`tackbox fetch` filled on the same platform (`TACKBOX_STORE`) or opts into
installed tools, and still needs tackbox's Python packages from a uv cache.
(G2) npm packages and crate dependencies are verified by their lockfiles'
hashes, not by a sha256 in the manifest. (G3) doctor checks a store entry
against the tree recorded at install; a change that rewrites that record too
goes unseen. (G4) Android's first run builds jscpd and ast-grep, which needs
`pkg install rust` and takes long. (G5) under `TACKBOX_USE_INSTALLED`,
findings follow the installed versions; the lint cache keys on them, the
approval manifest does not.

## D025 - Rust checks use syntax without a crate build (2026-12-24)

Rules affected: RS001-006 and DUP001-003 on `.rs` files.

Decision: use ast-grep for discarded Result values, empty general Err
branches, direct and conditional ignore attributes, silent parse defaults
and iterator adapters that drop errors.
A discard needs an `ok()` conversion, a direct standard filesystem call
(qualified or a visible `std::fs` module import), or an explicit Result
type. A general Err pattern binds a name, `_` or `..`; a guard or specific
error pattern is outside the rule. The adjacent standalone line marker is
`parse-skip` for defaults, `test-skip` for ignored tests, `check-skip` for
inline directives (D027) and `no-report` for other failures (D009, D011).
Rust modules, traits, implementations,
functions and closures participate in scope resolution. An `impl` contributes
its type or `<Type as Trait>`, retaining generic arguments and removing
whitespace within each name. Adding an implementation for another type
cannot renumber methods with the same name. Native ast-grep ignores cannot
silence the rules or remove markers. jscpd applies the common threshold and
marker policy; function and trait method headers use D019.

Rationale: these forms are visible in a single source file, including a new
file outside a Cargo project. The parser and duplicate detector already
ship with tackbox. Checking all wildcard assignments would mistake ordinary
non-Result values and already propagated errors for lost failures. A direct
parse default or Result filter loses errors without an explicit discard:
the caller receives a plausible value or an incomplete collection.

Named gaps: no type resolution, macro expansion, reporter checks or flow
analysis. Same-named methods and shadowed names can match; aliases, other
calls without an explicit Result type, macro-generated attributes and
nonempty handlers can go unchecked. Multiple blocks for the same type and
trait use the usual sibling ordinals (D014).

## D026 - frontend check suppressions require approval (2026-12-24)

Rules affected: `no-check-suppression`, `no-skipped-test` and
`no-focused-test` in JS, TS and Svelte. The frontend source set includes
both TypeScript module extensions, `.mts` and `.cts`.

Decision: require an adjacent `check-skip` marker for each ESLint or oxlint
disable directive, TypeScript suppression, Svelte ignore or coverage exclusion
listed in the [frontend rules](../js/README.md#rules). A template marker
covers only the next directive, not the enclosing element. Tackbox ignores
inline ESLint configuration even when the directive has approval. Skips,
conditional runs and expected failures require `test-skip` regardless of
in-call reasons. Static bracket names count like dot properties for test
modifiers. Conditional selections of a skip modifier count, as do calls
on inline test callback parameters, Mocha's bound `this` and Playwright's
`test.info()`. Destructured skip methods and nested node:test subtest
contexts resolve through the callback binding, not the name. Focus has no
exception. Both markers follow D009 and D011 and
appear in the D013 inventory.

Rationale: a reason in a comment or call alone bypasses review. A file can
lose type checks, a branch can leave coverage, and a test can stop running
or fail without making the suite fail. An expected TypeScript error can
assert a negative case or conceal an unrelated error. Neither a test path
nor the syntax proves which, so negative type tests also need approval.

Named gaps: directive syntax does not prove a tool runs or a condition holds.
One approved directive can affect a whole file. No project configuration,
test alias, separately declared callback, dynamic property or indirect
options analysis. A parameter of `test.each` can be arbitrary test data,
so it is not assumed to be a test context. Scope-grained
approvals do not bind the directive text itself (D011 A3).

## D027 - inline check suppressions require approval across languages (2026-12-24)

Rules affected: TBX013, ERC012, JV015, RS006, `no-check-suppression`,
`go-exit-in-recover` and the marker inventory.

Decision: require `check-skip` for lint, type-check, compiler warning,
coverage and scanner suppressions listed in the [language references](../docs/rules.md).
Match parsed comments, annotations and attributes, not source text. A
directive after other text still counts when the tool obeys it. The
standalone marker block ends immediately above the directive's first line,
even for a trailing comment. One directive consumes its marker. Reasons and
approvals follow D009 and D011. A native directive cannot silence tackbox:
flake8 ignores `noqa`, Go ignores staticcheck and Opengrep suppressions,
Java includes suppressed PMD findings, and ast-grep ignores cannot remove
findings or approval records. The ESLint contract is in D026.

Rationale: a switch at the site can remove the only check for a failure.
A native explanation is not in the approval inventory. Formatter switches
change layout, not which code gets checked.

Named gaps: the check recognizes syntax, not the project's enabled rules.
One comment, annotation or outer attribute can disable multiple checks.
Java matches annotation names without symbol resolution. Go follows the
native analyzer's build and file selection. Project configuration and
macro expansion are outside this rule.

## D028 - an unused suppression marker is an error (2026-12-27)

Rules affected: MARK001.

Decision: lint, codequality and the post-edit hook report
[unused markers](../docs/suppression.md#unused-markers-mark001) even if
approved. Compare the inventory (D011) with suppressed findings (D020)
only where the engines confirm coverage. Do not duplicate DUP003 or an
approval diagnostic. A cache hit must not hide an unused marker.

Rationale: a stale marker can silently suppress a future failure. A missing
finding alone is not proof: the rule may not have run.

Named gaps: coverage depends on the platform and Go build settings. Svelte
`//` markers matched as text (D014) may not be comments.
