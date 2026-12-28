const { createHash, randomUUID } = require('node:crypto')

// Subagents share neither pi.events nor, in worker threads, module state with the main session.
const CHANNEL = 'tackbox-approval'
// Time out the handshake and cancellation, not the owner's decision.
const REPLY_MS = 10000

const NO_UI = 'tackbox: this session has no UI, so nobody can approve here. Nothing was recorded.'
const NO_OWNER =
  'tackbox: no open main session answered for this agent, so nobody was asked and nothing was recorded.' +
  ' The main agent can request the same approval itself.'
const CANCELLED = 'tackbox: the approval request was cancelled. Nothing was recorded.'
const UNCONFIRMED =
  'tackbox: the approval request was cancelled, but the main session did not confirm that.' +
  ' Check whether the approval was recorded before asking again.'
const LEFT =
  'tackbox: the main session closed or switched to another session before an answer. Nothing was recorded.'

// handle(request, ownerCtx, requester, signal) runs in the UI session at the root of the
// requester's session tree, one call at a time. It must settle once the signal aborts.
function bindApprovalRoute(pi, handle) {
  let owner = null
  const follow = (_event, ctx) => {
    if (!ctx.hasUI) return
    if (owner === null) owner = openOwner(handle, ctx)
    else owner.follow(ctx)
  }
  pi.on('session_start', follow)
  pi.on('session_switch', follow)
  pi.on('session_branch', follow)
  pi.on('session_shutdown', () => {
    const closing = owner
    owner = null
    return closing?.close()
  })
  return async (request, ctx, signal) => {
    if (signal?.aborted) throw new Error(CANCELLED)
    const { kind, id, parentId, name } = ctx.agent
    if (kind === 'main' && !ctx.hasUI) throw new Error(NO_UI)
    return await ask(treeOf(ctx), request, { id, parentId, name }, signal)
  }
}

function openOwner(handle, initialCtx) {
  const id = randomUUID()
  const calls = new BroadcastChannel(CHANNEL)
  const inbox = new BroadcastChannel(address(id))
  const jobs = []
  let ctx = initialCtx
  let closed = false
  let working

  // Compared per message: OMP can move the session folder without an event.
  const serves = tree => !closed && tree === treeOf(ctx)

  const decide = async ({ request, requester, controller: { signal } }) => {
    const outcome = await Promise.resolve()
      .then(() => handle(request, ctx, requester, signal))
      .catch(error => error)
    if (outcome instanceof Error) return { type: 'refused', message: outcome.message }
    // An approval written before the cancellation arrived is still reported as written.
    if (signal.aborted && !outcome.approved) return { type: 'refused', message: signal.reason.message }
    return { type: 'answer', result: outcome }
  }

  const work = async () => {
    while (jobs.length > 0) {
      const job = jobs[0]
      send(job.from, await decide(job))
      jobs.shift()
    }
  }

  const accept = ({ from, tree, request, requester }) => {
    if (!serves(tree)) {
      send(from, { type: 'refused', message: LEFT })
      return
    }
    jobs.push({ from, tree, request, requester, controller: new AbortController() })
    send(from, { type: 'accepted' })
    if (jobs.length === 1) working = work()
  }

  const drop = (dropped, message) => {
    for (const job of jobs.filter(dropped)) {
      if (job === jobs[0]) {
        job.controller.abort(new Error(message))
      } else {
        jobs.splice(jobs.indexOf(job), 1)
        send(job.from, { type: 'refused', message })
      }
    }
  }

  calls.onmessage = ({ data }) => {
    if (serves(data.tree)) send(data.from, { type: 'offer', owner: id })
  }
  inbox.onmessage = ({ data }) => {
    if (data.type === 'ask') accept(data)
    else drop(job => job.from === data.from, CANCELLED)
  }
  // Listening alone must not keep a finished OMP process alive.
  calls.unref()
  inbox.unref()

  return {
    follow(nextCtx) {
      ctx = nextCtx
      drop(job => !serves(job.tree), LEFT)
    },
    async close() {
      closed = true
      drop(() => true, LEFT)
      await working
      calls.close()
      inbox.close()
    },
  }
}

// The request goes only to the first owner that answers, so two loaded copies cannot both ask the user.
async function ask(tree, request, requester, signal) {
  const from = randomUUID()
  const inbox = new BroadcastChannel(address(from))
  const { promise, resolve, reject } = Promise.withResolvers()
  let link = null
  let timer

  const refuse = message => reject(new Error(message))
  const expectReply = message => {
    clearTimeout(timer)
    timer = setTimeout(refuse, REPLY_MS, message)
  }
  const cancel = () => {
    if (link === null) {
      refuse(CANCELLED)
      return
    }
    link.postMessage({ type: 'cancel', from })
    expectReply(UNCONFIRMED)
  }

  inbox.onmessage = ({ data }) => {
    if (data.type === 'answer') resolve(data.result)
    else if (data.type === 'refused') refuse(data.message)
    else if (data.type === 'accepted') {
      if (!signal?.aborted) clearTimeout(timer)
    } else if (link === null) {
      link = new BroadcastChannel(address(data.owner))
      link.postMessage({ type: 'ask', from, tree, request, requester })
      expectReply(NO_OWNER)
    }
  }
  signal?.addEventListener('abort', cancel, { once: true })
  expectReply(NO_OWNER)
  send(null, { from, tree })
  try {
    return await promise
  } finally {
    clearTimeout(timer)
    signal?.removeEventListener('abort', cancel)
    // An owner that stalled past the deadline must not keep a dialog nobody waits for.
    link?.postMessage({ type: 'cancel', from })
    link?.close()
    inbox.close()
  }
}

// The artifact directory identifies the session tree; do not broadcast its path.
function treeOf(ctx) {
  return createHash('sha256').update(ctx.sessionManager.getArtifactManager().dir).digest('hex')
}

function address(id) {
  return `${CHANNEL}:${id}`
}

function send(id, message) {
  const channel = new BroadcastChannel(id === null ? CHANNEL : address(id))
  channel.postMessage(message)
  channel.close()
}

module.exports = { bindApprovalRoute }
