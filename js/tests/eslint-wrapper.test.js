const path = require('node:path')
const os = require('node:os')
const fs = require('node:fs')
const { spawnSync } = require('node:child_process')
const { test } = require('node:test')
const assert = require('node:assert/strict')

const WRAPPER = path.resolve(__dirname, '..', '..', 'bin', 'tackbox-eslint.js')

const DISABLED_SWALLOW = [
  'function handler() {',
  '  try {',
  '    doThing()',
  '  // eslint-disable-next-line tackbox/no-swallow-catch',
  '  } catch (e) {',
  '  }',
  '}',
  '',
].join('\n')

function inTmpDir(body) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tackbox-eslint-'))
  fs.writeFileSync(path.join(dir, 'bad.js'), DISABLED_SWALLOW)
  try {
    return body(dir)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
}

function runWrapper(dir, args) {
  return spawnSync('node', [WRAPPER, ...args, 'bad.js'], { cwd: dir, encoding: 'utf8' })
}

function machineRecords(dir, args = []) {
  const r = runWrapper(dir, ['--machine', ...args])
  return { r, records: r.stdout.trim().split('\n').map(record => JSON.parse(record)) }
}

test('inline eslint-disable cannot silence a swallow (default mode)', () => {
  inTmpDir(dir => {
    const r = runWrapper(dir, [])
    assert.equal(r.status, 1, r.stdout + r.stderr)
    assert.match(r.stdout, /no-swallow-catch/)
  })
})

test('inline eslint-disable cannot silence a swallow (--machine mode)', () => {
  inTmpDir(dir => {
    const r = runWrapper(dir, ['--machine'])
    assert.equal(r.status, 1, r.stdout + r.stderr)
    assert.match(r.stdout, /no-swallow-catch/)
  })
})

// --files-from feeds the file set through a list-file (ARG_MAX safety); it must
// lint exactly those paths and never treat the flag or its path as a file.
function lintViaList(listContent) {
  inTmpDir(dir => {
    const list = path.join(dir, 'files.txt')
    fs.writeFileSync(list, listContent)
    const r = spawnSync('node', [WRAPPER, '--files-from', list], { cwd: dir, encoding: 'utf8' })
    assert.equal(r.status, 1, r.stdout + r.stderr)
    assert.match(r.stdout, /no-swallow-catch/)
  })
}

test('--files-from list is linted like positional paths', () => lintViaList('bad.js\n'))

// A list-file written on Windows carries CRLF; a trailing \r on a path is ENOENT.
test('--files-from strips CRLF line endings', () => lintViaList('bad.js\r\n'))

for (const [ext, source, line] of [
  ['js', 'const a = 1\nconst = 2\n', 2],
  ['ts', 'const a: number = 1\nconst = 2\n', 2],
  ['svelte', '<script>\nconst a = 1\nconst = 2\n</script>\n', 3],
]) {
  test(`machine output names and locates a .${ext} syntax error next to other findings`, () => {
    inTmpDir(dir => {
      const broken = `broken.${ext}`
      fs.writeFileSync(path.join(dir, broken), source)
      const { r, records } = machineRecords(dir, [broken])
      assert.equal(r.status, 1, r.stdout + r.stderr)
      const [syntax, ...others] = records.filter(record => record.file === broken)
      assert.deepEqual([syntax.line, syntax.rule, others], [line, 'tackbox/syntax-error', []])
      assert.match(syntax.message, /^Parsing error: ./)
      assert.ok(records.some(record => record.file === 'bad.js' && record.rule === 'tackbox/no-swallow-catch'), r.stdout)
      assert.deepEqual(records.flatMap(record => record.checked ?? []), ['bad.js'])
    })
  })
}

test('machine output does not name an ignored file as checked', () => {
  inTmpDir(dir => {
    fs.mkdirSync(path.join(dir, 'node_modules'))
    fs.writeFileSync(path.join(dir, 'node_modules', 'dep.js'), 'run()\n')
    const { records } = machineRecords(dir, ['node_modules/dep.js'])
    assert.deepEqual(records.flatMap(record => record.checked ?? []), ['bad.js'])
  })
})

test('machine output preserves suppressed findings without failing human lint', () => {
  inTmpDir(dir => {
    fs.writeFileSync(path.join(dir, 'bad.js'),
      '// no-report: caller tolerates this failure\ntry { work() } catch {}\n')
    const human = runWrapper(dir, [])
    assert.equal(human.status, 0, human.stderr)
    assert.equal(human.stdout, '')
    const { r: machine, records: [finding, checked] } = machineRecords(dir)
    assert.equal(machine.status, 0, machine.stderr)
    assert.deepEqual(checked, { checked: 'bad.js' })
    assert.equal(finding.suppressed, true)
    assert.equal(finding.marker_kind, 'no-report')
    assert.equal(finding.marker_line, 1)
    assert.equal(finding.line, 2)
    assert.equal(finding.message, 'every catch path must throw, call a reporter, or convert to a Result boundary')
    fs.writeFileSync(path.join(dir, 'bad.js'),
      '// no-report: caller tolerates this failure\ntry { work() } catch (error) { throw error }\n')
    const { records: [remaining] } = machineRecords(dir)
    assert.equal(remaining.rule, 'tackbox/ts-useless-catch')
    assert.equal(remaining.suppressed, undefined)
  })
})
