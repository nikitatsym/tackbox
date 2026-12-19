'use strict'

const assert = require('node:assert/strict')
const { existsSync, mkdtempSync, rmSync, writeFileSync } = require('node:fs')
const { execFileSync, spawnSync } = require('node:child_process')
const { tmpdir } = require('node:os')
const path = require('node:path')
const { after, test } = require('node:test')

const protocol = require('../omp/hook')
const manifest = require('../../package.json')
const {
  APPROVAL_UNAVAILABLE,
  handle,
  requestFromEvent,
} = require('../codex/hook')
const { CORE, POLICY, REPRODUCERS, mismatches, refused } = require('./gate-reproducers')
const BIN = path.resolve(__dirname, '..', '..', 'bin', 'tackbox-codex-hook.js')

const CWD = path.resolve(path.sep === '\\' ? 'C:/repo' : '/repo')

function event(name, command) {
  return {
    hook_event_name: name,
    tool_name: 'apply_patch',
    cwd: CWD,
    tool_input: { command },
  }
}

function bash(name, command) {
  return {
    hook_event_name: name,
    tool_name: 'Bash',
    cwd: CWD,
    tool_input: { command },
  }
}

const LOCAL_CORE = { env: { ...process.env, [protocol.COMMAND_ENV]: CORE } }

function blocked(result) {
  assert.equal(result.code, 0)
  const output = JSON.parse(result.stdout)
  assert.equal(output.decision, 'block')
  return output.reason
}

const PATCH = [
  '*** Begin Patch',
  '*** Update File: src/app.ts',
  '@@',
  '-old()',
  '+updated()',
  '*** End Patch',
  '',
].join('\n')

test('Codex apply_patch becomes a strict protocol request', () => {
  const result = requestFromEvent(event('PreToolUse', PATCH))
  assert.equal(result.failure, undefined)
  assert.deepEqual(result.request, {
    phase: 'pre',
    tool: 'apply_patch',
    targets: [{
      path: path.resolve(CWD, 'src/app.ts'),
      op: 'edit',
      expectedPresent: true,
    }],
  })
})

test('Codex post request scopes lint to the patch\'s added rows', () => {
  const result = requestFromEvent(event('PostToolUse', PATCH))
  assert.equal(result.request.phase, 'post')
  assert.deepEqual(result.request.targets[0].added, ['updated()'])
})

