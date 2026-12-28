const { after, before, test } = require('node:test')
const assert = require('node:assert/strict')
const { appendFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } = require('node:fs')
const { tmpdir } = require('node:os')
const path = require('node:path')

const approve = require('../omp/approve')
const { fakeHost } = require('./omp-fake-host')

const DIR = mkdtempSync(path.join(tmpdir(), 'tackbox-approve-'))
const FOREIGN = 'z.py: no-report: kept by someone else\n'
const SOURCE = 'x = 1\n# no-report: first reason\ny = 2\n# no-report: second reason\n'
const FIRST = 'a.py: no-report: first reason'
const SECOND = 'a.py: no-report: second reason'
const REQUESTER = { id: 'Fixer', parentId: 'Main', name: 'task' }
const priorCommand = process.env.TACKBOX_OMP_COMMAND
let repos = 0

// Stands in for `tackbox approval-request`: reads the same files and answers in the same shape.
const CORE = `
const fs = require('node:fs')
const path = require('node:path')
const sha = bytes => require('node:crypto').createHash('sha256').update(bytes).digest('hex')
let input = ''
process.stdin.on('data', chunk => { input += chunk }).on('end', () => {
  const { path: file, line, finding } = JSON.parse(input)
  const root = path.dirname(file)
  const control = path.join(root, 'core.json')
  const plan = fs.existsSync(control) ? JSON.parse(fs.readFileSync(control, 'utf8')) : {}
  if (plan.hang) return setInterval(() => {}, 1000)
  if (plan.stderr) { process.stderr.write(plan.stderr); process.exitCode = 1; return }
  if (plan.stdout) return process.stdout.write(plan.stdout)
  const source = fs.readFileSync(file)
  const lines = source.toString('utf8').split('\\n')
  const refuse = reason => process.stdout.write(JSON.stringify({ refusal: { code: 'stub', reason } }))
  if (!(lines[line - 1] || '').startsWith('# no-report: ')) return refuse('no marker on this line')
  const marker = lines[line - 1].slice(2)
  const entry = path.basename(file) + ': ' + marker
  const manifest = path.join(root, '.tackbox', 'approvals')
  const bytes = fs.existsSync(manifest) ? fs.readFileSync(manifest) : null
  const approved = bytes === null ? 0 : bytes.toString('utf8').split(/\\r?\\n/).filter(text => text === entry).length
  const same = lines.flatMap((text, index) => (text === '# ' + marker ? [index + 1] : []))
  if (approved >= same.length) return refuse('already approved')
  const places = [line, ...same.filter(other => other !== line)]
    .map(at => ({ line: at, context: [{ line: at, text: lines[at - 1] }] }))
  if (!finding && plan.races > 0) {
    fs.writeFileSync(control, JSON.stringify({ races: plan.races - 1 }))
    fs.appendFileSync(manifest, 'race.py: no-report: ' + plan.races + '\\n')
  }
  process.stdout.write(JSON.stringify({ candidate: {
    root, file: path.basename(file), line, entry, approved, places,
    finding: finding && !plan.unnamed ? 'PY001: swallowed exception' : null,
    source: sha(source), manifest: bytes === null ? null : sha(bytes),
  } }))
})
`

before(() => {
  const core = path.join(DIR, 'core.cjs')
  writeFileSync(core, CORE)
  process.env.TACKBOX_OMP_COMMAND = JSON.stringify([process.execPath, core])
})

after(() => {
  if (priorCommand === undefined) delete process.env.TACKBOX_OMP_COMMAND
  else process.env.TACKBOX_OMP_COMMAND = priorCommand
  rmSync(DIR, { recursive: true, force: true, maxRetries: 5, retryDelay: 20 })
})

function repository(manifest = FOREIGN, source = SOURCE) {
  const root = path.join(DIR, `repo-${repos++}`)
  mkdirSync(root)
  const repo = { root, source: path.join(root, 'a.py'), manifest: path.join(root, '.tackbox', 'approvals') }
  writeFileSync(repo.source, source)
  if (manifest !== null) {
    mkdirSync(path.dirname(repo.manifest))
    writeFileSync(repo.manifest, manifest)
  }
  return repo
}

