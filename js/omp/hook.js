const { spawn } = require('node:child_process')

const SUBCOMMAND = 'hook-protocol'
const TIMEOUT_MS = 20000
const DRAIN_MS = 500
const COMMAND_ENV = 'TACKBOX_OMP_COMMAND'

const ALLOW = 'allow'
const ASK = 'ask'
const BLOCK = 'block'
const UNVERIFIED = 'unverified'
const WIRE_WARN = 'warn'
const PHASE_KINDS = { pre: new Set([ALLOW, ASK, BLOCK]), post: new Set([ALLOW, BLOCK, WIRE_WARN]) }
const WIRE_FIELDS = new Set(['decision', 'reason', 'unverified'])
const DEFAULT_TIMERS = { set: setTimeout, clear: clearTimeout }

function request(phase, normalized) {
  return { phase, tool: normalized.tool, targets: normalized.targets }
}

// A bash, eval, or shell call's text, checked before it runs.
function textRequest(tool, text) {
  return { phase: 'pre', tool, text }
}

async function decide(event, options) {
  const argv = resolveArgv(options.env, options.version)
  if (argv.error !== null) return unverified(argv.error)
  const run = await execute(argv.value, event, options.timers || DEFAULT_TIMERS)
  if (run.failure !== null) return unverified(run.failure)
  if (run.code !== 0) {
    const detail = stderrSummary(run.stderr) || `${argv.value[0]} exited with ${run.code}`
    return unverified(detail)
  }
  const decoded = parseJson(run.stdout.trim())
  if (decoded.error !== null) return unverified(`unreadable hook decision (${decoded.error})`)
  return asDecision(decoded.value, event.phase)
}

function resolveArgv(env, version, subcommand = SUBCOMMAND) {
  const override = env[COMMAND_ENV]
  if (typeof override !== 'string' || override.trim() === '') {
    return { value: ['uvx', `tackbox@${version}`, subcommand], error: null }
  }
  const decoded = parseJson(override)
  const argv = decoded.value
  const usable =
    Array.isArray(argv) &&
    argv.length > 0 &&
    argv.every(value => typeof value === 'string' && value.trim() !== '')
  if (!usable) {
    return {
      value: null,
      error: `${COMMAND_ENV} must be a JSON array of argv strings; the tackbox hook did not run`,
    }
  }
  return { value: [...argv, subcommand], error: null }
}

function execute(argv, event, timers, spawnChild = spawn) {
  return new Promise(resolve => {
    let child
    // no-report: synchronous spawn failure resolves the protocol failure outcome.
    try {
      child = spawnChild(argv[0], argv.slice(1), {
        stdio: ['pipe', 'pipe', 'pipe'],
        windowsHide: true,
      })
    } catch (error) {
      resolve({ code: null, stdout: '', stderr: '', failure: `cannot run ${argv[0]}: ${message(error)}` })
      return
    }
    if (!child.stdin || !child.stdout || !child.stderr) {
      resolve({ code: null, stdout: '', stderr: '', failure: `cannot run ${argv[0]}: missing protocol stream` })
      return
    }
    let stdout = ''
    let stderr = ''
    let timer = null
    let settled = false
    let closed = false
    let closeCode = null
    let stdinFinished = false
    let stopped = null
    let drain = null
    const finish = (failure, code) => {
      if (settled) return
      settled = true
      if (timer !== null) timers.clear(timer)
      clearTimeout(drain)
      const said = failure === null ? '' : stderrSummary(stderr)
      resolve({ code, stdout, stderr, failure: said === '' ? failure : `${failure}: ${said}` })
    }
    // The child's last stderr often holds the cause, but a grandchild can keep the pipe open.
    const stop = failure => {
      if (settled || stopped !== null) return
      stopped = child.kill() ? failure : `${failure}; child had already exited`
      if (closed) finish(stopped, null)
      else drain = setTimeout(() => finish(stopped, null), DRAIN_MS)
    }
    const finishClose = () => {
      if (closed && stdinFinished) finish(null, closeCode)
    }
    timer = timers.set(() => {
      stop(`the tackbox hook timed out after ${TIMEOUT_MS / 1000}s`)
    }, TIMEOUT_MS)
    child.stdout.setEncoding('utf8')
    child.stdout.on('data', chunk => {
      stdout += chunk
    })
    child.stdout.on('error', error => {
      stop(`the tackbox hook stdout stream failed: ${message(error)}`)
    })
    child.stderr.setEncoding('utf8')
    child.stderr.on('data', chunk => {
      stderr += chunk
    })
    child.stderr.on('error', error => {
      stop(`the tackbox hook stderr stream failed: ${message(error)}`)
    })
    child.on('error', error => finish(stopped ?? `cannot run ${argv[0]}: ${message(error)}`, null))
    child.on('close', (code, signal) => {
      closed = true
      closeCode = code
      if (stopped !== null) finish(stopped, null)
      else if (code === null) finish(`${argv[0]} was killed by ${signal}`, null)
      else finishClose()
    })
    child.stdin.on('finish', () => {
      stdinFinished = true
      finishClose()
    })
    child.stdin.on('error', error => {
      stop(`the tackbox hook stdin stream failed: ${message(error)}`)
    })
    let input = null
    // no-report: a synchronous stdin failure has the same unverified outcome as EPIPE.
    try {
      input = JSON.stringify(event)
      child.stdin.end(input)
    } catch (error) {
      stop(`${input === null ? 'cannot serialize the hook event' : 'the tackbox hook stdin stream failed'}: ${message(error)}`)
    }
  })
}

