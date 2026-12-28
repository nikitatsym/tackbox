import factory from './index.js'

export default function tackbox(pi) {
  factory(pi, loadHost(pi), openJournal)
}

// Import lazily so a missing journal does not disable edit checks.
async function openJournal(artifacts) {
  const { ChangeJournal } = await import('@oh-my-pi/pi-coding-agent/commit/selective/journal')
  const journal = ChangeJournal.at(artifacts)
  if (typeof journal.recordChange !== 'function' || typeof journal.read !== 'function') {
    throw new Error('tackbox cannot record approvals for commit.draft() in this OMP version, so it did not ask')
  }
  return async change => {
    const since = Date.now()
    journal.recordChange(change)
    // OMP only logs a failed journal write, so look for the record itself; read() waits for pending writes.
    const records = await journal.read()
    const landed = records.some(record => (
      record.at >= since && record.path === change.path && record.agent === change.agent && record.tool === change.tool
    ))
    if (!landed) throw new Error(`no record of it in ${artifacts}`)
  }
}

async function loadHost(pi) {
  let modules
  // no-report: a missing OMP helper becomes a failure that blocks every edit and write and notifies the user.
  try {
    modules = await Promise.all([
      import('@oh-my-pi/pi-natives'),
      import('@oh-my-pi/pi-coding-agent/tools/path-utils'),
      import('@oh-my-pi/pi-coding-agent/tools/hashline-header-path'),
      import('@oh-my-pi/pi-coding-agent/internal-urls/router'),
      import('@oh-my-pi/pi-coding-agent/utils/edit-mode'),
      import('@oh-my-pi/pi-coding-agent/tools/hashline-format'),
      import('@oh-my-pi/pi-coding-agent/edit/magic'),
    ])
  } catch (error) {
    return unsupported(`cannot import them: ${String((error && error.message) || error)}`)
  }
  const [natives, pathUtils, headerPath, router, editMode, hashline, magic] = modules
  const helpers = {
    editInspect: natives.editInspect,
    diffLineRuns: natives.diffLineRuns,
    resolveToCwd: pathUtils.resolveToCwd,
    unwrapHashlineHeaderPath: headerPath.unwrapHashlineHeaderPath,
    'InternalUrlRouter.instance': router.InternalUrlRouter && router.InternalUrlRouter.instance,
    resolveEditMode: editMode.resolveEditMode,
    stripHashlinePrefixes: hashline.stripHashlinePrefixes,
    magicEditPaths: magic.magicEditPaths,
  }
  const missing = Object.keys(helpers).filter(name => typeof helpers[name] !== 'function')
  if (missing.length > 0) return unsupported(`missing ${missing.join(', ')}`)
  const urls = () => router.InternalUrlRouter.instance()
  return {
    // Resolved per call: settings and the session model can change between calls.
    editMode: ctx => {
      const model = ctx.models.current()
      return editMode.resolveEditMode({
        settings: pi.pi.settings,
        getActiveModelString: () => (model ? `${model.provider}/${model.id}` : undefined),
      })
    },
    inspect: (mode, args) => natives.editInspect(mode, JSON.stringify(args)),
    magicPaths: text => magic.magicEditPaths(text),
    rewrites: text => {
      const lines = text.split('\n')
      const kept = hashline.stripHashlinePrefixes(lines)
      return kept.length !== lines.length || kept.some((line, index) => line !== lines[index])
    },
    lineRuns: (before, after) => natives.diffLineRuns(before, after),
    unwrap: raw => urls().normalize(headerPath.unwrapHashlineHeaderPath(raw)),
    isInternal: target => urls().canHandle(target),
    resolve: (target, cwd) => pathUtils.resolveToCwd(target, cwd),
  }
}

function unsupported(detail) {
  return {
    failure: `tackbox cannot load the OMP helpers it checks edits with (${detail}); ` +
      'every edit and write stays blocked until tackbox supports this OMP version',
  }
}
