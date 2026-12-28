const { spawn } = require('node:child_process')
const { createHash } = require('node:crypto')
const { appendFileSync, existsSync, mkdirSync, readFileSync } = require('node:fs')
const path = require('node:path')
const { isDeepStrictEqual } = require('node:util')

const hook = require('./hook')
const { version } = require('../../package.json')

const TOOL = 'tackbox_approve'
const TITLE = 'tackbox approval'
const SUBCOMMAND = 'approval-request'
const MANIFEST = '.tackbox/approvals'
// The first inspection runs linters. This deadline never applies to the dialog.
const TIMEOUT_MS = 120000
const NO_TIMER = { set: () => null, clear: () => {} }
const RECORD_ATTEMPTS = 3
const CONTEXT_CLIP = 160
const APPROVE = 'Approve'
const DENY = 'Deny'
// Source text can carry escape and bidi characters that would redraw the question around it.
const UNSEEN = /(?![\n\t])[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu
// Unrelated manifest additions must not invalidate consent.
const CONSENT_FIELDS = ['root', 'file', 'line', 'entry', 'approved', 'places', 'source']

const DESCRIPTION =
  'Ask the owner to approve one tackbox suppression marker already written in a file. ' +
  'Pass the file and the line the marker is on. The owner sees the code, the marker with its reason, and the ' +
  'finding it suppresses; on approval tackbox adds the manifest line itself, so do not write the manifest. ' +
  'Otherwise nothing is approved: fix the code and remove the marker. ' +
  'Fix the code first; ask only for a finding that has no reasonable fix. Do not ask in chat beforehand: ' +
  'this call is the one question, and it shows the code. Works from a subagent too.'
const DECLINED =
  'Not approved: the owner declined, closed the request, or sent a message instead, and nothing was recorded. ' +
  'Fix the code so that it needs no marker, then remove the marker.'
const CANCELLED = 'The approval request was cancelled, and nothing was recorded.'
const BUSY = `Not approved: ${MANIFEST} kept changing while the answer was being recorded. Nothing was added; ask again.`

function tool(pi, hostSource, send) {
  return {
    name: TOOL,
    label: TITLE,
    description: DESCRIPTION,
    approval: 'write',
    // The default bash deadline would interrupt the owner.
    loadMode: 'essential',
    parameters: pi.zod.object({
      path: pi.zod.string().describe('File that holds the marker'),
      line: pi.zod.number().int().min(1).describe('1-based line the marker is on'),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      const host = await hostSource
      if (host.failure) throw new Error(host.failure)
      const file = host.resolve(host.unwrap(params.path), ctx.cwd)
      const result = await send({ path: file, line: params.line }, ctx, signal)
      return { content: [{ type: 'text', text: result.text }], isError: !result.approved }
    },
  }
}

function handler(openJournal) {
  return async (request, ctx, requester, signal) => {
    const artifacts = ctx.sessionManager.getArtifactsDir()
    // Discover journal incompatibilities before requesting approval.
    const journal = artifacts === null ? null : await openJournal(artifacts)
    const shown = await inspect(request, true, signal)
    if (shown.refusal) return refused(shown.refusal.reason)
    if (!shown.candidate.finding) throw new Error('tackbox could not check the marker: the answer names no check result')
    const approved = await consent(ctx.ui, question(shown.candidate, requester), signal)
    if (signal?.aborted) return refused(CANCELLED)
    if (!approved) return refused(DECLINED)
    return record(request, shown.candidate, requester, journal, signal)
  }
}

// A default confirm() can approve on Enter while the owner is typing a message.
async function consent(ui, text, signal) {
  if (typeof ui.approve === 'function') {
    return (await ui.approve({ full: text, compact: text }, { signal })) === 'once'
  }
  return (await ui.select(text, [APPROVE, DENY], { signal, approval: true, initialIndex: 1 })) === APPROVE
}

async function record(request, shown, requester, journal, signal) {
  const file = path.join(shown.root, MANIFEST)
  for (let attempt = 0; attempt < RECORD_ATTEMPTS; attempt += 1) {
    const now = await inspect(request, false, signal)
    if (signal?.aborted) return refused(CANCELLED)
    if (now.refusal) return refused(stale(now.refusal.reason))
    const changed = CONSENT_FIELDS.filter(field => !isDeepStrictEqual(now.candidate[field], shown[field]))
    if (changed.length > 0) return refused(stale(`changed: ${changed.join(', ')}`))
    // Do not yield to another callback between rechecking the files and appending.
    const before = existsSync(file) ? readFileSync(file) : null
    if (digest(before) !== now.candidate.manifest) continue
    if (digest(readFileSync(path.join(shown.root, shown.file))) !== shown.source) {
      return refused(stale('changed: source'))
    }
    const added = addition(before, shown.entry)
    const text = before === null ? null : before.toString('utf8')
    const change = {
      agent: requester.id,
      parent: requester.parentId,
      tool: TOOL,
      path: file,
      before: text,
      after: `${text ?? ''}${added}`,
    }
    mkdirSync(path.dirname(file), { recursive: true })
    // Replacing the file could lose a concurrent append.
    appendFileSync(file, added)
    try {
      if (journal !== null) await journal(change)
    } catch (error) {
      throw new Error(unconfirmed(file, shown.entry, error), { cause: error })
    }
    return { approved: true, text: `Approved. tackbox added this line to ${MANIFEST} in ${shown.root}:\n${shown.entry}` }
  }
  return refused(BUSY)
}

async function inspect(request, finding, signal) {
  const argv = hook.resolveArgv(process.env, version, SUBCOMMAND)
  if (argv.error !== null) throw new Error(argv.error)
  const deadline = AbortSignal.timeout(TIMEOUT_MS)
  const stop = signal === undefined ? deadline : AbortSignal.any([signal, deadline])
  const run = await hook.execute(argv.value, { ...request, finding }, NO_TIMER, (command, args, options) => (
    spawn(command, args, { ...options, signal: stop })
  ))
  if (signal?.aborted) return { refusal: { reason: CANCELLED } }
  if (run.failure !== null) {
    const failure = deadline.aborted ? `no answer within ${TIMEOUT_MS / 1000}s` : run.failure
    throw new Error(`tackbox could not check the marker: ${failure}`)
  }
  if (run.code !== 0) {
    const detail = hook.stderrSummary(run.stderr) || `${argv.value[0]} exited with ${run.code}`
    throw new Error(`tackbox could not check the marker: ${detail}`)
  }
  const decoded = hook.parseJson(run.stdout.trim())
  const answer = decoded.value
  if (!answer || Boolean(answer.refusal) === Boolean(answer.candidate)) {
    throw new Error(`tackbox could not check the marker: unreadable answer (${decoded.error ?? 'no single result'})`)
  }
  return answer
}

function question(candidate, requester) {
  const { root, file, line, entry, approved, places, finding } = candidate
  const single = places.length === 1
  const subject = single ? `the marker at ${file}:${line}` : `one more of ${places.length} identical markers in ${file}`
  const parts = [`tackbox: ${requester.id} asks you to approve ${subject}\nin ${root}`, ...places.map(excerpt)]
  if (!single) {
    parts.push(`Approved now: ${approved} of ${places.length}. ${MANIFEST} keeps only this count, not which place it is for.`)
  }
  parts.push(`What the marker suppresses:\n${finding}`, `Approving adds one line to ${MANIFEST}:\n${entry}`)
  return parts.join('\n\n').replace(UNSEEN, char => `<U+${char.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}>`)
}

function excerpt(place) {
  return place.context
    .map(({ line, text }) => `${line === place.line ? '>' : ' '} ${line}  ${clip(text)}`)
    .join('\n')
}

function clip(text) {
  return text.length > CONTEXT_CLIP ? `${text.slice(0, CONTEXT_CLIP)}...` : text
}

function addition(before, entry) {
  const eol = before !== null && before.includes('\r\n') ? '\r\n' : '\n'
  const unterminated = before !== null && before.length > 0 && before.at(-1) !== 0x0a
  return `${unterminated ? eol : ''}${entry}${eol}`
}

function digest(bytes) {
  return bytes === null ? null : createHash('sha256').update(bytes).digest('hex')
}

function stale(detail) {
  return `Not approved: the code or its approvals changed while the owner was deciding, so the answer no longer applies ` +
    `(${detail}). Nothing was recorded; ask again if the marker is still needed.`
}

function unconfirmed(file, entry, error) {
  return `Approved and recorded: tackbox added this line to ${file}, so do not ask again or add it yourself:\n${entry}\n` +
    `OMP's change journal did not confirm the change (${String((error && error.message) || error)}), ` +
    'so commit.draft() may leave the line out; check the draft and select the line there.'
}

function refused(text) {
  return { approved: false, text }
}

module.exports = { handler, tool }
