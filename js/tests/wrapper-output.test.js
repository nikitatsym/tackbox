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
fs.writeFileSync(path.join(DIR, 'many.md'), '# T\n\n' + '[text]()\n\n'.repeat(COUNT))
fs.writeFileSync(path.join(DIR, 'targets.txt'), 'F\tmany.md\n')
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

const MD_FLAGS = ['--repo-root', '.', '--link-targets-from', 'targets.txt']

function run(bin, args, env = {}) {
  const wrapper = path.resolve(__dirname, '..', '..', 'bin', `${bin}.js`)
  return spawnSync(process.execPath, ['--require', './async-stdio.cjs', wrapper, ...args], {
    cwd: DIR, encoding: 'utf8', env: { ...process.env, ...env },
  })
}

for (const [bin, args, unreadable] of [
  ['tackbox-eslint', ['many.js'], ['--files-from', 'absent.txt']],
  ['tackbox-mdlint', [...MD_FLAGS, 'many.md'], [...MD_FLAGS, '--files-from', 'absent.txt']],
]) {
  test(`${bin} writes its whole report before it exits`, () => {
    const machine = run(bin, ['--machine', ...args])
    assert.equal(machine.status, 1, machine.stderr)
    const records = machine.stdout.trim().split('\n').map(line => JSON.parse(line))
    assert.equal(records.filter(record => record.rule).length, COUNT)
    const human = run(bin, args)
    assert.equal(human.status, 1, human.stderr)
    assert.equal(human.stdout.match(/no-swallow-catch|MD042/g).length, COUNT)
  })

  test(`${bin} diagnoses missing arguments, unreadable input and closed pipes with exit 2`, () => {
    for (const [result, expected] of [
      [run(bin, bin === 'tackbox-mdlint' ? MD_FLAGS : []), /^tackbox-\w+: no files supplied\n$/],
      [run(bin, unreadable), /^tackbox-\w+: Error: ENOENT.*absent\.txt/],
      [run(bin, args, { CLOSED_READER: '1' }), /^tackbox-\w+: cannot write the report: write EPIPE\n$/],
    ]) {
      assert.equal(result.status, 2, result.stdout + result.stderr)
      assert.match(result.stderr, expected)
    }
  })
}