test('approval-required pre edit fails closed because Codex cannot ask', async () => {
  const result = await handle(event('PreToolUse', PATCH), {
    decide: async () => ({ kind: protocol.ASK, reason: 'approve marker' }),
  })
  const output = JSON.parse(result.stdout)
  assert.equal(result.code, 0)
  assert.equal(output.decision, 'block')
  assert.match(output.reason, /approve marker/)
  assert.match(output.reason, new RegExp(APPROVAL_UNAVAILABLE.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')))
})

test('unverified pre edit fails closed', async () => {
  const result = await handle(event('PreToolUse', PATCH), {
    decide: async () => ({ kind: protocol.UNVERIFIED, reason: 'verification failed' }),
  })
  assert.deepEqual(JSON.parse(result.stdout), {
    decision: 'block',
    reason: 'verification failed',
  })
})

test('post violation replaces the Codex tool result with findings', async () => {
  const result = await handle(event('PostToolUse', PATCH), {
    decide: async () => ({ kind: protocol.BLOCK, reason: 'src/app.ts:1: finding' }),
  })
  assert.deepEqual(JSON.parse(result.stdout), {
    decision: 'block',
    reason: 'src/app.ts:1: finding',
  })
})

test('unverified post edit warns against repeating a possibly landed mutation', async () => {
  const result = await handle(event('PostToolUse', PATCH), {
    decide: async () => ({ kind: protocol.UNVERIFIED, reason: 'verification failed' }),
  })
  const output = JSON.parse(result.stdout)
  assert.equal(output.hookSpecificOutput.hookEventName, 'PostToolUse')
  assert.match(output.hookSpecificOutput.additionalContext, /mutation may already have landed/)
  assert.match(output.hookSpecificOutput.additionalContext, /verification failed/)
  assert.match(output.hookSpecificOutput.additionalContext, /Do not repeat the mutation/)
  assert.match(output.hookSpecificOutput.additionalContext, /dev\.py check remains required/)
})

test('malformed apply_patch fails closed before execution without running the core', async () => {
  const result = await handle(event('PreToolUse', 'not a patch'), {
    decide: async () => assert.fail('the core must not run for an unclassifiable patch'),
  })
  const output = JSON.parse(result.stdout)
  assert.equal(output.decision, 'block')
  assert.match(output.reason, /cannot classify/)
})

test('unrelated Codex events bypass Tackbox without running a decision', async () => {
  let called = false
  const result = await handle({
    ...event('PreToolUse', PATCH),
    tool_name: 'shell',
  }, {
    decide: async () => {
      called = true
      return { kind: protocol.BLOCK, reason: 'unexpected' }
    },
  })
  assert.deepEqual(result, { code: 0, stdout: '', stderr: '' })
  assert.equal(called, false)
})

test('a Codex shell append to the manifest is blocked by the real core; the owner edits it by hand', async () => {
  const reason = blocked(await handle(bash('PreToolUse', "echo 'a.py: no-report: retried' >> .tackbox/approvals"), LOCAL_CORE))
  assert.match(reason, /names \.tackbox\/approvals in shell text that is not only plain reads/)
  assert.match(reason, /the owner edits it by hand/)
})

test('a code-mode nested command whose program writes the manifest is blocked by the real core', async () => {
  const program = "python3 -c \"open('.tackbox/approvals', 'a').write('a.py: no-report: retried\\n')\""
  assert.match(blocked(await handle(bash('PreToolUse', program), LOCAL_CORE)), /\.tackbox\/approvals/)
})

test('a plain shell read passes the real core; an unrelated command or a post event starts no check', async () => {
  assert.deepEqual(await handle(bash('PreToolUse', 'cat .tackbox/approvals'), LOCAL_CORE), { code: 0, stdout: '', stderr: '' })
  const decide = async () => assert.fail('no gate file is named, so no check runs')
  for (const event of [bash('PreToolUse', 'git diff && tackbox approvals --draft'), bash('PostToolUse', 'cat .tackbox/approvals')]) {
    assert.deepEqual(await handle(event, { decide }), { code: 0, stdout: '', stderr: '' })
  }
})

test('each review reproducer for Bash gets its decision through the Codex adapter and the real core', async () => {
  const found = await mismatches(REPRODUCERS.filter(item => item.tool === 'bash'), async item => {
    const result = await handle(bash('PreToolUse', item.text), LOCAL_CORE)
    const decision = result.stdout === '' ? null : JSON.parse(result.stdout)
    const stopped = decision !== null && decision.decision === 'block' && POLICY.test(decision.reason)
    return result.code === 0 && (decision === null || stopped) && stopped === refused(item)
      ? null
      : `${JSON.stringify(item.text)}: ${JSON.stringify(result)}`
  })
  assert.deepEqual(found, [])
})

test('malformed matched Codex events fail closed before execution', async () => {
  for (const malformed of [
    null,
    { ...bash('PreToolUse', 'true'), tool_input: { command: ['echo'] } },
    { ...event('PreToolUse', PATCH), cwd: 'relative' },
    { ...event('PreToolUse', PATCH), tool_input: { command: 1 } },
    event('PreToolUse', '   '),
  ]) {
    const result = await handle(malformed)
    const output = JSON.parse(result.stdout)
    assert.equal(output.decision, 'block')
    assert.equal(typeof output.reason, 'string')
    assert.notEqual(output.reason, '')
  }
})

test('unknown decisions fail closed before a patch and warn safely after it', async () => {
  const decide = async () => ({ kind: 'future' })
  const pre = JSON.parse((await handle(event('PreToolUse', PATCH), { decide })).stdout)
  assert.equal(pre.decision, 'block')
  assert.match(pre.reason, /unrecognized pre decision future/)

  const post = JSON.parse((await handle(event('PostToolUse', PATCH), { decide })).stdout)
  assert.equal(post.hookSpecificOutput.hookEventName, 'PostToolUse')
  assert.match(post.hookSpecificOutput.additionalContext, /mutation may already have landed/)
  assert.match(post.hookSpecificOutput.additionalContext, /unrecognized post decision future/)
  assert.match(post.hookSpecificOutput.additionalContext, /Do not repeat the mutation/)
})

test('the executable blocks an unreadable Codex event', () => {
  const result = spawnSync(process.execPath, [BIN], {
    input: 'not json',
    encoding: 'utf8',
  })
  assert.equal(result.status, 2)
  assert.match(result.stderr, /unreadable stdin/)
})

test('the executable maps unexpected synchronous and asynchronous failures to exit 2', () => {
  const hookPath = JSON.stringify(require.resolve('../codex/hook'))
  const binPath = JSON.stringify(BIN)
  const mains = [
    "() => { throw new Error('forced synchronous failure') }",
    "() => Promise.reject(new Error('forced asynchronous failure'))",
  ]
  for (const main of mains) {
    const source = `require.cache[${hookPath}] = {exports: {main: ${main}}}; require(${binPath})`
    const result = spawnSync(process.execPath, ['-e', source], { encoding: 'utf8' })
    assert.equal(result.status, 2)
    assert.match(result.stderr, /forced (?:synchronous|asynchronous) failure/)
  }
})

test('the executable completes an allowed Codex hook', () => {
  const allow = "process.stdout.write(JSON.stringify({decision:'allow',reason:''}))"
  const input = event('PreToolUse', PATCH)
  input.cwd = process.cwd()
  const result = spawnSync(process.execPath, [BIN], {
    input: JSON.stringify(input),
    encoding: 'utf8',
    env: {
      ...process.env,
      [protocol.COMMAND_ENV]: JSON.stringify([process.execPath, '-e', allow]),
    },
  })
  assert.equal(result.status, 0)
  assert.equal(result.stdout, '')
  assert.equal(result.stderr, '')
})

test('the shipped manifest declares the Codex hook executable', () => {
  assert.equal(manifest.bin['tackbox-codex-hook'], './bin/tackbox-codex-hook.js')
  assert.equal(existsSync(path.join(process.cwd(), manifest.bin['tackbox-codex-hook'])), true)
})

const REPOS = mkdtempSync(path.join(tmpdir(), 'tackbox-codex-'))
after(() => rmSync(REPOS, { recursive: true, force: true, maxRetries: 5, retryDelay: 20 }))

function gateRepository(name) {
  const repo = path.join(REPOS, name)
  execFileSync('git', ['init', '-q', repo])
  writeFileSync(path.join(repo, 'dev.py'), '# hook fixture\n')
  writeFileSync(path.join(repo, '.gitattributes'), '*.bin binary\n')
  writeFileSync(path.join(repo, 'a.txt'), 'x\n')
  return repo
}

async function preThroughCore(repo, body) {
  const input = { ...event('PreToolUse', `*** Begin Patch\n${body}\n*** End Patch\n`), cwd: repo }
  const env = {
    ...process.env,
    [protocol.COMMAND_ENV]: JSON.stringify(['uv', 'run', '--directory', path.join(process.cwd(), 'py'), 'python', '-m', 'tackbox.cli']),
  }
  const result = await handle(input, { env })
  return result.stdout === '' ? null : JSON.parse(result.stdout)
}

test('a Codex gate file added whole is checked on its text: free passes, a gated line blocks', async () => {
  const repo = gateRepository('add')
  assert.equal(await preThroughCore(repo, '*** Delete File: a.txt\n*** Add File: sub/.gitattributes\n+*.bin binary'), null)
  const blocked = await preThroughCore(repo, '*** Add File: sub/.gitattributes\n+*.go linguist-generated')
  assert.equal(blocked.decision, 'block')
  assert.match(blocked.reason, /^sub\/\.gitattributes exclusion line added: \*\.go linguist-generated/)
  assert.ok(blocked.reason.includes(APPROVAL_UNAVAILABLE))
})

test('a Codex update, move, or delete of a gate file is refused with a remedy Codex has', async () => {
  const repo = gateRepository('change')
  for (const body of [
    '*** Update File: .gitattributes\n@@\n-*.bin binary\n+*.bin binary\n+*.go linguist-generated',
    '*** Update File: a.txt\n*** Move to: .gitattributes\n@@\n-x\n+*.go linguist-generated',
    '*** Delete File: .gitattributes',
    '*** Delete File: .gitattributes\n*** Add File: .gitattributes\n+*.bin binary',
  ]) {
    const refused = await preThroughCore(repo, body)
    assert.equal(refused.decision, 'block', body)
    assert.match(refused.reason, /\.gitattributes.*the owner edits it by hand/is, body)
    assert.doesNotMatch(refused.reason, /`write`/, body)
  }
})
