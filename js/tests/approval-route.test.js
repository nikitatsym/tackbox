const { test } = require('node:test')
const assert = require('node:assert/strict')
const { Worker } = require('node:worker_threads')

const { bindApprovalRoute } = require('../omp/approval-route')

const REQUEST = { path: '/repo/a.py', line: 3 }
const YES = { approved: true, text: 'recorded' }
const NO = { approved: false, text: 'declined' }
const PAST_DEADLINE = 10000

let trees = 0

function tree() {
  return { dir: `/sessions/${process.pid}-${trees++}/local` }
}

function context(folder, agent, hasUI) {
  return { hasUI, agent, sessionManager: { getArtifactManager: () => ({ dir: folder.dir }) } }
}

function mainContext(folder, hasUI = true) {
  return context(folder, { kind: 'main', id: 'Main', name: 'main', depth: 0 }, hasUI)
}

function childContext(folder, id = '0-Task') {
  return context(folder, { kind: 'sub', id, parentId: 'Main', name: 'task', depth: 1 }, false)
}

function bind(handle) {
  const handlers = new Map()
  const route = bindApprovalRoute({ on: (event, handler) => handlers.set(event, handler) }, handle)
  return { route, emit: (event, ctx) => handlers.get(event)({ type: event }, ctx) }
}

function dialogs() {
  const calls = []
  const waiting = []
  const handle = (request, ownerCtx, requester, signal) => {
    const { promise, resolve, reject } = Promise.withResolvers()
    const call = { request, ownerCtx, requester, signal, resolve, reject }
    calls.push(call)
    waiting.shift()?.(call)
    return promise
  }
  const next = () => {
    const { promise, resolve } = Promise.withResolvers()
    waiting.push(resolve)
    return promise
  }
  return { calls, handle, next }
}

function openMain(t, folder, handle) {
  const main = bind(handle)
  const ctx = mainContext(folder)
  main.emit('session_start', ctx)
  t.after(() => main.emit('session_shutdown', ctx))
  return { ...main, ctx }
}

const child = bind(() => assert.fail('a session without UI must not handle requests')).route

async function openRequest(t, signal) {
  const folder = tree()
  const main = dialogs()
  const { emit } = openMain(t, folder, main.handle)
  const opened = main.next()
  const answer = child(REQUEST, childContext(folder), signal)
  return { folder, main, emit, answer, call: await opened }
}

async function delivered() {
  for (let turn = 0; turn < 20; turn++) await new Promise(resolve => setImmediate(resolve))
}

function aborted(signal) {
  return new Promise(resolve => signal.addEventListener('abort', resolve, { once: true }))
}

test('a request opens in the UI session of its own tree only', async t => {
  const folder = tree()
  const own = dialogs()
  const foreign = dialogs()
  openMain(t, tree(), foreign.handle)
  const main = openMain(t, folder, own.handle)
  openMain(t, tree(), foreign.handle)

  const opened = own.next()
  const answer = child(REQUEST, childContext(folder))
  const call = await opened
  assert.deepEqual(call.request, REQUEST)
  assert.equal(call.ownerCtx, main.ctx)
  assert.deepEqual(call.requester, { id: '0-Task', parentId: 'Main', name: 'task' })
  call.resolve(YES)
  assert.deepEqual(await answer, YES)
  assert.equal(foreign.calls.length, 0)
})

test('a subagent in a worker thread reaches the main thread UI', async t => {
  const folder = tree()
  const main = dialogs()
  openMain(t, folder, main.handle)
  const opened = main.next()
  const worker = new Worker(
    `const { parentPort, workerData } = require('node:worker_threads')
    const { bindApprovalRoute } = require(workerData.module)
    const route = bindApprovalRoute({ on() {} }, () => { throw new Error('handled in the worker') })
    const ctx = {
      hasUI: false,
      agent: { kind: 'sub', id: '8-Task', parentId: 'Main', name: 'task', depth: 1 },
      sessionManager: { getArtifactManager: () => ({ dir: workerData.dir }) },
    }
    route(workerData.request, ctx).then(result => parentPort.postMessage(result))`,
    { eval: true, workerData: { module: require.resolve('../omp/approval-route'), dir: folder.dir, request: REQUEST } },
  )
  t.after(() => worker.terminate())
  const answer = new Promise((resolve, reject) => {
    worker.once('message', resolve)
    worker.once('error', reject)
  })
  const call = await opened
  assert.equal(call.requester.id, '8-Task')
  call.resolve(YES)
  assert.deepEqual(await answer, YES)
})

