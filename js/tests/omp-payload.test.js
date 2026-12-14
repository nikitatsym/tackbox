const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')

const { normalize, normalizeResult, normalizeApplyPatch } = require('../omp/payload')
const { fakeHost } = require('./omp-fake-host')

const CWD = path.resolve(path.sep === '\\' ? 'C:/repo' : '/repo')

// diffLineRuns('a\nb\nc\n', 'a\nx\ny\nc\n') on OMP 19.6.1.
const REPLACED_B_WITH_X_Y = [
  { count: 1, added: false, removed: false },
  { count: 1, added: false, removed: true },
  { count: 2, added: true, removed: false },
  { count: 2, added: false, removed: false },
]
// diffLineRuns('a\nb\nc\n', 'a\nc\n') on OMP 19.6.1.
const REMOVED_B = [
  { count: 1, added: false, removed: false },
  { count: 1, added: false, removed: true },
  { count: 2, added: false, removed: false },
]

function abs(rel) {
  return path.resolve(CWD, rel)
}

function target(rel, op, expectedPresent, fields = {}) {
  return { path: abs(rel), op, expectedPresent, ...fields }
}

function moveId(source, destination) {
  return JSON.stringify([abs(source), abs(destination)])
}

function inspected(paths, fileOps = []) {
  return fakeHost(() => ({ paths, fileOps }))
}

function edit(input, host, mode = 'replace') {
  return normalize('edit', input, CWD, host, mode)
}

function result(details, isError = false, toolName = 'edit', host = fakeHost()) {
  return normalizeResult(toolName, details, {}, CWD, isError, host)
}

test('a move destination OMP names only in its file operations is a target', () => {
  const pair = moveId('a.js', '.gitattributes')
  const host = inspected(['a.js'], [{ kind: 'move', path: 'a.js', to: '.gitattributes' }])
  assert.deepEqual(edit({ input: '*** Begin Patch\n' }, host, 'apply_patch').targets, [
    target('a.js', 'move', false, { moveId: pair }),
    target('.gitattributes', 'move', true, { moveId: pair }),
  ])
})

test('only the inspector of the resolved edit mode names files', () => {
  const text = '# .gitattributes\nChange as in\n[doc.md#ABCD]\nPUT 1.=1:\n+y'
  const host = fakeHost(
    (mode, args) => ({ paths: mode === 'hashline' && args.input === text ? ['doc.md'] : [], fileOps: [] }),
    { magicPaths: input => (input === text ? ['.gitattributes'] : []) },
  )
  assert.deepEqual(edit({ input: text }, host, 'magic').targets, [target('.gitattributes', 'edit', true)])
  assert.deepEqual(edit({ input: text }, host, 'hashline').targets, [target('doc.md', 'edit', true)])
  assert.match(edit({ input: text }, host, 'future').failure, /"future" edit mode/)
  assert.match(edit({ path: 'a.js' }, host, 'magic').failure, /described \(magic\) edit with no string input/)
})

test('a delete, a bracketed path, and internal URLs map from OMP inspection', () => {
  const host = inspected(['[.tackbox/approvals]', 'local://notes.md', 'b.js'], [{ kind: 'delete', path: 'b.js' }])
  assert.deepEqual(edit({ input: 'x' }, host, 'hashline').targets, [
    target('b.js', 'delete', false),
    target('.tackbox/approvals', 'edit', true),
  ])
  assert.deepEqual(edit({ input: 'x' }, inspected(['local://notes.md']), 'sloppy'), { tool: 'edit', targets: [] })
})

test('an edit OMP finds no file in is refused as a malformed input, not steered to write', () => {
  assert.deepEqual(edit({ input: 'x' }, inspected([]), 'sloppy'), {
    refusal: "tackbox: OMP's sloppy parser finds no file in this edit; fix the edit input.",
  })
})

test('write sends its full text and says when OMP would rewrite it', () => {
  const plain = normalize('write', { path: 'a.js', content: '' }, CWD, fakeHost())
  assert.deepEqual(plain.targets, [target('a.js', 'write', true, { content: '' })])
  const prefixed = normalize('write', { path: 'a.js', content: '1:x\n' }, CWD, fakeHost(undefined, { rewrites: () => true }))
  assert.deepEqual(prefixed.targets, [target('a.js', 'write', true, { content: '1:x\n', hostRewrites: true })])
  for (const raw of ['local://notes.md', 'bundle.zip:inner/a.js']) {
    assert.deepEqual(normalize('write', { path: raw, content: 'x' }, CWD, fakeHost()).targets, [])
  }
  assert.match(normalize('write', { path: 'a.js' }, CWD, fakeHost()).failure, /no string content/)
  assert.match(normalize('write', { path: 'a.js', content: null }, CWD, fakeHost()).failure, /no string content/)
})

