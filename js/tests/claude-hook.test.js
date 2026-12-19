'use strict'

const assert = require('node:assert/strict')
const { mkdtempSync, readFileSync, rmSync, writeFileSync } = require('node:fs')
const { spawnSync } = require('node:child_process')
const { tmpdir } = require('node:os')
const path = require('node:path')
const { after, test } = require('node:test')

const protocol = require('../omp/hook')
const { handle } = require('../claude/hook')
const { CORE, POLICY, REPRODUCERS, mismatches, refused } = require('./gate-reproducers')

const BIN = path.resolve(__dirname, '..', '..', 'bin', 'tackbox-claude-hook.js')
const DIR = mkdtempSync(path.join(tmpdir(), 'tackbox-claude-'))
const NEVER = { env: { ...process.env, [protocol.COMMAND_ENV]: JSON.stringify(['definitely-not-a-tackbox-executable']) } }
const REAL = { env: { ...process.env, [protocol.COMMAND_ENV]: CORE } }
const ALLOWED = { code: 0, stdout: '', stderr: '' }

after(() => rmSync(DIR, { recursive: true, force: true, maxRetries: 5, retryDelay: 20 }))

function event(name, tool, input) {
  return { hook_event_name: name, tool_name: tool, cwd: DIR, tool_input: input }
}

function denial(result) {
  assert.equal(result.code, 0)
  const output = JSON.parse(result.stdout).hookSpecificOutput
  assert.equal(output.hookEventName, 'PreToolUse')
  assert.equal(output.permissionDecision, 'deny')
  return output.permissionDecisionReason
}

test('events outside the file tools and gate-naming Bash allow without starting the core', async () => {
  for (const ignored of [
    event('PreToolUse', 'Bash', { command: 'git status && tackbox approvals --draft' }),
    event('PreToolUse', 'Bash', { command: 'echo data > backup.gitattributes' }),
    event('PostToolUse', 'Bash', { command: 'echo x >> .gitattributes' }),
    event('PreToolUse', 'Read', { file_path: '/repo/.gitattributes' }),
    { hook_event_name: 'Notification', message: 'idle' },
  ]) {
    assert.deepEqual(await handle(ignored, NEVER), ALLOWED, JSON.stringify(ignored))
  }
})

test('a matched event the prefilter cannot decode is refused, never allowed', async () => {
  assert.match(denial(await handle(event('PreToolUse', 'Bash', { command: ['echo'] }), NEVER)), /no string command/)
  assert.match(denial(await handle(event('PreToolUse', 7, {}), NEVER)), /non-string tool name/)
  const post = await handle(event('PostToolUse', null, {}), NEVER)
  assert.equal(post.code, 1)
  assert.match(post.stderr, /mutation may already have landed[\s\S]*non-string tool name/)
  const unphased = await handle(['not', 'an', 'event'], NEVER)
  assert.equal(unphased.code, 2)
  assert.match(unphased.stderr, /non-object hook event/)
  const unreadable = spawnSync(process.execPath, [BIN], { input: 'not json', encoding: 'utf8' })
  assert.equal(unreadable.status, 2)
  assert.match(unreadable.stderr, /unreadable hook input/)
})

test('a file-tool event reaches the core whole, and the core answer comes back unchanged', async () => {
  const record = path.join(DIR, 'received.json')
  const core = path.join(DIR, 'core.cjs')
  writeFileSync(core, [
    "let input = ''",
    "process.stdin.on('data', chunk => { input += chunk })",
    `process.stdin.on('end', () => { require('node:fs').writeFileSync(${JSON.stringify(record)}, input + process.argv.slice(2).join(' ')); process.stdout.write('answer'); process.stderr.write('detail'); process.exitCode = 2 })`,
  ].join('\n'))
  const env = { ...process.env, [protocol.COMMAND_ENV]: JSON.stringify([process.execPath, core]) }
  for (const tool of ['Edit', 'Write', 'MultiEdit']) {
    const sent = event('PostToolUse', tool, { file_path: path.join(DIR, 'a.py') })
    assert.deepEqual(await handle(sent, { env }), { code: 2, stdout: 'answer', stderr: 'detail' })
    assert.equal(readFileSync(record, 'utf8'), `${JSON.stringify(sent)}hook`)
  }
})

test('a core that cannot start denies before a call and warns after it', async () => {
  const edit = { file_path: path.join(DIR, 'a.py'), old_string: 'a', new_string: 'b' }
  assert.match(denial(await handle(event('PreToolUse', 'Edit', edit), NEVER)), /cannot run definitely-not-a-tackbox-executable/)
  const post = await handle(event('PostToolUse', 'Edit', edit), NEVER)
  assert.equal(post.code, 1)
  assert.match(post.stderr, /Do not repeat the mutation/)
})

let cores = 0

// A core that reads the whole event, then runs `body`.
function core(body) {
  const file = path.join(DIR, `core-${cores++}.cjs`)
  writeFileSync(file, `process.stdin.resume(); process.stdin.on('end', () => { ${body} })`)
  return { env: { ...process.env, [protocol.COMMAND_ENV]: JSON.stringify([process.execPath, file]) } }
}

test('before a call, a started core that fails or answers off the hook wire is a denial', async () => {
  const append = event('PreToolUse', 'Bash', { command: 'echo x >> .tackbox/approvals' })
  assert.match(denial(await handle(append, core('process.exitCode = 1'))), /exited with 1/)
  const crashed = core("process.stderr.write('Traceback (most recent call last):\\nKeyError: x\\n'); process.exitCode = 1")
  assert.match(denial(await handle(append, crashed)), /Traceback \(most recent call last\): \.\.\. KeyError: x/)
  const allowing = { hookEventName: 'PreToolUse', permissionDecision: 'allow', permissionDecisionReason: 'fine' }
  for (const output of ['not json', '{}', '[]', JSON.stringify({ hookSpecificOutput: allowing })]) {
    const reason = denial(await handle(append, core(`process.stdout.write(${JSON.stringify(output)})`)))
    assert.match(reason, /unexpected output/, output)
  }
})

test('before a call, the core answers by silence or one ask or deny decision, which pass through', async () => {
  const append = event('PreToolUse', 'Bash', { command: 'echo x >> .tackbox/approvals' })
  const silent = core("process.stderr.write('Installed 14 packages')")
  assert.deepEqual(await handle(append, silent), { code: 0, stdout: '', stderr: 'Installed 14 packages' })
  for (const permissionDecision of ['ask', 'deny']) {
    const answer = `${JSON.stringify({ hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision, permissionDecisionReason: 'why' } })}\n`
    const result = await handle(append, core(`process.stdout.write(${JSON.stringify(answer)})`))
    assert.deepEqual(result, { code: 0, stdout: answer, stderr: '' })
  }
})

test('each review reproducer for Bash gets its decision through the prefilter and the real core', async () => {
  const cases = REPRODUCERS.filter(item => item.tool === 'bash')
  const found = await mismatches(cases, async item => {
    const result = await handle(event('PreToolUse', 'Bash', { command: item.text }), REAL)
    const decision = result.stdout === '' ? null : JSON.parse(result.stdout).hookSpecificOutput
    const denied = decision !== null && decision.permissionDecision === 'deny' && POLICY.test(decision.permissionDecisionReason)
    return result.code === 0 && (decision === null || denied) && denied === refused(item)
      ? null
      : `${JSON.stringify(item.text)}: ${JSON.stringify(result)}`
  })
  assert.deepEqual(found, [])
})
