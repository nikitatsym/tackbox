# tackbox (JS / TS / Svelte)

ESLint plugin + browser and Node report helpers. Implements the
`error-reporting-and-coverage` and `error-handling-frontend` specs.

## Linting

The frontend rules run through the hermetic tackbox CLI, which bundles
ESLint, the parsers, and this plugin - no `npm install` is needed to
lint:

```bash
uvx tackbox@latest lint .
```

## Oh My Pi extension

The same npm package carries tackbox's Oh My Pi extension. Setup is in the
[README](../README.md#oh-my-pi), what it gates in the
[agent hook contract](../docs/agent-hook.md), and the development command
override in
[CONTRIBUTING.md](../CONTRIBUTING.md#oh-my-pi-against-a-working-tree).

## Direct ESLint integration

To wire the plugin into your own ESLint run instead, install it from
npm:

```bash
npm install --save-dev tackbox eslint
```

`@typescript-eslint/parser`, `@typescript-eslint/eslint-plugin`, and
`svelte-eslint-parser` ship as direct dependencies. The bundled preset
handles `.ts`, `.tsx`, `.mts`, `.cts`, `.svelte`, and `<script lang="ts">` blocks. Direct
flat-config integration registers both rule plugins:

```js
import tackbox from 'tackbox'
import tsPlugin from '@typescript-eslint/eslint-plugin'
import tsParser from '@typescript-eslint/parser'

export default [
  {
    plugins: { tackbox, '@typescript-eslint': tsPlugin },
    languageOptions: { parser: tsParser },
    linterOptions: { noInlineConfig: true },
    rules: tackbox.configs.recommended.rules,
  },
]
```

`noInlineConfig: true` ignores inline ESLint configuration for the whole
run. Even an approved `eslint-disable` cannot turn off a project rule in
that run. The bundled preset also sets this option. To let directives
control project rules, run the project's own ESLint configuration separately
from tackbox.

Run the bundled preset via the bin wrapper:

```bash
npx tackbox-eslint src/**/*.{ts,svelte}
```

## Rules

| Rule                               | Summary                              |
|------------------------------------|--------------------------------------|
| `tackbox/no-swallow-catch`         | catch must throw, report, or marker  |
| `tackbox/no-swallow-promise-catch` | .catch/.then rejection handler       |
| `tackbox/no-swallow-allsettled`    | allSettled result must read .reason  |
| `tackbox/no-console-error`         | banned; use `reportError`            |
| `tackbox/valid-error-report`       | static msg + cause + tags + dedupKey |
| `tackbox/valid-dedup-key`          | static `area.suffix[:identifier]`    |
| `tackbox/no-throw-and-report`      | catch: no throw+report, no cap+notify|
| `tackbox/no-broad-notify`          | notify must sit under a condition    |
| `tackbox/no-parse-fallback`        | JSON.parse catch must propagate err  |
| `tackbox/ts-rethrow-without-cause` | `throw new` in catch needs `{cause}` |
| `tackbox/ts-useless-catch`         | catch that only re-throws is a no-op |
| `tackbox/ts-exit-in-catch`         | no `process.exit` inside catch       |
| `tackbox/no-check-suppression`     | directives need `check-skip:`        |
| `tackbox/no-skipped-test`          | skips and expected failures need `test-skip:` |
| `tackbox/no-focused-test`          | banned `.only`/`f`-tests; no escape  |
| `@typescript-eslint/no-unused-vars` | unused imports, bindings, arguments |
| `no-unused-private-class-members` | remove dead private class members    |

Full constraints per rule:

- `no-swallow-catch` - `catch` must throw, call a reporter, or have
  `// no-report: <reason>` above the `try`.
- `no-swallow-promise-catch` - a promise rejection handler must throw,
  call a reporter, call the enclosing `new Promise(...)` executor's
  reject parameter (structural resolution, not the name), return the
  caught error object itself (`e => e` - the rejection-to-value idiom;
  wrapper objects stay refused), or carry the marker. The handler is
  `.catch(onErr)` or the second argument of `.then(onOk, onErr)`
  (`.then(onOk)` alone propagates the rejection and is not checked).
- `no-swallow-allsettled` - every `Promise.allSettled` call needs at
  least one `.reason` access in the enclosing function, or the rejected
  outcomes are silently dropped (`allSettled` never rejects, so a
  discarded result is the quietest swallow). Passing the result whole
  to a helper is opaque and counts as a swallow. Escape with a
  `// no-report: <reason>` marker above.
- `no-console-error` - `console.error` is banned; use `reportError`.
- `valid-error-report` - static 15-200 char msg, cause non-null,
  tags non-empty, dedupKey required. `notify` shares the
  `(msg, cause, tags, dedupKey)` shape and is validated the same way
  (D007), though it is never credited as a reporter.
- `valid-dedup-key` - dedupKey must be a static literal in
  `area.suffix[:identifier]` form; `notify`'s dedupKey too (D008).
- `no-throw-and-report` - a `catch` may not both throw and report; nor
  may one path both capture and `notify` (D006 double-lane -
  error/warn already reach the user lane, so the notify double-shows).
- `no-broad-notify` - a `notify` carrying the caught error may
  terminate a `catch` only when it sits under an additional condition
  (an `if`/`switch` inside the catch); an unconditional notify as the
  sole handling routes every error to a toast and blinds telemetry. The
  complement stays covered by `no-swallow-catch`; a `// no-report:`
  marker above the `try` suppresses.
- `no-parse-fallback` - a `try` containing `JSON.parse` must propagate
  the parse error on every `catch` path: `throw` the caught error
  object, or return a Result boundary carrying it (`return { ok: false,
  cause: <err> }` when the enclosing function returns Result/Attempt). A
  fallback value, a stringified rethrow, or report-and-continue swallows
  it (report + fallback is still a finding). Escape with a
  `// parse-skip: <reason>` marker above the `try`.
- `ts-rethrow-without-cause` - `throw new X(...)` in a `catch` must
  pass `{ cause: <caught> }` to preserve the stack chain.
- `ts-useless-catch` - a `catch` whose only statement re-throws the
  caught error is a no-op wrapper; remove the try/catch.
- `ts-exit-in-catch` - `process.exit(...)` inside a `catch` masks the
  exception; let it propagate.
- `no-check-suppression` - flags `eslint-disable` and `oxlint-disable`
  (including `-line` and `-next-line`), `@ts-ignore`, `@ts-nocheck`,
  `@ts-expect-error`, `svelte-ignore`, and coverage exclusions for Istanbul,
  c8, V8 and `node:coverage`, plus
  [scanner ignores](../docs/suppression.md#inline-directives). Only directive comments count, not strings or
  mentions in prose. Negative type tests need approval too: the compiler
  checks for *an* error, not necessarily the intended one. Place
  `// check-skip: <reason>` in the comment block directly above each
  directive, or `<!-- check-skip: <reason> -->` above a Svelte template directive.
  [Approval example](../docs/suppression.md#markers).
- `no-skipped-test` - `skip`, `todo`, `skipIf`, `runIf`, `fixme`, `fail`,
  `fails` or `failing` in a chain rooted at bare `it`, `test` or `describe`,
  and bare `xit`, `xdescribe` or `xtest`. Chained forms report once, on
  the inner call. Conditional choices such as `cond ? describe : describe.skip`
  count too. The rule checks `skip` and `todo` on the context parameter of
  an inline test or node:test subtest callback, including destructured
  bindings such as `({ skip: omit }) => omit()`, Mocha's `this.skip()` in a
  `function` callback,
  Playwright's `skip`, `fixme` and `fail` on the second callback parameter
  or `test.info()`, and node:test `skip` or `todo` options in an object
  literal (`false` is not a skip). It does not infer context from a variable
  name, a separately declared callback, a data parameter of `test.each`, or
  unrelated objects such as `queue.skip()`.
  Put an approved `// test-skip: <reason>` above the statement. Neither
  a condition nor a reason in the call replaces approval.
- `no-focused-test` - a `.only` in a chain rooted at bare `it` / `test` /
  `describe` (`it.only`, `describe.only`, `test.only.each(...)(...)`), or a
  bare `fit` / `fdescribe` / `ftest`, disables the rest of the suite. No
  escape hatch; the focused test must be removed.
- `@typescript-eslint/no-unused-vars` - unused imports and local bindings,
  trailing unused positional arguments (`args: after-used`), and caught
  errors are findings. References in Svelte markup count as uses.
  TypeScript-only bindings follow the TypeScript ESLint analyzer, not the
  JS core rule.
- `no-unused-private-class-members` - unused `#private` fields and methods
  must be removed.
- `no-restricted-syntax` - bare `_` declaration names are reserved for
  required for-of and for-in loop bindings. Other variables, functions,
  classes, type aliases, interfaces, and enums must not use that discard
  name. Optional catches omit the binding; unused array elements use holes.

Required-binding naming conventions, side-effect imports, and the
no-suppression policy are defined in
[D021](../rules/DECISIONS.md#d021---unused-bindings-are-a-mandatory-lane-2026-10-10).

### Svelte template markers

`svelte-eslint-parser` drives `.svelte` files; the `//` marker form
works inside `<script>` blocks and `{...}` expressions exactly as in
plain JS/TS. The template adds one form - an HTML comment
immediately above an element:

```text
<!-- no-report: inline handler failure is tolerated here -->
<button onclick={...}>go</button>
```

Except for `check-skip`, which covers only the next directive, the HTML
marker suppresses a marker-honoring rule's finding anywhere inside that
element - element-wide on purpose, since an inline handler can span
lines (D011 A8) - and stops at the element boundary: following
siblings still report. Recognition reads the enclosing element's
preceding `SvelteHTMLComment` sibling; `/* ... */` block comments
are never markers.

The wrapper's `--machine` output retains suppressed findings with the
same rule text plus `suppressed`, `marker_kind`, and `marker_line`.
Human ESLint output and its exit status ignore them. Only the shared
approvals renderer presents them (D020 in
[../rules/DECISIONS.md](../rules/DECISIONS.md)). A `{"checked": path}` line
marks each linted file for the
[unused marker check](../docs/suppression.md#unused-markers-mark001).
A parse failure yields `tackbox/syntax-error` where the parser stopped instead.

## Markdown

The CLI also lints `.md` files through `tackbox-mdlint`, a thin markdownlint
wrapper. The style preset is off; only the link-reference built-ins (MD011,
MD042, MD051, MD052) plus two tackbox rules run:

- `declared-chars` (MD-CHARS) - a file's character repertoire is checked only
  when it declares one with `<!-- tackbox: chars=... -->` (D017).
- `link-integrity` (MD-LINK) - a relative link or image must resolve to an
  existing in-repo target, and a `#fragment` into a target `.md` must name a
  real heading slug or HTML anchor (D018). Cross-file only; MD051 holds a
  file's own fragments. Fully offline: any URI scheme or absolute path is out
  of scope.

The link rule needs the whole-tree set of valid targets, so the bin takes two
mandatory flags - a call missing either is a usage error (exit 2):

```bash
tackbox-mdlint --repo-root <dir> --link-targets-from <list-file> \
  [--files-from <list-file>] [files...]
```

- `--repo-root <dir>` - the repository root; linted files and targets are
  normalized to it, so a call from a subdirectory resolves correctly.
- `--link-targets-from <list-file>` - the link-target inventory (below).
- `--files-from <list-file>` - the files to lint, one per line (additive to
  positional paths; keeps the spawn under ARG_MAX).

The inventory list-file is LF-terminated, one `<kind>\t<path>` per line, paths
repo-relative:

- `F` - a linkable file (a source-set file, before generated/vendored
  exclusion: existence is not linting).
- `L` - a tracked symlink; its target exists but is not dereferenced and its
  fragment is not checked.
- `G` - a gitlink (submodule) root; a target under it is skipped.

The tackbox CLI builds this inventory from the git listing and passes it in.

### Declared charset

MD-CHARS is opt-in and declaration-driven. With no marker, the charset
is not checked. One HTML comment on one of the first five lines turns it
on and names the allowed sets:

```text
<!-- tackbox: chars=cyrillic,punct -->
```

With a marker present, every codepoint must be in the always-allowed
ASCII base (U+0000-U+007F) or in one of the declared sets; anything else
is a finding. The sets are named by character repertoire, not language:

- `ascii` adds nothing (it declares the check with no extension);
- `cyrillic` adds the Cyrillic block U+0400-U+04FF;
- `punct` adds em/en dash, guillemets, ellipsis, curly and low quotes,
  and NBSP.

Sets are comma-joined and unioned; a space after a comma is fine
(`chars=ascii, cyrillic`). The marker is not a suppression: it draws no
approval and does not appear in the escapes inventory. An invalid marker
(an unknown set, an empty list, a duplicate set, a duplicate marker, or a
marker past the fifth line) is itself a finding, and the content charset
is then not checked.

## Reporter recognition

A call counts as a reporter only when its callee resolves to one of the
reporter names imported from `tackbox`, `tackbox/report/browser`, or
`tackbox/report/node` (tier-1), or to a function declared in a repo-root
`.tackbox/reporters` file (tier-2). A bare identifier that merely shares
the name is not trusted.

Names: `reportError`, `reportWarn`, `reportQuiet`, `reportApiError`,
`reportLayerError` (4-arg form: msg, cause, tags, dedupKey) and `reportSynth`,
`reportSynthError` (3-arg form: msg, tags, dedupKey).

`notify` (user lane only) is resolved through the same origin gate but
is deliberately not a reporter name: it never credits a swallow as a
capture. `no-broad-notify` gates it, and `valid-error-report` /
`valid-dedup-key` validate its msg and dedupKey.

Tier-1 covers named, renamed, and namespace-member imports and the CJS
`require(...)` destructure and namespace forms of both report paths, in
JS, TS, and Svelte files. The report modules have no default export, so
a default-import member is not a reporter. The strict argument contracts
(`valid-error-report`, `valid-dedup-key`) apply to tier-1 calls; declared
sinks carry only the argument-flow contract (the caught error must flow
into the call).

`.tackbox/reporters` lines are `file#function: reason`. The `tackbox`
CLI parses and validates the file. When you consume this ESLint plugin
directly (without the CLI), populate `settings.tackbox.reporters` (a
list of `"file#function"` strings) in your own config; symbol
validation is the CLI's responsibility and is not performed in that
mode.

## Report helpers

Two runtime variants share one API and the cross-language runtime contract
in [`../docs/report-contracts.md`](../docs/report-contracts.md): sink
ordering, the never-suppressed user lane, the per-`dedupKey` capture rate
window, per-name panic keys, and per-capture scope isolation.

| Import path              | Runtime           | Sentry SDK (peer)          | User lane                       |
|--------------------------|-------------------|----------------------------|---------------------------------|
| `tackbox/report/browser` | browser, WebView  | `@sentry/browser` ^11.12.0 | `tackbox:error` event on window |
| `tackbox/report/node`    | Node              | `@sentry/node` ^11.12.0    | `setNotifier` callback          |

Both modules are ESM and ship TypeScript declarations. A CommonJS consumer
`require()`s the same module (Node `require(esm)`, unflagged in every Node.js
the package supports, `^22.18.0 || >=24.0.0`; bundlers resolve it themselves),
so a mixed ESM/CJS app shares one module instance and one rate window. The SDK
is an optional peer dependency: install the one your variant imports next to
`tackbox`.

```bash
npm install tackbox @sentry/browser   # client
npm install tackbox @sentry/node      # server
```

### Browser

```ts
import { init, reportError } from 'tackbox/report/browser'

init({
  dsn: import.meta.env.VITE_SENTRY_DSN || '',
  release: import.meta.env.VITE_VERSION,
  verify: true,         // confirm connectivity at startup
})

window.addEventListener('tackbox:error', e => showNotice(e.detail))

try {
  await fetchSomething()
} catch (err) {
  reportError('failed to fetch projects from API', err, { area: 'projects' }, 'projects.fetch')
}
```

The user lane is the `tackbox:error` CustomEvent, dispatched on `window` by
every verb except `reportQuiet`. The declarations add it to
`WindowEventMap`, so `e.detail` is typed as a `Notice`. Without a window
(SSR, a worker) the user lane is a no-op and capture still runs.

### Node

```ts
import { init, setNotifier, reportError, flush } from 'tackbox/report/node'

init({ dsn: process.env.SENTRY_DSN || '', release: process.env.APP_VERSION, environment: 'prod' })
setNotifier(notice => sessions.broadcast(notice))

// ... on shutdown; capture is asynchronous:
await flush(2000)
```

Node has no window event, so the user lane is one registered notifier,
the shape the Go, Python, and Java helpers use; `setNotifier(null)`
clears it, and anything else that is not a function is a `TypeError`.
The notifier receives each `Notice` synchronously on the reporting
caller's stack, before the capture gate; with none registered the user
lane is a no-op. A notifier that throws, or returns a promise that
rejects, never reaches the caller: the failure is captured on the quiet
lane as `report notifier failed` under dedupKey `report.notifier`.

### Shared behavior

A `Notice` carries `{ msg, cause, tags, dedupKey, level }`; `level` is
`error`, `warning`, `notice` (`notify`), or `fatal` (`reportPanic`). The
app renders it and coalesces on `dedupKey`.

Empty DSN: `init` logs a WARN (suppressible via `silentMissing`) and
stays log-only. `init({ verify: true })` sends one healthcheck event with
`fingerprint: ["report.startup"]` and flushes; glitchtip groups all
startups under one issue, no spam. `init` turns the SDK's default
integrations off and adds only the linked-errors integration and
`opts.integrations`: a capture is `Error(msg)` carrying the caught error
as its linked cause, and the SDK hooks no global handler.

A user-lane sink that calls a report verb on the same stack would loop. A
re-entrancy guard skips the nested dispatch and logs locally instead; the
nested call still logs and captures, and sequential dispatches are
unaffected. In the browser the platform opens this loop by itself: the
DOM routes a throwing `tackbox:error` listener to `window.onerror`, not to
`dispatchEvent`, so the helper cannot capture that failure, and an
app-owned global handler turns it back into `reportError` on the same
stack. A `window.dispatchEvent` that itself throws is captured like a
failed Node notifier.

### Global handlers

The helper installs no process-global hook. To route uncaught errors and
promise rejections into the report lane, the app owns the listeners:

```js
window.addEventListener('error', e => {
  reportError('uncaught global error', e.error || e.message,
    { source: 'window.error' }, 'global.uncaught')
})
window.addEventListener('unhandledrejection', e => {
  reportError('unhandled promise rejection', e.reason,
    { source: 'window.unhandledrejection' }, 'global.unhandled')
})
```

```ts
process.on('unhandledRejection', reason => {
  reportError('unhandled promise rejection', reason,
    { source: 'process.unhandledRejection' }, 'global.unhandled')
})
process.on('uncaughtException', async err => {
  reportPanic('process', err)
  await flush(2000)
  process.exit(1)
})
```

## Bundled API

- `init(opts)`, `flush(timeout)`, `verify(timeout = 3000)`, `isReady()`
- `reportError(msg, cause, tags, dedupKey)` - log + user lane + capture
- `reportWarn(msg, cause, tags, dedupKey)` - log + user lane + capture
- `reportQuiet(msg, cause, tags, dedupKey)` - log + warning-level capture,
  no user lane (background / self-healed / degraded-with-fallback)
- `notify(msg, cause, tags, dedupKey)` - log + user lane only, no capture
  and no rate-window state touched (an expected environmental fault, e.g.
  the user lost connectivity)
- `reportSynthError(msg, tags, dedupKey)`
- `reportPanic(name, recovered)`
- `setNotifier(fn | null)` - `tackbox/report/node` only

Types: `InitOptions`, `Notice`, `NoticeLevel`, `Tags`, and (Node)
`Notifier`.
