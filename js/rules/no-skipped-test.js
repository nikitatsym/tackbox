const { reportWithMarker, matchesTestModifier, staticPropertyName, TEST_ROOTS, resolveVar } = require('./_shared')

const SKIP_PROPS = new Set(['skip', 'todo', 'skipIf', 'runIf', 'fixme', 'fail', 'fails', 'failing'])
const BARE = new Set(['xit', 'xdescribe', 'xtest'])
const INFO_METHODS = new Set(['skip', 'fixme', 'fail'])
const HOOKS = new Set(['beforeEach', 'afterEach', 'beforeAll', 'afterAll'])

function isSkipModifier(node) {
  return matchesTestModifier(node, BARE, name => SKIP_PROPS.has(name))
}

function testProperty(node) {
  if (node.type !== 'MemberExpression' || node.object.type !== 'Identifier' || node.object.name !== 'test') return null
  return staticPropertyName(node.property, node.computed)
}

function isTestCall(context, callee) {
  if (callee.type === 'Identifier') return TEST_ROOTS.has(callee.name)
  if (callee.type !== 'MemberExpression' || callee.object.type !== 'Identifier' ||
    staticPropertyName(callee.property, callee.computed) !== 'test') return false
  // A node:test subtest receives a fresh context, which may register more subtests.
  const def = resolveVar(context, callee.object)?.defs[0]
  return def?.type === 'Parameter' && def.name === def.node.params[0] && isTestCallback(context, def.node)
}

function isTestCallback(context, fn) {
  const call = fn.parent
  return call.type === 'CallExpression' && call.arguments.at(-1) === fn &&
    (isTestCall(context, call.callee) || HOOKS.has(testProperty(call.callee)))
}

function isMochaReceiver(context, node) {
  // Arrows inherit this; an ordinary nested function or a class supplies its own.
  for (let cur = node.parent; cur; cur = cur.parent) {
    if (cur.type === 'FunctionExpression') return isTestCallback(context, cur)
    if (cur.type === 'FunctionDeclaration' || cur.type === 'ClassBody') return false
  }
  return false
}

function isContextSkip(context, callee) {
  if (callee.type !== 'MemberExpression') return false
  const method = staticPropertyName(callee.property, callee.computed)
  if (method !== 'todo' && !INFO_METHODS.has(method)) return false
  const receiver = callee.object
  if (receiver.type === 'ThisExpression') return method === 'skip' && isMochaReceiver(context, receiver)
  if (receiver.type === 'CallExpression') return INFO_METHODS.has(method) && testProperty(receiver.callee) === 'info'
  if (receiver.type !== 'Identifier') return false
  const def = resolveVar(context, receiver)?.defs[0]
  if (def?.type !== 'Parameter' || !isTestCallback(context, def.node)) return false
  const [ctx, info] = def.node.params
  if (def.name === ctx) return method === 'skip' || method === 'todo'
  return def.name === info && INFO_METHODS.has(method)
}

// Chained calls report once, at the modifier, but the marker belongs above the whole call.
function outermostCall(node) {
  let cur = node
  while (cur.parent && cur.parent.type === 'CallExpression' && cur.parent.callee === cur) {
    cur = cur.parent
  }
  return cur
}

function hasSkipOption(context, node) {
  if (!isTestCall(context, node.callee)) return false
  // node:test accepts options with or without a preceding title.
  for (let i = 0; i < 2; i++) {
    const arg = node.arguments[i]
    if (arg?.type !== 'ObjectExpression') continue
    for (const p of arg.properties) {
      if (p.type !== 'Property') continue
      const key = staticPropertyName(p.key, p.computed)
      if (key !== 'skip' && key !== 'todo') continue
      if (p.value.type === 'Literal' && p.value.value === false) continue
      return true
    }
  }
  return false
}

module.exports = {
  meta: {
    type: 'problem',
    docs: { description: 'require approval for skipped tests and expected failures' },
    messages: {
      skipped: 'run the test or approve a test-skip marker; an early return counts as a pass',
    },
    schema: [],
  },
  create(context) {
    const skipBindings = new Set()
    function report(node) {
      reportWithMarker(context, { node, messageId: 'skipped' }, outermostCall(node), 'test-skip', module.exports.meta.messages)
    }
    return {
      ObjectPattern(pattern) {
        const fn = pattern.parent
        if (fn.params?.[0] !== pattern || !isTestCallback(context, fn)) return
        for (const prop of pattern.properties) {
          if (prop.type !== 'Property') continue
          const name = staticPropertyName(prop.key, prop.computed)
          if (name !== 'skip' && name !== 'todo') continue
          const binding = prop.value.type === 'AssignmentPattern' ? prop.value.left : prop.value
          if (binding.type === 'Identifier') skipBindings.add(binding)
        }
      },
      CallExpression(node) {
        const { callee } = node
        if (isSkipModifier(callee) || hasSkipOption(context, node) || isContextSkip(context, callee) ||
          (skipBindings.size && callee.type === 'Identifier' && skipBindings.has(resolveVar(context, callee)?.defs[0]?.name))) {
          report(node)
        }
      },
      ConditionalExpression(node) {
        if (isSkipModifier(node.consequent) || isSkipModifier(node.alternate)) report(node)
      },
    }
  },
}