function planned(plan) {
  const repo = repository()
  writeFileSync(path.join(repo.root, 'core.json'), JSON.stringify(plan))
  return repo
}

function recorded(repo) {
  return existsSync(repo.manifest) ? readFileSync(repo.manifest, 'utf8') : null
}

function session(answer) {
  const questions = []
  const changes = []
  const journals = []
  const ctx = {
    sessionManager: { getArtifactsDir: () => 'artifacts' },
    ui: {
      async approve(prompt, options) {
        questions.push(prompt.compact)
        const given = await answer(prompt.compact, options)
        return given === true ? 'once' : given
      },
    },
  }
  const handle = approve.handler(async dir => {
    journals.push(dir)
    return async change => { changes.push(change) }
  })
  const ask = (repo, line = 2, signal = undefined) => handle({ path: repo.source, line }, ctx, REQUESTER, signal)
  return { ask, changes, ctx, journals, questions }
}

test('Yes appends one line and leaves every other byte of the manifest alone', async () => {
  for (const [manifest, expected] of [
    [FOREIGN, `${FOREIGN}${FIRST}\n`],
    [FOREIGN.trimEnd(), `${FOREIGN}${FIRST}\n`],
    [FOREIGN.replace('\n', '\r\n'), `${FOREIGN.replace('\n', '\r\n')}${FIRST}\r\n`],
    ['', `${FIRST}\n`],
    [null, `${FIRST}\n`],
  ]) {
    const repo = repository(manifest)
    const owner = session(() => true)
    const result = await owner.ask(repo)
    assert.equal(result.approved, true, result.text)
    assert.equal(recorded(repo), expected)
    // The journal gets the requester, not the owner: commit.draft() selects lines by agent and parent.
    assert.deepEqual(owner.changes, [{
      agent: 'Fixer', parent: 'Main', tool: 'tackbox_approve', path: repo.manifest, before: manifest, after: expected,
    }])
  }
})

test('the question names who asks, the worktree, the code, the finding, and the exact line', async () => {
  const repo = repository()
  const owner = session(() => false)
  await owner.ask(repo)
  for (const part of ['Fixer', repo.root, 'a.py:2', '> 2  # no-report: first reason', 'PY001: swallowed exception', FIRST]) {
    assert.ok(owner.questions[0].includes(part), part)
  }
})

test('identical markers are all shown with the current count, and Yes adds one entry', async () => {
  const repo = repository(`${FIRST}\n`, '# no-report: first reason\nx = 1\n# no-report: first reason\n')
  const owner = session(() => true)
  assert.equal((await owner.ask(repo, 3)).approved, true)
  assert.match(owner.questions[0], /one more of 2 identical markers in a\.py\n/)
  assert.match(owner.questions[0], /Approved now: 1 of 2\./)
  assert.match(owner.questions[0], /> 3 .*> 1 /s)
  assert.equal(recorded(repo), `${FIRST}\n${FIRST}\n`)
})

test('control and bidi characters in the source are visible in the question and exact in the manifest', async () => {
  const marker = 'no-report: fine\u001b[2K\u202e'
  const repo = repository(null, `# ${marker}\n`)
  const owner = session(() => true)
  await owner.ask(repo, 1)
  assert.ok(owner.questions[0].includes('no-report: fine<U+001B>[2K<U+202E>'))
  assert.doesNotMatch(owner.questions[0], /[\u001b\u202e]/)
  assert.equal(recorded(repo), `a.py: ${marker}\n`)
})

test('anything but an explicit approval records nothing', async () => {
  for (const answer of ['deny', undefined, 'session', 'Yes']) {
    const repo = repository()
    const owner = session(() => answer)
    const result = await owner.ask(repo)
    assert.equal(result.approved, false)
    assert.match(result.text, /^Not approved: the owner declined/)
    assert.equal(recorded(repo), FOREIGN)
    assert.deepEqual(owner.changes, [])
  }
})

