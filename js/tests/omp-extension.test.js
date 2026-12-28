const { after, test } = require('node:test')
const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const { PassThrough } = require('node:stream')
const { execFileSync } = require('node:child_process')
const { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } = require('node:fs')
const { tmpdir } = require('node:os')
const path = require('node:path')

const hook = require('../omp/hook')
const extension = require('../omp/index')
const manifest = require('../../package.json')
const { fakeHost } = require('./omp-fake-host')
const { CORE, POLICY, REPRODUCERS, mismatches, refused } = require('./gate-reproducers')

const DIR = mkdtempSync(path.join(tmpdir(), 'tackbox-omp-'))
const NEVER = JSON.stringify(['definitely-not-a-tackbox-executable'])
const MARKER = '# no-report: caller tolerates this failure\nx = 1\n'
let stubs = 0

after(() => rmSync(DIR, { recursive: true, force: true, maxRetries: 5, retryDelay: 20 }))

function stub(body) {
  const file = path.join(DIR, `stub-${stubs++}.cjs`)
  writeFileSync(file, body)
  return JSON.stringify([process.execPath, file])
}

function answering(kind, reason = '', unverified = kind === 'warn' ? reason : undefined) {
  const decision = unverified === undefined ? { decision: kind, reason } : { decision: kind, reason, unverified }
  return stub(`process.stdin.resume(); process.stdout.write(${JSON.stringify(JSON.stringify(decision))})`)
}

function recording(record) {
  return stub(`let input = ''; process.stdin.setEncoding('utf8'); process.stdin.on('data', chunk => { input += chunk }); process.stdin.on('end', () => { require('node:fs').writeFileSync(${JSON.stringify(record)}, input); process.stdout.write(${JSON.stringify(JSON.stringify({ decision: 'allow', reason: '' }))}) })`)
}

function localRepository(name) {
  const repo = path.join(DIR, `${name}-${stubs++}`)
  mkdirSync(repo)
  writeFileSync(path.join(repo, 'dev.py'), '# hook fixture\n')
  execFileSync('git', ['init', '-q'], { cwd: repo })
  return repo
}

function localCliCommand() {
  return JSON.stringify([
    'uv', 'run', '--directory', path.join(process.cwd(), 'py'), 'python', '-m', 'tackbox.cli',
  ])
}

function childWithProtocolStreams() {
  const child = new EventEmitter()
  child.stdin = new EventEmitter()
  child.stdin.end = () => {}
  child.stdout = new PassThrough()
  child.stderr = new PassThrough()
  child.kill = () => true
  return child
}

function withEnv(name, value, callback) {
  const prior = process.env[name]
  process.env[name] = value
  return Promise.resolve()
    .then(callback)
    .finally(() => {
      if (prior === undefined) delete process.env[name]
      else process.env[name] = prior
    })
}

function withCommand(command, callback) {
  return withEnv('TACKBOX_OMP_COMMAND', command, callback)
}

function load(host = fakeHost(), openJournal = undefined, tools = []) {
  const handlers = new Map()
  const schema = { describe: () => schema, int: () => schema, min: () => schema }
  const pi = {
    zod: { object: fields => fields, string: () => schema, number: () => schema },
    registerTool(tool) {
      tools.push(tool)
    },
    setLabel(label) {
      assert.equal(label, 'tackbox')
    },
    on(name, handler) {
      const prior = handlers.get(name)
      handlers.set(name, prior === undefined ? handler : async (...args) => {
        await prior(...args)
        return handler(...args)
      })
    },
  }
  extension(pi, Promise.resolve(host), openJournal)
  return handlers
}

function context(options = {}) {
  const confirmations = []
  const notifications = []
  const ui = {
    async confirm(title, reason, opts) {
      confirmations.push({ title, reason, opts })
      return options.confirm === undefined ? true : options.confirm
    },
    notify(text, level) {
      notifications.push({ text, level })
    },
  }
  if (options.noConfirm) delete ui.confirm
  return {
    cwd: options.cwd || DIR,
    agent: { name: options.agent || 'main' },
    hasUI: options.hasUI !== false,
    ui: options.hasUI === false ? undefined : ui,
    confirmations,
    notifications,
    setTimeout,
    clearTimer: clearTimeout,
  }
}

