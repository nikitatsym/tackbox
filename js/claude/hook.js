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
const PRE_DECISIONS = new Set(['ask', 'deny'])
const DECISION_FIELDS = ['hookEventName', 'permissionDecision', 'permissionDecisionReason']
const OUTPUT_CLIP = 120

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
  if (routed.phase === PRE) return preAnswer(argv.value[0], run)
  return { code: run.code, stdout: run.stdout, stderr: run.stderr }
}

// Before a call the core answers by silence (allow) or by one ask or deny
// decision; any other exit or output is no answer, and the call is denied.
function preAnswer(command, run) {
  if (run.code !== 0) {
    return refusal(PRE, protocol.stderrSummary(run.stderr) || `${command} exited with ${run.code}`)
  }
  const text = run.stdout.trim()
  if (text === '') return { code: 0, stdout: '', stderr: run.stderr }
  const body = protocol.parseJson(text).value
  const decision = isObject(body) && Object.keys(body).length === 1 ? body.hookSpecificOutput : undefined
  const answered =
    isObject(decision) &&
    Object.keys(decision).every(key => DECISION_FIELDS.includes(key)) &&
    decision.hookEventName === PRE &&
    PRE_DECISIONS.has(decision.permissionDecision) &&
    typeof decision.permissionDecisionReason === 'string' &&
    decision.permissionDecisionReason.trim() !== ''
  if (!answered) {
    const shown = text.length > OUTPUT_CLIP ? `${text.slice(0, OUTPUT_CLIP)}...` : text
    return refusal(PRE, `${command} answered with unexpected output: ${shown}`)
  }
  return { code: 0, stdout: run.stdout, stderr: run.stderr }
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
