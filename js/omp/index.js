const payload = require('./payload')
const hook = require('./hook')
const approve = require('./approve')
const { bindApprovalRoute } = require('./approval-route')
const manifest = require('../../package.json')

const CONFIRM_TITLE = 'tackbox approval'
const NO_UI_NOTE =
  'This needs the owner\'s approval, and nobody can approve from this session (it has no UI, as in a subagent),' +
  ' so tackbox blocked the call. For one suppression marker, call tackbox_approve with its file and line: it shows' +
  ' the owner the code in the main session, so do not ask in chat first or rewrite the manifest.' +
  ' The main agent or the owner must make any other change.'
const NO_DIALOG_NOTE = 'This OMP session has no confirmation dialog, so tackbox blocked the call unapproved.'
const NOT_APPROVED = 'tackbox: not approved (the dialog was declined or dismissed), so the call did not run.'
const FINDINGS = 'tackbox found issues after this change:'
const FILE_TOOLS = new Set(['edit', 'write'])
// The input field holding each text tool's command or code.
const TEXT_FIELDS = new Map([['bash', 'command'], ['eval', 'code']])

// Module state is shared with subagents' UI-less bindings, which notify through the last session with a UI.
let ownerUi = null

module.exports = function tackbox(pi, host, openJournal) {
  pi.setLabel('tackbox')
  pi.registerTool(approve.tool(pi, host, bindApprovalRoute(pi, approve.handler(openJournal))))
  pi.on('session_start', (_event, ctx) => rememberOwner(ctx))
  pi.on('tool_call', (event, ctx) => onToolCall(event, ctx, host))
  pi.on('tool_result', (event, ctx) => onToolResult(event, ctx, host))
}

async function onToolCall(event, ctx, hostSource) {
  rememberOwner(ctx)
  if (TEXT_FIELDS.has(event.toolName)) return onTextCall(event, ctx)
  if (!FILE_TOOLS.has(event.toolName)) return undefined
  const host = await hostSource
  if (host.failure) return applyPre(hook.unverified(host.failure), ctx)
  const mode = event.toolName === 'edit' ? host.editMode(ctx) : null
  const normalized = payload.normalize(event.toolName, event.input, ctx.cwd, host, mode)
  if (normalized.failure) return applyPre(hook.unverified(normalized.failure), ctx)
  if (normalized.refusal) return { block: true, reason: normalized.refusal }
  if (normalized.targets.length === 0) return undefined
  const decision = await hook.decide(hook.request('pre', normalized), options(ctx))
  return applyPre(decision, ctx)
}

// bash and eval name no file; a text that names a gate file is checked before it runs.
async function onTextCall(event, ctx) {
  const field = TEXT_FIELDS.get(event.toolName)
  const input = event.input
  const text = input !== null && typeof input === 'object' ? input[field] : undefined
  if (typeof text !== 'string') {
    return applyPre(
      hook.unverified(`tackbox cannot verify this hook event: OMP supplied a ${event.toolName} call with no string ${field}`),
      ctx,
    )
  }
  if (!payload.namesGate(text)) return undefined
  return applyPre(await hook.decide(hook.textRequest(event.toolName, text), options(ctx)), ctx)
}

async function onToolResult(event, ctx, hostSource) {
  rememberOwner(ctx)
  if (!FILE_TOOLS.has(event.toolName)) return undefined
  const host = await hostSource
  if (host.failure) return applyPost(hook.unverified(host.failure), event, ctx)
  const normalized = payload.normalizeResult(
    event.toolName,
    event.details,
    event.input,
    ctx.cwd,
    event.isError,
    host,
  )
  if (normalized.failure) return applyPost(hook.unverified(normalized.failure), event, ctx)
  if (normalized.targets.length === 0) return undefined
  const decision = await hook.decide(hook.request('post', normalized), options(ctx))
  return applyPost(decision, event, ctx)
}

async function applyPre(decision, ctx) {
  if (decision.unverified) {
    notify(ctx, `tackbox blocked a change it could not check:\n${decision.unverified}`, 'error')
    return { block: true, reason: decision.reason }
  }
  if (decision.kind === hook.BLOCK) return { block: true, reason: decision.reason }
  if (decision.kind === hook.ALLOW) return undefined
  if (!ctx.hasUI) {
    notify(ctx, `tackbox blocked a change that needs your approval:\n${decision.reason}`, 'warning')
    return { block: true, reason: `${decision.reason}\n\n${NO_UI_NOTE}` }
  }
  if (typeof ctx.ui.confirm !== 'function') return { block: true, reason: `${decision.reason}\n\n${NO_DIALOG_NOTE}` }
  // Enter may belong to a message the owner was typing when the dialog opened.
  if ((await ctx.ui.confirm(CONFIRM_TITLE, decision.reason, { initialIndex: 1 })) === true) return undefined
  return { block: true, reason: `${NOT_APPROVED}\n${decision.reason}` }
}

function applyPost(decision, event, ctx) {
  if (decision.kind === hook.BLOCK) {
    notify(ctx, `tackbox: ${decision.reason}`, 'warning')
    return { content: appended(event, `${FINDINGS}\n${decision.reason}`), isError: true }
  }
  if (decision.kind === hook.UNVERIFIED) {
    notify(ctx, gapNotice(decision.unverified), 'warning')
    return { content: appended(event, hook.unverifiedPostMessage(decision.reason)) }
  }
  return undefined
}

function gapNotice(gap) {
  return `tackbox could not fully check a change that already landed:\n${gap}\nRun dev.py check.`
}

function rememberOwner(ctx) {
  if (ctx.hasUI) ownerUi = ctx.ui
}

function notify(ctx, text, level) {
  if (ctx.hasUI) ctx.ui.notify(text, level)
  else if (ownerUi !== null) ownerUi.notify(`${ctx.agent.name}: ${text}`, level)
}

function appended(event, text) {
  const content = Array.isArray(event.content) ? event.content : []
  return [...content, { type: 'text', text }]
}

function options(ctx) {
  return {
    env: process.env,
    version: manifest.version,
    timers: managedTimers(ctx),
  }
}

function managedTimers(ctx) {
  if (typeof ctx.setTimeout !== 'function' || typeof ctx.clearTimer !== 'function') {
    return null
  }
  return {
    set: (fn, ms) => ctx.setTimeout(fn, ms),
    clear: handle => ctx.clearTimer(handle),
  }
}