function preInput() {
  return { path: 'a.js', old_string: 'old', new_string: 'new' }
}

function detail(pathname = 'a.js') {
  return { path: pathname, sourcePath: pathname, op: 'update', diff: '@@\n-old\n+new\n' }
}

async function toolCall(command, input = preInput(), ctx = context(), toolName = 'edit', host = fakeHost()) {
  const handlers = load(host)
  return withCommand(command, () => handlers.get('tool_call')({ toolName, toolCallId: 'call', input }, ctx))
}

async function toolResult(command, event = {}, ctx = context(), host = fakeHost()) {
  const handlers = load(host)
  const full = {
    toolName: 'edit',
    input: preInput(),
    details: detail(),
    isError: false,
    content: [],
    ...event,
  }
  return withCommand(command, () => handlers.get('tool_result')(full, ctx))
}

function protocolEvent(phase = 'pre') {
  return hook.request(phase, { tool: 'edit', targets: [{ path: path.join(DIR, 'a.js'), op: 'edit', expectedPresent: true }] })
}

test('the default command pins the wheel to the npm package version', () => {
  assert.deepEqual(hook.resolveArgv({}, manifest.version), {
    value: ['uvx', `tackbox@${manifest.version}`, 'hook-protocol'],
    error: null,
  })
})

test('a development override is argv-only and malformed JSON is unverified', () => {
  assert.deepEqual(hook.resolveArgv({ TACKBOX_OMP_COMMAND: '["python","-m","tackbox.cli"]' }, manifest.version), {
    value: ['python', '-m', 'tackbox.cli', 'hook-protocol'], error: null,
  })
  assert.match(hook.resolveArgv({ TACKBOX_OMP_COMMAND: '{bad' }, manifest.version).error, /JSON array/)
})

test('response validation rejects bad kinds, reasons, phase-foreign decisions, and stray fields', () => {
  assert.deepEqual(hook.asDecision({ decision: 'block', reason: 'finding', unverified: 'gap' }, 'post'), {
    kind: hook.BLOCK, reason: 'finding', unverified: 'gap',
  })
  assert.equal(hook.asDecision({ decision: 'ask', reason: 'approve' }, 'pre').kind, hook.ASK)
  for (const [response, phase] of [
    [{ decision: 'allow', reason: '', approval: 'line' }, 'pre'],
    [{ decision: 'ask', reason: 'approve' }, 'post'],
    [{ decision: 'warn', reason: 'gap', unverified: 'gap' }, 'pre'],
    [{ decision: 'maybe', reason: 'x' }, 'pre'],
    [{ decision: 'block', reason: 7 }, 'pre'],
    [{ decision: 'allow', reason: 'unexpected' }, 'pre'],
    [{ decision: 'allow', reason: '', unverified: 'gap' }, 'post'],
    [{ decision: 'warn', reason: 'gap' }, 'post'],
    [{ decision: 'block', reason: 'x', unverified: '' }, 'post'],
  ]) {
    assert.equal(hook.asDecision(response, phase).kind, hook.UNVERIFIED, JSON.stringify(response))
  }
})

test('spawn failure, nonzero child, and malformed child JSON are unverified', async () => {
  const failures = [
    NEVER,
    stub("process.stderr.write('Traceback (most recent call last):\\n  File x\\nValueError: broke\\n'); process.exit(4)"),
    stub("process.stdout.write('not json')"),
  ]
  const reasons = []
  for (const command of failures) {
    const decision = await hook.decide(protocolEvent(), {
      env: { ...process.env, TACKBOX_OMP_COMMAND: command },
      version: manifest.version,
      timers: null,
    })
    assert.equal(decision.kind, hook.UNVERIFIED)
    reasons.push(decision.reason)
  }
  assert.match(reasons[1], /ValueError: broke/)
})