test('a host without an approval window asks with a list that starts on Deny', async () => {
  for (const [choice, approved] of [['Approve', true], ['Deny', false], [undefined, false]]) {
    const repo = repository()
    const owner = session(() => true)
    const starts = []
    owner.ctx.ui = {
      async select(_text, options, { initialIndex }) {
        starts.push(options[initialIndex])
        return choice
      },
    }
    assert.equal((await owner.ask(repo)).approved, approved)
    assert.deepEqual(starts, ['Deny'])
    assert.equal(recorded(repo), approved ? `${FOREIGN}${FIRST}\n` : FOREIGN)
  }
})

test('a Yes to code that changed during the question is void', async () => {
  for (const [changed, reason] of [
    [SOURCE.replace('y = 2', 'y = 3'), /changed: source/],
    [SOURCE.replace('first', 'other'), /changed: entry/],
    [`\n${SOURCE}`, /no marker on this line/],
  ]) {
    const repo = repository()
    const result = await session(() => {
      writeFileSync(repo.source, changed)
      return true
    }).ask(repo)
    assert.equal(result.approved, false)
    assert.match(result.text, reason)
    assert.equal(recorded(repo), FOREIGN)
  }
})

test('an approval of another marker added during the question survives and does not void the Yes', async () => {
  const repo = repository()
  const result = await session(() => {
    appendFileSync(repo.manifest, `${SECOND}\n`)
    return true
  }).ask(repo)
  assert.equal(result.approved, true, result.text)
  assert.equal(recorded(repo), `${FOREIGN}${SECOND}\n${FIRST}\n`)
})

test('two open questions about one file both land; two about one marker add it once', async () => {
  for (const [lines, landed] of [[[2, 4], [FIRST, SECOND]], [[2, 2], [FIRST]]]) {
    const repo = repository()
    let release
    const bothOpen = new Promise(resolve => { release = resolve })
    let open = 0
    const owner = session(() => {
      open += 1
      if (open === 2) release()
      return bothOpen.then(() => true)
    })
    const results = await Promise.all(lines.map(line => owner.ask(repo, line)))
    assert.equal(results.filter(result => result.approved).length, landed.length)
    assert.deepEqual(recorded(repo).trimEnd().split('\n').sort(), [...landed, FOREIGN.trimEnd()].sort())
  }
})

test('a manifest written between the second check and the append is checked again', async () => {
  const once = planned({ races: 1 })
  assert.equal((await session(() => true).ask(once)).approved, true)
  assert.equal(recorded(once), `${FOREIGN}race.py: no-report: 1\n${FIRST}\n`)
  const always = planned({ races: 9 })
  const result = await session(() => true).ask(always)
  assert.equal(result.approved, false)
  assert.match(result.text, /kept changing/)
  assert.ok(!recorded(always).includes(FIRST))
})

test('cancelling closes the dialog, and a Yes that arrives with it records nothing', async () => {
  const repo = repository()
  const controller = new AbortController()
  let dialogSignal
  const result = await session((_text, { signal }) => {
    dialogSignal = signal
    controller.abort()
    return true
  }).ask(repo, 2, controller.signal)
  assert.equal(dialogSignal.aborted, true)
  assert.deepEqual([result.approved, recorded(repo)], [false, FOREIGN])
  assert.match(result.text, /cancelled/)
})

test('cancelling stops a check that hangs, before any question', async () => {
  const controller = new AbortController()
  const owner = session(() => true)
  setTimeout(() => controller.abort(), 50)
  const result = await owner.ask(planned({ hang: true }), 2, controller.signal)
  assert.match(result.text, /cancelled/)
  assert.deepEqual(owner.questions, [])
})