test('a replacement lints the lines OMP landed; without both snapshots or new lines, the whole file', () => {
  const host = fakeHost(undefined, {
    lineRuns: (before, after) => (after === 'a\nx\ny\nc\n' ? REPLACED_B_WITH_X_Y : REMOVED_B),
  })
  const replaced = result({ path: 'a.js', op: 'update', diff: 'd', oldText: 'a\nb\nc\n', newText: 'a\nx\ny\nc\n' }, false, 'edit', host)
  assert.deepEqual(replaced.targets, [target('a.js', 'edit', true, { addedLines: [2, 3] })])
  const removed = result({ path: 'a.js', op: 'update', diff: 'd', oldText: 'a\nb\nc\n', newText: 'a\nc\n' }, false, 'edit', host)
  assert.deepEqual(removed.targets, [target('a.js', 'edit', true)])
  const pruned = result({
    perFileResults: [{ path: 'big.js', op: 'update', diff: '', snapshotsPruned: true }],
  }, false, 'edit', host)
  assert.deepEqual(pruned.targets, [target('big.js', 'edit', true)])
})

test('a per-file failure or an unchanged update lands nothing, whatever the aggregate says', () => {
  const normalized = result({
    perFileResults: [
      { path: 'landed.js', diff: '@@\n-a\n+b\n', op: 'update' },
      { path: 'failed.js', diff: '', isError: true, errorText: 'no match' },
      { path: 'same.js', op: 'update', diff: '', oldText: 'same\n', newText: 'same\n' },
    ],
  })
  assert.deepEqual(normalized.targets, [target('landed.js', 'edit', true)])
  assert.deepEqual(result({ op: 'update', diff: '' }).targets, [])
})

test('result details map write paths, created files, delete, and move from OMP', () => {
  assert.deepEqual(result({ resolvedPath: abs('w.js') }, false, 'write').targets, [target('w.js', 'write', true)])
  assert.deepEqual(result({ path: 'n.js', op: 'create', diff: '+x' }).targets, [target('n.js', 'write', true)])
  assert.deepEqual(result({ path: 'gone.js', sourcePath: 'gone.js', op: 'delete' }).targets, [
    target('gone.js', 'delete', false),
  ])
  const pair = moveId('from.js', 'to.js')
  assert.deepEqual(result({ path: 'to.js', sourcePath: 'from.js', op: 'update', move: 'to.js' }).targets, [
    target('from.js', 'move', false, { moveId: pair }),
    target('to.js', 'move', true, { moveId: pair }),
  ])
})

test('a failed result reports only what landed', () => {
  assert.deepEqual(result(undefined, true), { tool: 'edit', targets: [] })
  assert.deepEqual(result({ diff: '', errorKind: 'no_match' }, true).targets, [])
  assert.match(result({ diff: '', errorKind: 'write_failed' }, true).failure, /did not say which files landed/)
  const partial = result({
    perFileResults: [
      { path: 'landed.js', op: 'update' },
      { path: 'failed.js', isError: true, errorText: 'hashline mismatch' },
    ],
  }, true)
  assert.deepEqual(partial.targets, [target('landed.js', 'edit', true)])
})

test('malformed result details are unverified adapter failures', () => {
  assert.match(result({ path: 'a.js', snapshotsPruned: 'yes' }).failure, /snapshotsPruned/)
  assert.match(result({ op: 'update', diff: 'changed' }).failure, /pathless/)
  assert.match(normalizeResult('edit', {}, {}, CWD, 'false', fakeHost()).failure, /non-boolean/)
})

test('a Codex patch: an added file is its exact text before, an update its added rows after', () => {
  const patch = [
    '*** Begin Patch',
    '*** Add File: n.js',
    '+const n = 1',
    '+',
    '*** Update File: .gitattributes',
    '@@',
    '-#*.py linguist-generated',
    '+*.py linguist-generated',
    ' kept',
    '+*.go linguist-generated',
    '*** Update File: from.js',
    '*** Move to: to.js',
    '*** Delete File: c.js',
    '*** End Patch',
  ].join('\n')
  const pair = moveId('from.js', 'to.js')
  assert.deepEqual(normalizeApplyPatch(patch, CWD, 'pre').targets, [
    target('n.js', 'write', true, { content: 'const n = 1\n\n' }),
    target('.gitattributes', 'edit', true),
    target('from.js', 'move', false, { moveId: pair }),
    target('to.js', 'move', true, { moveId: pair }),
    target('c.js', 'delete', false),
  ])
  assert.deepEqual(normalizeApplyPatch(patch, CWD, 'post').targets, [
    target('n.js', 'write', true),
    target('.gitattributes', 'edit', true, { added: ['*.py linguist-generated', '*.go linguist-generated'] }),
    target('from.js', 'move', false, { moveId: pair }),
    target('to.js', 'move', true, { moveId: pair }),
    target('c.js', 'delete', false),
  ])
  assert.match(normalizeApplyPatch('+orphan row\n', CWD, 'pre').failure, /patch row before any file section/)
})