test('a child timeout is unverified without waiting for the production deadline', async () => {
  const decision = await hook.decide(protocolEvent(), {
    env: { ...process.env, TACKBOX_OMP_COMMAND: stub('setInterval(() => {}, 1000)') },
    version: manifest.version,
    timers: { set: fn => setTimeout(fn, 5), clear: handle => clearTimeout(handle) },
  })
  assert.equal(decision.kind, hook.UNVERIFIED)
  assert.match(decision.reason, /timed out/)
})

test('protocol stream failures are unverified and EPIPE outranks a readable response', async () => {
  for (const stream of ['stdout', 'stderr']) {
    const child = childWithProtocolStreams()
    const run = hook.execute(['child'], protocolEvent(), { set: setTimeout, clear: clearTimeout }, () => child)
    child[stream].emit('error', new Error(`${stream} broke`))
    const result = await run
    assert.equal(result.code, null)
    assert.match(result.failure, new RegExp(`${stream} stream failed`))
  }
  const child = childWithProtocolStreams()
  const run = hook.execute(['child'], protocolEvent(), { set: setTimeout, clear: clearTimeout }, () => child)
  child.stdout.write(JSON.stringify({ decision: 'allow', reason: '' }))
  child.emit('close', 0)
  const epipe = new Error('write EPIPE')
  epipe.code = 'EPIPE'
  child.stdin.emit('error', epipe)
  const result = await run
  assert.equal(result.code, null)
  assert.match(result.failure, /stdin stream failed.*EPIPE/)
})

test('hook failures include the cause and the end of child stderr', async () => {
  const circular = protocolEvent()
  circular.self = circular
  const never = { set: () => null, clear: () => {} }
  const atOnce = { set: fn => setImmediate(fn), clear: clearImmediate }
  const refuseInput = () => { throw new Error('write after end') }
  for (const { expected, event = protocolEvent(), timers = never, end = () => {}, exit = [2, null] } of [
    { expected: /stdin stream failed: write after end: error: No solution found$/, end: refuseInput },
    { expected: /cannot serialize the hook event: .*circular[^]*: error: No solution found$/i, event: circular },
    { expected: /timed out after 20s: error: No solution found$/, timers: atOnce },
    { expected: /^child was killed by SIGKILL: error: No solution found$/, exit: [null, 'SIGKILL'] },
  ]) {
    const child = childWithProtocolStreams()
    child.stdin.end = end
    const run = hook.execute(['child'], event, timers, () => child)
    setTimeout(() => {
      child.stderr.write('error: No solution found\n')
      setImmediate(() => child.emit('close', ...exit))
    }, 20)
    const { code, failure } = await run
    assert.equal(code, null)
    assert.match(failure, expected)
  }
})