test('a refused, failed, unreadable, or unnamed check asks nothing', async () => {
  const owner = session(() => true)
  assert.deepEqual(await owner.ask(repository(), 1), { approved: false, text: 'no marker on this line' })
  for (const [plan, message] of [
    [{ stderr: 'tackbox: bad config\n' }, /could not check the marker: tackbox: bad config/],
    [{ stdout: 'not json' }, /unreadable answer/],
    [{ stdout: '{}' }, /unreadable answer/],
    [{ stdout: '{"refusal":{"reason":"r"},"candidate":{}}' }, /unreadable answer/],
    [{ unnamed: true }, /names no check result/],
  ]) {
    const repo = planned(plan)
    await assert.rejects(owner.ask(repo), message)
    assert.equal(recorded(repo), FOREIGN)
  }
  assert.deepEqual(owner.questions, [])
})

test('a journal failure after the append says the approval is recorded, and a repeat adds nothing', async () => {
  const repo = repository()
  const owner = session(() => true)
  const cause = new Error('journal disk is full')
  const handle = approve.handler(async () => async () => { throw cause })
  const ask = () => handle({ path: repo.source, line: 2 }, owner.ctx, REQUESTER)
  await assert.rejects(ask(), error => {
    assert.match(error.message, /^Approved and recorded: .*do not ask again/)
    for (const part of [repo.manifest, FIRST, cause.message]) assert.ok(error.message.includes(part), part)
    assert.equal(error.cause, cause)
    return true
  })
  assert.equal(recorded(repo), `${FOREIGN}${FIRST}\n`)
  assert.deepEqual(await ask(), { approved: false, text: 'already approved' })
  assert.equal(recorded(repo), `${FOREIGN}${FIRST}\n`)
  assert.equal(owner.questions.length, 1)
})

test('a failure before the append never claims a record and leaves the journal alone', async () => {
  const repo = repository(null)
  writeFileSync(path.dirname(repo.manifest), 'a file where the folder belongs')
  const owner = session(() => true)
  await assert.rejects(owner.ask(repo), error => {
    assert.match(error.message, /EEXIST|ENOTDIR/)
    assert.doesNotMatch(error.message, /recorded/)
    return true
  })
  assert.equal(owner.questions.length, 1)
  assert.deepEqual([recorded(repo), owner.changes], [null, []])
})

test('an OMP whose journal cannot be opened fails before the question; a session without artifacts still records', async () => {
  const repo = repository()
  const owner = session(() => true)
  const broken = approve.handler(async () => { throw new Error('no journal in this OMP') })
  await assert.rejects(broken({ path: repo.source, line: 2 }, owner.ctx, REQUESTER), /no journal in this OMP/)
  assert.deepEqual([owner.questions, recorded(repo)], [[], FOREIGN])
  owner.ctx.sessionManager.getArtifactsDir = () => null
  assert.equal((await owner.ask(repo)).approved, true)
  assert.deepEqual([owner.journals, owner.changes], [[], []])
})

test('the tool sends an absolute path from the requester directory and reports a refusal as an error', async () => {
  const schema = { describe: () => schema, int: () => schema, min: () => schema }
  const pi = { zod: { object: fields => fields, string: () => schema, number: () => schema } }
  const sent = []
  const run = async (host, send) => approve.tool(pi, Promise.resolve(host), send)
    .execute('call', { path: '[sub/a.py#1A2B]', line: 2 }, undefined, undefined, { cwd: DIR })
  for (const approved of [true, false]) {
    const result = await run(fakeHost(), async request => {
      sent.push(request)
      return { approved, text: 'answer' }
    })
    assert.deepEqual(result, { content: [{ type: 'text', text: 'answer' }], isError: !approved })
  }
  assert.deepEqual(sent[0], { path: path.join(DIR, 'sub', 'a.py'), line: 2 })
  await assert.rejects(run(fakeHost(), async () => { throw new Error('no owner session') }), /no owner session/)
  await assert.rejects(run({ failure: 'unsupported OMP' }, async () => assert.fail('sent')), /unsupported OMP/)
})