test('requests of one tree are asked one at a time and answered separately', async t => {
  const folder = tree()
  const main = dialogs()
  const { route, ctx } = openMain(t, folder, main.handle)
  const firstOpened = main.next()
  const first = route(REQUEST, ctx)
  const firstCall = await firstOpened
  const secondOpened = main.next()
  const second = child({ path: '/repo/b.py', line: 9 }, childContext(folder))
  await delivered()
  assert.equal(main.calls.length, 1)
  firstCall.resolve(NO)
  assert.deepEqual(await first, NO)
  const secondCall = await secondOpened
  assert.equal(secondCall.request.path, '/repo/b.py')
  secondCall.resolve(YES)
  assert.deepEqual(await second, YES)
})

test('two loaded copies of the extension ask the user once', async t => {
  const folder = tree()
  const copies = dialogs()
  openMain(t, folder, copies.handle)
  openMain(t, folder, copies.handle)
  const opened = copies.next()
  const answer = child(REQUEST, childContext(folder))
  const call = await opened
  await delivered()
  assert.equal(copies.calls.length, 1)
  call.resolve(YES)
  await answer
})

test('a session folder moved without an event still finds its owner', async t => {
  const folder = tree()
  openMain(t, folder, async () => YES)
  folder.dir = tree().dir
  assert.deepEqual(await child(REQUEST, childContext(folder)), YES)
})

test('a failure in the handler reaches the requester and the next request still runs', async t => {
  const { folder, main, answer: failed, call } = await openRequest(t)
  const reopened = main.next()
  const following = child(REQUEST, childContext(folder, '1-Task'))
  call.reject(new Error('cannot read the manifest'))
  await assert.rejects(failed, { message: 'cannot read the manifest' })
  const next = await reopened
  next.resolve(YES)
  assert.deepEqual(await following, YES)
})

test('cancelling a queued request answers at once and never opens it', async t => {
  const { folder, main, answer: first, call } = await openRequest(t)
  const cancelled = new AbortController()
  const queued = child(REQUEST, childContext(folder, '1-Task'), cancelled.signal)
  await delivered()
  cancelled.abort()
  await assert.rejects(queued, /cancelled\. Nothing was recorded/)
  assert.equal(call.signal.aborted, false)
  call.resolve(YES)
  assert.deepEqual(await first, YES)
  await delivered()
  assert.equal(main.calls.length, 1)
})

test('cancelling an open request closes it, and only a finished write counts', async t => {
  for (const written of [false, true]) {
    const controller = new AbortController()
    const { answer, call } = await openRequest(t, controller.signal)
    const closing = aborted(call.signal)
    controller.abort()
    await closing
    call.resolve(written ? YES : NO)
    if (written) assert.deepEqual(await answer, YES)
    else await assert.rejects(answer, /cancelled\. Nothing was recorded/)
  }
})

test('closing the main session refuses the open and the queued request', async () => {
  const folder = tree()
  const main = dialogs()
  const session = bind(main.handle)
  session.emit('session_start', mainContext(folder))
  const opened = main.next()
  const open = child(REQUEST, childContext(folder))
  const call = await opened
  const queued = child(REQUEST, childContext(folder, '1-Task'))
  await delivered()
  const closing = session.emit('session_shutdown')
  assert.equal(call.signal.aborted, true)
  call.resolve(NO)
  await Promise.all([
    assert.rejects(open, /main session closed or switched/),
    assert.rejects(queued, /main session closed or switched/),
    closing,
  ])
  assert.equal(main.calls.length, 1)
})

test('switching to another session drops the old tree, reopening the same one does not', async t => {
  const { folder, emit, answer, call } = await openRequest(t)
  emit('session_switch', mainContext(folder))
  assert.equal(call.signal.aborted, false)
  emit('session_switch', mainContext(tree()))
  assert.equal(call.signal.aborted, true)
  call.resolve(NO)
  await assert.rejects(answer, /main session closed or switched/)
})

test('a decision may take hours', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { answer, call } = await openRequest(t)
  await delivered()
  t.mock.timers.tick(6 * 3600 * 1000)
  call.resolve(YES)
  assert.deepEqual(await answer, YES)
})

test('without an owner the request is refused, and a late owner does not open it', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const folder = tree()
  const main = dialogs()
  openMain(t, folder, main.handle)
  const stalled = child(REQUEST, childContext(folder))
  const orphan = child(REQUEST, childContext(tree()))
  const refusals = [assert.rejects(stalled, /no open main session/), assert.rejects(orphan, /no open main session/)]
  t.mock.timers.tick(PAST_DEADLINE)
  await Promise.all(refusals)
  await delivered()
  assert.equal(main.calls.length, 0)
})

test('a cancellation nobody confirms does not claim that nothing was recorded', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const controller = new AbortController()
  const { answer, call } = await openRequest(t, controller.signal)
  await delivered()
  controller.abort()
  const refusal = assert.rejects(answer, /did not confirm/)
  t.mock.timers.tick(PAST_DEADLINE)
  await refusal
  call.resolve(NO)
})

test('a main session without UI is refused at once', async () => {
  await assert.rejects(child(REQUEST, mainContext(tree(), false)), /no UI/)
})