test('an ask waits on one untimed dialog that starts on No; only yes runs the call, and a refusal says why', async () => {
  assert.equal(await toolCall(answering('allow')), undefined)
  assert.deepEqual(await toolCall(answering('block', 'policy violation')), { block: true, reason: 'policy violation' })
  const approved = context({ confirm: true })
  assert.equal(await toolCall(answering('ask', 'approve this'), preInput(), approved), undefined)
  assert.deepEqual(approved.confirmations, [{ title: 'tackbox approval', reason: 'approve this', opts: { initialIndex: 1 } }])
  for (const answer of [false, undefined]) {
    const declined = context({ confirm: answer === undefined ? 'later' : answer })
    const result = await toolCall(answering('ask', 'approve this'), preInput(), declined)
    assert.equal(result.block, true)
    assert.match(result.reason, /not approved \(the dialog was declined or dismissed\)/)
  }
  const headless = await toolCall(answering('ask', 'approve this'), preInput(), context({ hasUI: false }))
  assert.match(headless.reason, /^approve this\n\nThis needs the owner's approval, .*call tackbox_approve.*The main agent or the owner must make any other change\.$/s)
  const dialogless = await toolCall(answering('ask', 'approve this'), preInput(), context({ noConfirm: true }))
  assert.match(dialogless.reason, /no confirmation dialog/)
})

test('every PRE infrastructure and malformed-host path blocks and notifies the user', async () => {
  for (const command of [
    answering('block', 'tackbox: discovery failed', 'tackbox: discovery failed'),
    NEVER,
    stub("process.stdout.write('bad json')"),
    '{not argv',
  ]) {
    const ctx = context()
    const result = await toolCall(command, preInput(), ctx)
    assert.equal(result.block, true)
    assert.match(result.reason, /tackbox/)
    assert.equal(ctx.notifications.length, 1)
    assert.equal(ctx.notifications[0].level, 'error')
    assert.match(ctx.notifications[0].text, /could not check/)
  }
})

test('an OMP whose helpers did not load blocks every edit and write and says why', async () => {
  for (const [toolName, input] of [['edit', preInput()], ['write', { path: 'a.js', content: 'x' }]]) {
    const ctx = context()
    const result = await toolCall(NEVER, input, ctx, toolName, { failure: 'tackbox cannot load the OMP helpers' })
    assert.equal(result.block, true)
    assert.match(result.reason, /cannot load the OMP helpers/)
    assert.equal(ctx.notifications.length, 1)
  }
})

test('an opaque write, and bash or eval text that names no gate file, never start the hook', async () => {
  assert.equal(await toolCall(NEVER, { path: 'local://notes.md', content: '{}' }, context(), 'write'), undefined)
  assert.equal(await toolCall(NEVER, { command: 'git diff && tackbox approvals --draft' }, context(), 'bash'), undefined)
  assert.equal(await toolCall(NEVER, { language: 'py', code: 'x = 1' }, context(), 'eval'), undefined)
})

test('bash and eval that may write a gate file are blocked by the real core; a plain read runs', async () => {
  const command = localCliCommand()
  const entry = 'a.py: no-report: retried by the caller'
  const append = await toolCall(command, { command: `echo '${entry}' >> .tackbox/approvals` }, context(), 'bash')
  assert.equal(append.block, true)
  assert.match(append.reason, /names \.tackbox\/approvals in shell text that is not only plain reads/)
  assert.match(append.reason, /replace it with `write`/)
  const code = `open('.tackbox/approvals', 'a').write('${entry}\\n')`
  const written = await toolCall(command, { language: 'py', code }, context(), 'eval')
  assert.equal(written.block, true)
  assert.match(written.reason, /eval code that names \.tackbox\/approvals/)
  assert.equal(await toolCall(command, { command: 'cat .tackbox/approvals' }, context(), 'bash'), undefined)
})

test('each review reproducer gets its decision through the extension and the real core', async () => {
  const handlers = load()
  const found = await withCommand(CORE, () => mismatches(REPRODUCERS, async item => {
    const input = item.tool === 'eval' ? { language: 'py', code: item.text } : { command: item.text }
    const result = await handlers.get('tool_call')({ toolName: item.tool, toolCallId: 'call', input }, context())
    const stopped = result !== undefined && result.block === true && POLICY.test(result.reason)
    return (result === undefined || stopped) && stopped === refused(item)
      ? null
      : `${item.tool} ${JSON.stringify(item.text)}: ${JSON.stringify(result)}`
  }))
  assert.deepEqual(found, [])
})

test('a bash call with no string command is blocked as unverified', async () => {
  const ctx = context()
  const result = await toolCall(NEVER, {}, ctx, 'bash')
  assert.equal(result.block, true)
  assert.match(result.reason, /no string command/)
  assert.equal(ctx.notifications.length, 1)
})

test('a post violation appends findings, makes the result an error, and is shown to the user once', async () => {
  const ctx = context()
  const reason = 'a.js:1: TBX001: fix it\nverification uncertainty: eslint did not finish'
  const result = await toolResult(answering('block', reason, 'eslint did not finish'), {
    content: [{ type: 'text', text: 'original result' }],
  }, ctx)
  assert.equal(result.isError, true)
  assert.deepEqual(result.content[0], { type: 'text', text: 'original result' })
  assert.match(result.content[1].text, /a.js:1: TBX001: fix it/)
  assert.deepEqual(ctx.notifications, [{ text: `tackbox: ${reason}`, level: 'warning' }])
})

test('a session without a UI reports to the owner through the last session that had one', async () => {
  const owner = context()
  const parent = load()
  const child = load()
  await parent.get('tool_call')({ toolName: 'bash', toolCallId: 'parent', input: { command: 'true' } }, owner)
  const sub = context({ hasUI: false, agent: 'Reviewer' })
  const ask = 'approve suppression marker in .tackbox/approvals: a.py: no-report: retried by the caller'
  const asked = await withCommand(answering('ask', ask), () => child.get('tool_call')({ toolName: 'edit', toolCallId: 'sub', input: preInput() }, sub))
  assert.equal(asked.block, true)
  assert.match(asked.reason, /The main agent or the owner must make any other change/)
  await withCommand(answering('block', 'a.js:1: TBX001: fix it'), () => child.get('tool_result')({
    toolName: 'edit', toolCallId: 'sub', input: preInput(), details: detail(), isError: false, content: [],
  }, sub))
  assert.deepEqual(owner.notifications, [
    { text: `Reviewer: tackbox blocked a change that needs your approval:\n${ask}`, level: 'warning' },
    { text: 'Reviewer: tackbox: a.js:1: TBX001: fix it', level: 'warning' },
  ])
})

test('a post infrastructure failure preserves the result state, forbids repetition, and notifies', async () => {
  const ctx = context()
  const result = await toolResult(answering('warn', 'engine store missing'), {}, ctx)
  assert.equal(Object.hasOwn(result, 'isError'), false)
  assert.equal(ctx.notifications.length, 1)
  assert.match(ctx.notifications[0].text, /engine store missing/)
  const text = result.content.at(-1).text
  assert.match(text, /mutation may already have landed/)
  assert.match(text, /verification did not complete.*engine store missing/s)
  assert.match(text, /Do not repeat the mutation; dev.py check remains required/)
  const failed = await toolResult(NEVER, {
    isError: true,
    details: { perFileResults: [{ path: 'landed.js', op: 'update' }, { path: 'b.js', isError: true, errorText: 'no match' }] },
    content: [{ type: 'text', text: 'tool failed first' }],
  })
  assert.equal(Object.hasOwn(failed, 'isError'), false)
  assert.equal(failed.content[0].text, 'tool failed first')
  assert.match(failed.content[1].text, /Do not repeat/)
})

test('a post decision foreign to the phase becomes an unverified warning', async () => {
  const result = await toolResult(answering('ask', 'unexpected post approval'))
  assert.equal(Object.hasOwn(result, 'isError'), false)
  assert.match(result.content.at(-1).text, /unknown post hook decision "ask"/)
})

test('a result that landed nothing runs no check', async () => {
  assert.equal(await toolResult(NEVER, { isError: true, details: undefined }), undefined)
  assert.equal(await toolResult(NEVER, { details: { op: 'update', diff: '' } }), undefined)
})

test('the post adapter scopes OMP result details, not input', async () => {
  const record = path.join(DIR, `details-${stubs}.json`)
  const host = fakeHost(undefined, { lineRuns: () => [{ count: 1, added: true, removed: false }] })
  const result = await toolResult(recording(record), {
    input: { path: 'input.js', old_string: 'old', new_string: 'wrong' },
    details: { path: 'actual.js', op: 'update', diff: 'd', oldText: 'old\n', newText: 'new\n' },
  }, context(), host)
  assert.equal(result, undefined)
  assert.deepEqual(JSON.parse(readFileSync(record, 'utf8')), {
    phase: 'post',
    tool: 'edit',
    targets: [{ path: path.resolve(DIR, 'actual.js'), op: 'edit', expectedPresent: true, addedLines: [1] }],
  })
})

test('the real JavaScript adapter round trips through the local Python CLI', async () => {
  const repo = localRepository('roundtrip')
  assert.equal(await toolCall(localCliCommand(), { path: 'a.py', content: 'x = 1\n' }, context({ cwd: repo }), 'write'), undefined)
  writeFileSync(path.join(repo, 'written.js'), 'export const written = true\n')
  writeFileSync(path.join(repo, 'moved.js'), 'export const moved = true\n')
  const ctx = context({ cwd: repo })
  assert.equal(await toolResult(localCliCommand(), {
    toolName: 'write',
    input: { path: 'input.js', content: 'wrong\n' },
    details: { resolvedPath: path.join(repo, 'written.js') },
  }, ctx), undefined)
  assert.equal(await toolResult(localCliCommand(), {
    details: {
      snapshotsPruned: true,
      perFileResults: [
        { path: 'gone.js', sourcePath: 'gone.js', op: 'delete' },
        { path: 'moved.js', sourcePath: 'old.js', op: 'update', move: 'moved.js' },
      ],
    },
  }, ctx), undefined)
})

test('a preflight with a broken repository blocks without asking', async () => {
  const gated = localRepository('multi-project-gated')
  const broken = localRepository('multi-project-broken')
  writeFileSync(path.join(broken, '.git', 'config'), '[invalid\n')
  const host = fakeHost(() => ({ paths: [path.join(gated, 'gen.py'), path.join(broken, 'app.py')], fileOps: [] }))
  const ctx = context()
  const result = await toolCall(localCliCommand(), { input: 'x' }, ctx, 'edit', host)
  assert.equal(result.block, true)
  assert.match(result.reason, /bad config/)
  assert.deepEqual(ctx.confirmations, [])
})

test('cross-project post checks landed records rather than failed input targets', async () => {
  const first = localRepository('landed-first')
  const second = localRepository('landed-second')
  const failed = localRepository('failed-third')
  const landed = [path.join(first, 'first.py'), path.join(second, 'second.py')]
  for (const file of landed) writeFileSync(file, MARKER)
  writeFileSync(path.join(failed, '.git', 'config'), '[invalid\n')
  const result = await toolResult(localCliCommand(), {
    isError: true,
    details: { perFileResults: [
      { path: landed[0], op: 'update' },
      { path: landed[1], op: 'update' },
      { path: path.join(failed, 'app.py'), isError: true, errorText: 'mutation failed' },
    ] },
  })
  assert.equal(result.isError, true)
  const text = result.content.at(-1).text
  for (const file of landed) assert.ok(text.includes(`${path.basename(file)}:1:`))
  assert.match(text, /unapproved no-report marker/)
  assert.doesNotMatch(text, /bad config/)
})

test('debt repair and clean-project edit share a call without sharing debt', async () => {
  const indebted = localRepository('independent-debt')
  const clean = localRepository('independent-clean')
  writeFileSync(path.join(indebted, 'marker.py'), MARKER)
  const named = files => fakeHost(() => ({ paths: files, fileOps: [] }))
  const repair = path.join(indebted, 'marker.py')
  const plain = path.join(clean, 'plain.py')
  const ctx = context({ cwd: indebted, hasUI: false })
  assert.equal(await toolCall(localCliCommand(), { input: 'x' }, ctx, 'edit', named([repair, plain])), undefined)
  assert.equal(await toolCall(localCliCommand(), { input: 'x' }, ctx, 'edit', named([plain])), undefined)
  const blocked = await toolCall(localCliCommand(), { input: 'x' }, ctx, 'edit', named([repair, plain, path.join(indebted, 'unrelated.py')]))
  assert.equal(blocked.block, true)
  assert.match(blocked.reason, /marker.py:1:.*unapproved no-report marker/)
})

test('an edit in which OMP finds no file is refused with OMP\'s mode, without notifying the owner', async () => {
  const ctx = context()
  const host = fakeHost(() => ({ paths: [], fileOps: [] }), { editMode: () => 'hashline' })
  const result = await toolCall(NEVER, { input: 'x' }, ctx, 'edit', host)
  assert.deepEqual(result, { block: true, reason: "tackbox: OMP's hashline parser finds no file in this edit; fix the edit input." })
  assert.deepEqual(ctx.notifications, [])
})

// The three shapes OMP 19.6.1 reports for a gate file: among the paths (sloppy, hashline, replace),
// as a move destination (patch, apply_patch), and from a magic description.
const GATE_SHAPES = {
  'among the inspected paths': { mode: 'sloppy', inspection: { paths: ['a', '.gitattributes'], fileOps: [] } },
  'as a move destination': { mode: 'apply_patch', inspection: { paths: ['a'], fileOps: [{ kind: 'move', path: 'a', to: '.gitattributes' }] } },
  'in a magic description': { mode: 'magic', inspection: { paths: [], fileOps: [] } },
}

test('a gate file among the paths, as a move destination, or in a magic description blocks the whole edit', async () => {
  const repo = localRepository('gate-shapes')
  writeFileSync(path.join(repo, 'a'), 'x\n')
  for (const [shape, { mode, inspection }] of Object.entries(GATE_SHAPES)) {
    const host = fakeHost(() => inspection, { editMode: () => mode, magicPaths: () => ['a', '.gitattributes'] })
    const ctx = context({ cwd: repo })
    const result = await toolCall(localCliCommand(), { input: 'x' }, ctx, 'edit', host)
    assert.equal(result.block, true, shape)
    assert.match(result.reason, /\.gitattributes takes only a complete new text/, shape)
    assert.match(result.reason, /replace it with `write`/, shape)
    assert.deepEqual(ctx.confirmations, [], shape)
  }
})

test('deleting a gate file is refused, also when the same call adds it back', async () => {
  const repo = localRepository('gate-delete')
  writeFileSync(path.join(repo, '.gitattributes'), '*.go linguist-generated\n')
  for (const inspection of [
    { paths: ['.gitattributes'], fileOps: [{ kind: 'delete', path: '.gitattributes' }] },
    { paths: ['.gitattributes', '.gitattributes'], fileOps: [{ kind: 'delete', path: '.gitattributes' }] },
  ]) {
    const result = await toolCall(localCliCommand(), { input: 'x' }, context({ cwd: repo }), 'edit', fakeHost(() => inspection))
    assert.equal(result.block, true)
    assert.match(result.reason, /deletes or moves away \.gitattributes/)
  }
})

test('a gate write asks once with the raw added line and its path; removals pass unasked', async () => {
  const repo = localRepository('gate-write')
  const ask = context({ cwd: repo })
  const content = '*.bin binary\n  *.go linguist-generated\n'
  assert.equal(await toolCall(localCliCommand(), { path: 'sub/.gitattributes', content }, ask, 'write'), undefined)
  assert.deepEqual(ask.confirmations.map(item => item.reason), [
    'sub/.gitattributes exclusion line added:   *.go linguist-generated',
  ])
  writeFileSync(path.join(repo, '.gitattributes'), '*.go linguist-generated\n*.bin binary\n')
  const free = context({ cwd: repo })
  assert.equal(await toolCall(localCliCommand(), { path: '.gitattributes', content: '*.bin binary\n' }, free, 'write'), undefined)
  assert.deepEqual(free.confirmations, [])
})

test('a gate write OMP would strip prefixes from is refused before any ask', async () => {
  const repo = localRepository('gate-prefixed')
  const ctx = context({ cwd: repo })
  const host = fakeHost(undefined, { rewrites: () => true })
  const result = await toolCall(localCliCommand(), { path: '.gitattributes', content: '1:*.go linguist-generated\n' }, ctx, 'write', host)
  assert.equal(result.block, true)
  assert.match(result.reason, /Re-read \.gitattributes raw and send its clean text/)
  assert.deepEqual(ctx.confirmations, [])
})

test('a write through a symlink to .gitattributes is gated as .gitattributes', async () => {
  const repo = localRepository('gate-alias')
  writeFileSync(path.join(repo, '.gitattributes'), '')
  symlinkSync(path.join(repo, '.gitattributes'), path.join(repo, 'alias.txt'))
  const ctx = context({ cwd: repo, hasUI: false })
  const result = await toolCall(localCliCommand(), { path: 'alias.txt', content: '*.go linguist-generated\n' }, ctx, 'write')
  assert.equal(result.block, true)
  assert.match(result.reason, /^\.gitattributes exclusion line added: \*\.go linguist-generated/)
  assert.match(result.reason, /nobody can approve from this session/)
})

test('deleting a committed file with an approved marker reports the orphaned approval at once', async () => {
  const repo = localRepository('delete-approved')
  const gone = path.join(repo, 'gone.py')
  writeFileSync(gone, MARKER)
  mkdirSync(path.join(repo, '.tackbox'))
  writeFileSync(path.join(repo, '.tackbox', 'approvals'), 'gone.py: no-report: caller tolerates this failure\n')
  execFileSync('git', ['add', 'gone.py', '.tackbox'], { cwd: repo })
  execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'base'], { cwd: repo })
  rmSync(gone)
  const ctx = context({ cwd: repo })
  const result = await toolResult(localCliCommand(), { details: { path: gone, sourcePath: gone, op: 'delete' } }, ctx)
  assert.equal(result.isError, true)
  assert.equal(ctx.notifications.length, 1)
  assert.match(ctx.notifications[0].text, /^tackbox: \.tackbox\/approvals:1: approval has no matching marker/)
})

