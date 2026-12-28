const path = require('node:path')
const os = require('node:os')
const fs = require('node:fs')
const { spawnSync } = require('node:child_process')
const { after, test } = require('node:test')
const assert = require('node:assert/strict')

const DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'tackbox-output-'))
after(() => fs.rmSync(DIR, { recursive: true, force: true }))

const COUNT = 200
fs.writeFileSync(path.join(DIR, 'many.js'), 'try { work() } catch {}\n'.repeat(COUNT))
// Windows pipes can be synchronous; force queued writes on every platform.
fs.writeFileSync(path.join(DIR, 'async-stdio.cjs'), `
const fs = require('node:fs')
const { Writable } = require('node:stream')
for (const [name, fd] of [['stdout', 1], ['stderr', 2]]) {
  const stream = new Writable({
    write(chunk, _encoding, done) {
      setImmediate(() => {
        if (name === 'stdout' && process.env.CLOSED_READER) return done(new Error('write EPIPE'))
        fs.writeSync(fd, chunk)
        done()
      })
    },
  })
  Object.defineProperty(process, name, { value: stream })
}
`)

const WRAPPER = path.resolve(__dirname, '..', '..', 'bin', 'tackbox-eslint.js')

function run(args, env = {}) {
  return spawnSync(process.execPath, ['--require', './async-stdio.cjs', WRAPPER, ...args], {
    cwd: DIR, encoding: 'utf8', env: { ...process.env, ...env },
  })
}

test('tackbox-eslint writes its whole report before it exits', () => {
  const machine = run(['--machine', 'many.js'])
  assert.equal(machine.status, 1, machine.stderr)
  const records = machine.stdout.trim().split('\n').map(line => JSON.parse(line))
  assert.equal(records.filter(record => record.rule).length, COUNT)
  const human = run(['many.js'])
  assert.equal(human.status, 1, human.stderr)
  assert.equal(human.stdout.match(/no-swallow-catch/g).length, COUNT)
})

test('tackbox-eslint diagnoses missing arguments, unreadable input and closed pipes with exit 2', () => {
  for (const [result, expected] of [
    [run([]), /^tackbox-eslint: no files supplied\n$/],
    [run(['--files-from', 'absent.txt']), /^tackbox-eslint: Error: ENOENT.*absent\.txt/],
    [run(['many.js'], { CLOSED_READER: '1' }), /^tackbox-eslint: cannot write the report: write EPIPE\n$/],
  ]) {
    assert.equal(result.status, 2, result.stdout + result.stderr)
    assert.match(result.stderr, expected)
  }
})