function asDecision(payload, phase) {
  if (!isObject(payload)) return unverified('the hook decision was not a JSON object')
  const extra = Object.keys(payload).find(key => !WIRE_FIELDS.has(key))
  if (extra !== undefined) return unverified(`the hook decision carried an unexpected field ${JSON.stringify(extra)}`)
  if (!PHASE_KINDS[phase].has(payload.decision)) {
    return unverified(`unknown ${phase} hook decision ${JSON.stringify(payload.decision)}`)
  }
  if (typeof payload.reason !== 'string') {
    return unverified('the hook decision carried a non-string reason')
  }
  if (payload.decision === ALLOW && payload.reason !== '') {
    return unverified('the hook allow decision unexpectedly carried a reason')
  }
  if (payload.decision !== ALLOW && payload.reason.trim() === '') {
    return unverified('the hook decision omitted its required reason')
  }
  const detail = payload.unverified
  if (detail !== undefined && (typeof detail !== 'string' || detail.trim() === '')) {
    return unverified('the hook decision carried a malformed unverified detail')
  }
  if (detail !== undefined && (payload.decision === ALLOW || payload.decision === ASK)) {
    return unverified(`the hook ${payload.decision} decision unexpectedly carried an unverified detail`)
  }
  if (payload.decision === WIRE_WARN) {
    if (detail === undefined) return unverified('the hook warn decision omitted its unverified detail')
    return { ...unverified(payload.reason), unverified: detail }
  }
  return { kind: payload.decision, reason: payload.reason, unverified: detail || '' }
}

function parseJson(text) {
  // parse-skip: protocol JSON is intentionally parsed only at this boundary.
  // no-report: malformed JSON becomes an explicit unverified outcome.
  try {
    return { value: JSON.parse(text), error: null }
  } catch (error) {
    return { value: null, error: message(error) }
  }
}

function unverified(reason) {
  const text = String(reason)
  const prefixed = text.startsWith('tackbox') ? text : `tackbox: ${text}`
  return { kind: UNVERIFIED, reason: prefixed, unverified: prefixed }
}

function unverifiedPostMessage(reason) {
  const text = typeof reason === 'string' ? reason : String(reason)
  if (
    text.includes('The mutation may already have landed.') &&
    text.includes('Do not repeat the mutation; dev.py check remains required.')
  ) {
    return text
  }
  return [
    'The mutation may already have landed.',
    `Tackbox verification did not complete: ${text}`,
    'Do not repeat the mutation; dev.py check remains required.',
  ].join('\n')
}

// The first line names the failure, the last ends a traceback.
function stderrSummary(text) {
  const lines = String(text || '').split('\n').map(line => line.trim()).filter(line => line !== '')
  if (lines.length <= 1) return lines.join('')
  return `${lines[0]} ... ${lines[lines.length - 1]}`
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function message(error) {
  return String((error && error.message) || error)
}

module.exports = {
  ALLOW,
  ASK,
  BLOCK,
  UNVERIFIED,
  COMMAND_ENV,
  TIMEOUT_MS,
  decide,
  execute,
  request,
  textRequest,
  resolveArgv,
  asDecision,
  parseJson,
  stderrSummary,
  unverified,
  unverifiedPostMessage,
}