test('a subagent gets one marker approved in the main session, and its finding is gone', async () => {
  const repo = localRepository('approve-marker')
  const file = path.join(repo, 'a.py')
  writeFileSync(file, 'def run():\n    try:\n        work()\n    except ValueError:\n        # no-report: the caller retries\n        pass\n')
  const sessionManager = { getArtifactsDir: () => repo, getArtifactManager: () => ({ dir: repo }) }
  const main = { ...context({ cwd: repo }), agent: { kind: 'main', id: 'Main', name: 'main' }, sessionManager }
  const child = {
    ...context({ cwd: repo, hasUI: false }), agent: { kind: 'sub', id: 'Fixer', parentId: 'Main', name: 'task' }, sessionManager,
  }
  const asked = []
  main.ui.approve = async prompt => {
    asked.push(prompt.full)
    return 'once'
  }
  const changes = []
  const openJournal = async () => async change => { changes.push([change.agent, change.parent]) }
  const owner = load(fakeHost(), openJournal)
  const tools = []
  load(fakeHost(), openJournal, tools)
  const lint = () => toolResult(localCliCommand(), { details: { path: file, op: 'update' } }, child)
  assert.match((await lint()).content.at(-1).text, /unapproved no-report marker/)
  await owner.get('session_start')({}, main)
  const result = await withCommand(localCliCommand(), () => (
    tools[0].execute('call', { path: 'a.py', line: 5 }, undefined, undefined, child)
  ))
  await owner.get('session_shutdown')({}, main)
  assert.equal(result.isError, false, result.content[0].text)
  assert.equal(asked.length, 1)
  assert.equal(
    readFileSync(path.join(repo, '.tackbox', 'approvals'), 'utf8'), 'a.py#run: no-report: the caller retries\n',
  )
  assert.deepEqual(changes, [['Fixer', 'Main']])
  assert.equal(await lint(), undefined)
})

test('a move with identical text is checked at both ends, not skipped as unchanged', async () => {
  const record = path.join(DIR, `move-${stubs}.json`)
  const [source, destination] = ['moved-from.js', 'moved-to.js'].map(name => path.join(DIR, name))
  const details = { path: destination, sourcePath: source, move: destination, op: 'update', diff: '', oldText: 'x\n', newText: 'x\n' }
  await toolResult(recording(record), { details })
  const sent = JSON.parse(readFileSync(record, 'utf8')).targets
  assert.deepEqual(sent.map(target => [path.basename(target.path), target.op, target.expectedPresent]), [
    ['moved-from.js', 'move', false],
    ['moved-to.js', 'move', true],
  ])
})
