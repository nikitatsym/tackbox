const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const { ESLint } = require('eslint')

const eslint = new ESLint({
  overrideConfigFile: path.resolve(__dirname, '../../eslint.config.preset.js'),
  allowInlineConfig: false,
})

async function check(filePath, lines, expected) {
  const [result] = await eslint.lintText(lines.join('\n'), { filePath })
  assert.deepEqual(result.messages.map(m => [m.ruleId, m.line]),
    expected.map(line => ['tackbox/no-check-suppression', line]))
}

test('ESLint and oxlint disables include trailing and whole-file directives', async () => {
  await check('app.js', [
    '/* eslint-disable */',
    '// eslint-disable-next-line no-console',
    'run() // eslint-disable-line',
    '/* oxlint-disable no-debugger */',
    '//oxlint-disable-next-line no-console -- debug output',
    'run() /* oxlint-disable-line no-console */',
    '/* eslint-enable */',
    '/* oxlint-enable */',
  ], [1, 2, 3, 4, 5, 6])
})

test('TypeScript scans triple slashes and the last line of a block, including type tests', async () => {
  await check('node/tests/types/schema_typing.ts', [
    '// @ts-nocheck',
    '/// @ts-ignore',
    '// @ts-expect-error: a path is not a byte array',
    'createSchema("file")',
    '/* @ts-ignore */',
    '/** reason',
    ' * @ts-expect-error */',
    'createSchema("file")',
    '// @ts-check',
  ], [1, 2, 3, 5, 6])
})

test('Svelte script, expression and template comments are distinct from markup text', async () => {
  await check('App.svelte', [
    '<script lang="ts">',
    '// @ts-ignore',
    'const label: string = "// @ts-ignore"',
    '/* svelte-ignore state_referenced_locally */',
    '</script>',
    '<!-- svelte-ignore a11y_autofocus -->',
    '<input autofocus value={label} />',
    '<button onclick={() => {',
    '// oxlint-disable-next-line no-console',
    'run()',
    '}}>svelte-ignore a11y_autofocus</button>',
    '<!-- mention svelte-ignore in prose -->',
  ], [2, 4, 6, 9])
})

test('scanner ignores are directives in scripts and markup', async () => {
  await check('Scan.svelte', [
    '<script>',
    '// nosemgrep: rule-id',
    'log("// nosemgrep") // NOSONAR',
    '/* ast-grep-ignore */',
    '</script>',
    '<!-- noopengrep -->',
    '<span>nosemgrep</span>',
  ], [2, 3, 4, 6])
})

test('scanner ignores may follow prose but lint and TypeScript directives must lead', async () => {
  await check('example.ts', [
    'run() // reason nosemgrep',
    '/* reason ast-grep-ignore */',
    '// reason NOSONAR',
    '/* reason v8 ignore start */',
    '// reason // oxlint-disable-next-line no-console',
    '/* reason eslint-disable */',
    '// reason // @ts-ignore',
    '/* reason istanbul ignore next */',
    'log("// reason nosemgrep")',
  ], [1, 2, 3, 4])
})

test('coverage exclusions, not the directives that resume counting', async () => {
  await check('branch.ts', [
    '/* istanbul ignore file */',
    '/* istanbul ignore else */',
    '// c8 ignore next 2',
    '/* v8 ignore start */',
    '/* v8 ignore stop */',
    '/* node:coverage disable */',
    '/* node:coverage enable */',
    '/* v8 ignore file */',
    '/* node:coverage ignore next 2 */',
  ], [1, 2, 3, 4, 6, 8, 9])
})

test('only the adjacent marker with a reason covers a directive', async () => {
  await check('main.ts', [
    '// check-skip: verify invalid arguments',
    '// @ts-expect-error',
    '// @ts-ignore',
    '// check-skip: short',
    '/* eslint-disable */',
    '// check-skip: callback signature supplied by vendor',
    'run() // oxlint-disable-line no-await-in-loop',
    '// check-skip: separated by whitespace',
    '',
    '// @ts-ignore',
  ], [3, 5, 10])
})

test('a wrapped marker covers one directive, not the next one', async () => {
  await check('main.ts', [
    '// check-skip: assert the input',
    '// rejects paths',
    '// @ts-expect-error',
    '// @ts-ignore',
    '// check-skip: assert the input',
    'run() // code breaks the comment block',
    '// @ts-ignore',
  ], [4, 7])
  await check('App.svelte', [
    '<!-- check-skip: handled by the enclosing -->',
    '<!-- keyboard controller -->',
    '<!-- svelte-ignore a11y_autofocus -->',
    '<!-- svelte-ignore a11y_click_events_have_key_events -->',
    '<input autofocus />',
  ], [4])
})

test('the direct preset ignores even a marked disable of a project rule', async () => {
  const project = new ESLint({
    overrideConfigFile: path.resolve(__dirname, '../../eslint.config.preset.js'),
    overrideConfig: { rules: { 'no-debugger': 'error' } },
  })
  const [result] = await project.lintText([
    '// check-skip: attach a debugger',
    '// when running locally',
    '// eslint-disable-next-line no-debugger',
    'debugger',
  ].join('\n'), { filePath: 'local.js' })
  assert.deepEqual(result.messages.filter(m => m.ruleId).map(m => [m.ruleId, m.line]), [['no-debugger', 4]])
})

test('strings, prose and lookalike names do not add findings beside a directive', async () => {
  await check('text.ts', [
    'log("// @ts-ignore", `/* eslint-disable */`, "// oxlint-disable-next-line")',
    '// Do not use @ts-expect-error or @ts-nocheck here.',
    '/* Examples: eslint-disable, oxlint-disable, c8 ignore next */',
    '// eslint-disablement',
    '// oxlint-disable-next-lineage',
    '/* @ts-ignore on the first line only\n * is not a directive here. */',
    '// @ts-ignore',
  ], [8])
})
