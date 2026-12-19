'use strict'

const fs = require('node:fs')
const manifest = require('../../package.json')
const protocol = require('../omp/hook')
const payload = require('../omp/payload')

const PRE = 'PreToolUse'
const POST = 'PostToolUse'
const FILE_TOOLS = new Set(['Edit', 'Write', 'MultiEdit'])
const SUBCOMMAND = 'hook'
// Claude Code enforces each hook's own timeout, so the core gets no shorter one.
const NO_TIMEOUT = { set: () => null, clear: () => {} }
const ALLOWED = { code: 0, stdout: '', stderr: '' }

// Whether an event needs the Python core: every file-tool event, and a Bash
// call before it runs whose command names a gate file.
function route(event) {
  if (!isObject(event)) return { failure: 'Claude Code supplied a non-object hook event' }
  const phase = event.hook_event_name
  if (phase !== PRE && phase !== POST) return { ignored: true }
  const tool = event.tool_name
  if (typeof tool !== 'string') return { phase, failure: 'Claude Code supplied a non-string tool name' }
  if (FILE_TOOLS.has(tool)) return { phase }
  if (tool !== 'Bash' || phase !== PRE) return { ignored: true }
  const input = event.tool_input
  if (!isObject(input) || typeof input.command !== 'string') {
    return { phase, failure: 'Claude Code supplied a Bash call with no string command' }
  }
  return payload.namesGate(input.command) ? { phase } : { ignored: true }
}

// The core's own answer for a routed event, or a refusal when it cannot give one.
async function handle(event, options = {}) {
  const routed = route(event)
  if (routed.ignored) return ALLOWED
  if (routed.failure) return refusal(routed.phase, routed.failure)
  const argv = protocol.resolveArgv(options.env || process.env, options.version || manifest.version, SUBCOMMAND)
  if (argv.error !== null) return refusal(routed.phase, argv.error)
  const run = await protocol.execute(argv.value, event, NO_TIMEOUT)
  if (run.failure !== null) return refusal(routed.phase, run.failure)
  if (run.code === null) return refusal(routed.phase, `${argv.value[0]} was killed before it decided`)
  return { code: run.code, stdout: run.stdout, stderr: run.stderr }
}

// Before a call a denial; after it, the unverified warning `tackbox hook` gives;
// with no phase known, exit 2, which blocks a call and shows the reason after one.
function refusal(phase, reason) {
  const text = protocol.unverified(reason).reason
  if (phase === PRE) {
    const decision = { hookEventName: PRE, permissionDecision: 'deny', permissionDecisionReason: text }
    return { code: 0, stdout: `${JSON.stringify({ hookSpecificOutput: decision })}\n`, stderr: '' }
  }
  if (phase === POST) return { code: 1, stdout: '', stderr: `${protocol.unverifiedPostMessage(text)}\n` }
  return { code: 2, stdout: '', stderr: `${text}\n` }
}

async function main() {
  const event = protocol.parseJson(fs.readFileSync(0, 'utf8'))
  const result = event.error === null
    ? await handle(event.value)
    : refusal(null, `Claude Code supplied unreadable hook input: ${event.error}`)
  if (result.stdout) process.stdout.write(result.stdout)
  if (result.stderr) process.stderr.write(result.stderr)
  process.exitCode = result.code
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

module.exports = { handle, main, route }
