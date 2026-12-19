const path = require('node:path')

const INSPECTED_MODES = new Set(['replace', 'patch', 'hashline', 'sloppy', 'apply_patch'])
const ENVELOPE = /^\*\*\* (?:Begin|End) Patch\s*$/
const FILE_SENTINEL = /^\*\*\* (Update|Add|Delete) File:\s*(.+?)\s*$/
const MOVE_SENTINEL = /^\*\*\* Move to:\s*(.+?)\s*$/
const CONTAINER_TARGET = /\.(?:tar|tar\.gz|tgz|zip|jar|war|ear|apk|sqlite|sqlite3|db|db3):/i
const MESSAGE_CLIP = 120
// A gate file's name as a whole path component, in any letter case: _GATE_NAME in py/tackbox/textgate.py.
const GATE_NAME = /(?<![0-9A-Za-z_.~+-])(?:\.gitattributes|\.tackbox(?:[/\\]+\.(?![0-9A-Za-z_.~+-]))*[/\\]+(?:approvals|reporters)|\.tackbox(?=(?:[/\\]+\.(?![0-9A-Za-z_.~+-]))*[/\\]*(?![0-9A-Za-z_.~+\-/\\])))(?![0-9A-Za-z_.~+-])/i

function normalize(tool, input, cwd, host, mode) {
  const root = checkedRoot(cwd)
  if (root.failure) return root
  if (!isObject(input)) return unknown(tool, 'a non-object input')
  const locate = locator(host, root.value)
  if (tool === 'write') return normalizeWrite(input, locate, host)
  return normalizeEdit(input, locate, host, mode)
}

function normalizeResult(tool, details, input, cwd, isError, host) {
  const root = checkedRoot(cwd)
  if (root.failure) return root
  if (typeof isError !== 'boolean') {
    return failure('OMP supplied a non-boolean tool-result isError flag')
  }
  if (tool === 'write' && isOpaqueWrite(input, locator(host, root.value))) return normalized(tool, [])
  if (!isObject(details)) {
    if (isError) return normalized(tool, [])
    return failure('OMP supplied no object result details for a successful file mutation')
  }
  const records = detailRecords(details)
  if (records.failure) return records
  if (isError && !records.perFile) {
    // OMP drops the file records of a multi-file write that failed midway.
    if (details.errorKind === 'write_failed') return failure('OMP failed a write midway and did not say which files landed')
    return normalized(tool, [])
  }
  const targets = []
  for (const record of records.value) {
    const parsed = detailTargets(record, root.value, tool, host)
    if (parsed.failure) return parsed
    targets.push(...parsed.targets)
  }
  return normalized(tool, targets)
}

// An added file's rows are its exact text, checked before the patch; update rows only narrow lint after it.
function normalizeApplyPatch(text, cwd, phase) {
  const targets = []
  let section = null
  const open = item => {
    targets.push(item)
    section = { target: item, rows: [], run: [], added: [] }
  }
  const close = () => {
    if (section === null) return
    endRun(section)
    if (section.target.op === 'write' && phase === 'pre') {
      section.target.content = section.rows.length > 0 ? `${section.rows.join('\n')}\n` : ''
    } else if (section.target.op !== 'write' && phase === 'post' && section.added.length > 0) {
      section.target.added = section.added
    }
    section = null
  }
  for (const line of rows(text)) {
    const sentinel = FILE_SENTINEL.exec(line)
    const move = MOVE_SENTINEL.exec(line)
    if (sentinel !== null) {
      close()
      const file = path.resolve(cwd, unquote(sentinel[2]))
      if (sentinel[1] === 'Delete') targets.push(target(file, 'delete', false))
      else open(target(file, sentinel[1] === 'Add' ? 'write' : 'edit', true))
    } else if (move !== null && section !== null && section.target.op === 'edit') {
      const source = section.target
      const destination = path.resolve(cwd, unquote(move[1]))
      const pair = moveId(source.path, destination)
      targets[targets.indexOf(source)] = target(source.path, 'move', false, { moveId: pair })
      section = null
      open(target(destination, 'move', true, { moveId: pair }))
    } else if (section !== null) {
      if (line.startsWith('+')) {
        section.rows.push(line.slice(1))
        section.run.push(line.slice(1))
      } else {
        endRun(section)
      }
    } else if (line.trim() !== '' && !ENVELOPE.test(line)) {
      return unknown('apply_patch', `a patch row before any file section: ${clip(line)}`)
    }
  }
  close()
  if (targets.length === 0) return unknown('apply_patch', 'a patch with no `*** ... File:` section')
  return normalized('apply_patch', targets)
}

// Whether a bash or eval text names a gate file; the core decides whether it reads or writes it.
function namesGate(text) {
  return GATE_NAME.test(text)
}

function endRun(section) {
  const text = section.run.join('\n')
  if (text !== '') section.added.push(text)
  section.run = []
}

// Line numbers in the new text that OMP's line diff marks added.
function addedLines(runs) {
  const lines = []
  let line = 1
  for (const run of runs) {
    if (run.removed) continue
    if (run.added) {
      for (let offset = 0; offset < run.count; offset += 1) lines.push(line + offset)
    }
    line += run.count
  }
  return lines
}

function checkedRoot(cwd) {
  if (typeof cwd !== 'string' || cwd === '' || !path.isAbsolute(cwd)) {
    return failure('OMP supplied no absolute session cwd')
  }
  return { value: cwd }
}

function locator(host, cwd) {
  return raw => {
    const unwrapped = host.unwrap(raw)
    if (host.isInternal(unwrapped)) return { opaque: true, raw: unwrapped }
    return { path: host.resolve(unwrapped, cwd), raw: unwrapped }
  }
}

function normalizeWrite(input, locate, host) {
  const raw = stringOrNull(input.path)
  if (raw === null) return unknown('write', 'a write with no string path')
  const place = locate(raw)
  if (place.opaque || CONTAINER_TARGET.test(place.raw)) return normalized('write', [])
  if (typeof input.content !== 'string') {
    return unknown('write', `a write to ${clip(raw)} with no string content`)
  }
  const fields = { content: input.content }
  if (host.rewrites(input.content)) fields.hostRewrites = true
  return normalized('write', [target(place.path, 'write', true, fields)])
}

function isOpaqueWrite(input, locate) {
  if (!isObject(input)) return false
  const raw = stringOrNull(input.path)
  if (raw === null) return false
  const place = locate(raw)
  return place.opaque === true || CONTAINER_TARGET.test(place.raw)
}

// Only the inspector of OMP's resolved mode names files: other dialects quoted in the input name none.
function normalizeEdit(input, locate, host, mode) {
  let inspection
  if (mode === 'magic') {
    const text = typeof input.input === 'string' ? input.input : input._input
    if (typeof text !== 'string') return unknown('edit', 'a described (magic) edit with no string input')
    inspection = { paths: host.magicPaths(text), fileOps: [] }
  } else if (INSPECTED_MODES.has(mode)) {
    inspection = host.inspect(mode, input)
  } else {
    return unknown('edit', `an edit in OMP's ${JSON.stringify(mode)} edit mode, which tackbox does not know`)
  }
  return inspectedTargets(inspection, locate, mode)
}

function inspectedTargets(inspection, locate, mode) {
  const targets = []
  const named = new Set()
  let opaque = false
  const place = raw => {
    const found = locate(raw)
    if (found.opaque) {
      opaque = true
      return null
    }
    return found.path
  }
  for (const operation of inspection.fileOps) {
    const source = place(operation.path)
    if (operation.kind === 'delete') {
      if (source !== null) {
        targets.push(target(source, 'delete', false))
        named.add(source)
      }
      continue
    }
    if (operation.kind !== 'move') {
      return unknown('edit', `an OMP file operation ${JSON.stringify(operation.kind)}`)
    }
    const destination = typeof operation.to === 'string' ? place(operation.to) : null
    if (source === null && destination === null) continue
    if (source === null || destination === null) {
      return unknown('edit', 'a move between a file and an internal URL')
    }
    const pair = moveId(source, destination)
    targets.push(target(source, 'move', false, { moveId: pair }), target(destination, 'move', true, { moveId: pair }))
    named.add(source)
    named.add(destination)
  }
  for (const raw of inspection.paths) {
    const file = place(raw)
    if (file === null || named.has(file)) continue
    named.add(file)
    targets.push(target(file, 'edit', true))
  }
  if (targets.length === 0 && !opaque) {
    return { refusal: `tackbox: OMP's ${mode} parser finds no file in this edit; fix the edit input.` }
  }
  return normalized('edit', targets)
}

function detailRecords(details) {
  if (details.perFileResults === undefined) return { value: [details], perFile: false }
  if (!Array.isArray(details.perFileResults) || details.perFileResults.length === 0) {
    return failure('OMP supplied malformed perFileResults')
  }
  for (const result of details.perFileResults) {
    if (!isObject(result)) return failure('OMP supplied a non-object perFileResults entry')
  }
  return { value: details.perFileResults, perFile: true }
}

function detailTargets(record, cwd, tool, host) {
  const valid = validateDetail(record)
  if (valid.failure) return valid
  if (record.isError === true || isUnchangedUpdate(record)) return { targets: [] }
  const operation = detailOperation(record, tool)
  if (operation.failure) return operation
  const paths = detailPaths(record, operation.value, cwd, tool)
  if (paths.failure) return paths
  const landed = paths.value.find(item => item.expectedPresent)
  const snapshots = typeof record.oldText === 'string' && typeof record.newText === 'string'
  if (landed !== undefined && landed.op !== 'write' && snapshots) {
    const lines = addedLines(host.lineRuns(record.oldText, record.newText))
    if (lines.length > 0) landed.addedLines = lines
  }
  return { targets: paths.value }
}

function validateDetail(record) {
  for (const key of ['path', 'resolvedPath', 'sourcePath', 'op', 'move', 'oldText', 'newText', 'diff']) {
    if (record[key] !== undefined && typeof record[key] !== 'string') {
      return failure(`OMP supplied a non-string result details.${key}`)
    }
  }
  if (record.isError !== undefined && typeof record.isError !== 'boolean') {
    return failure('OMP supplied a non-boolean result details.isError')
  }
  if (record.snapshotsPruned !== undefined && typeof record.snapshotsPruned !== 'boolean') {
    return failure('OMP supplied a non-boolean result details.snapshotsPruned')
  }
  return { value: true }
}

function isUnchangedUpdate(record) {
  if ((record.op !== undefined && record.op !== 'update') || hasMove(record) || record.diff !== '') {
    return false
  }
  if (record.oldText === undefined && record.newText === undefined) {
    return record.snapshotsPruned !== true
  }
  return typeof record.oldText === 'string' && record.oldText === record.newText
}

function detailOperation(record, tool) {
  if (tool === 'write') return { value: 'write' }
  if (record.op === undefined || record.op === 'update') return { value: hasMove(record) ? 'move' : 'edit' }
  if (record.op === 'create') return { value: 'write' }
  if (record.op === 'delete') return { value: 'delete' }
  return failure(`OMP supplied an unsupported result details.op ${JSON.stringify(record.op)}`)
}

function detailPaths(record, operation, cwd, tool) {
  const source = detailString(record, 'sourcePath')
  const destination = tool === 'write'
    ? detailString(record, 'resolvedPath') || detailString(record, 'path')
    : detailString(record, 'path') || detailString(record, 'move')
  if (operation === 'delete') {
    const deleted = source || destination
    if (deleted === null) return failure('OMP delete result details name no source path')
    return { value: [target(path.resolve(cwd, deleted), 'delete', false)] }
  }
  if (operation === 'move') {
    if (source === null || destination === null) {
      return failure('OMP move result details must name both sourcePath and path')
    }
    const sourcePath = path.resolve(cwd, source)
    const destinationPath = path.resolve(cwd, destination)
    const pair = moveId(sourcePath, destinationPath)
    return {
      value: [
        target(sourcePath, 'move', false, { moveId: pair }),
        target(destinationPath, 'move', true, { moveId: pair }),
      ],
    }
  }
  const landed = destination || source
  if (landed === null) {
    if (operation === 'edit' && hasPathlessMutation(record)) {
      return failure('OMP supplied mutating pathless edit result details')
    }
    return failure('OMP result details name no landed path')
  }
  return { value: [target(path.resolve(cwd, landed), operation, true)] }
}

function hasPathlessMutation(record) {
  return ['diff', 'oldText', 'newText'].some(
    key => typeof record[key] === 'string' && record[key] !== '',
  )
}

function moveId(source, destination) {
  return JSON.stringify([source, destination])
}

function hasMove(record) {
  return detailString(record, 'move') !== null
}

function detailString(record, key) {
  return typeof record[key] === 'string' && record[key].trim() !== '' ? record[key] : null
}

function target(file, operation, expectedPresent, fields = {}) {
  return { path: file, op: operation, expectedPresent, ...fields }
}

function rows(text) {
  return text.split('\n').map(line => (line.endsWith('\r') ? line.slice(0, -1) : line))
}

function stringOrNull(value) {
  if (typeof value !== 'string' || value.trim() === '') return null
  return value
}

function unquote(value) {
  const trimmed = value.trim()
  if (
    trimmed.length >= 2 &&
    ((trimmed.startsWith('"') && trimmed.endsWith('"')) ||
      (trimmed.startsWith("'") && trimmed.endsWith("'")))
  ) {
    return trimmed.slice(1, -1)
  }
  return trimmed
}

function normalized(tool, targets) {
  return { tool, targets }
}

function unknown(tool, detail) {
  return {
    failure: `tackbox cannot classify this ${tool} call (${detail}), so it was blocked. ` +
      'Make the change with write and the whole file, or tell the user; do not route it through bash or eval.',
  }
}

function failure(reason) {
  return { failure: `tackbox cannot verify this hook event: ${reason}` }
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function clip(text) {
  const flat = text.replace(/\s+/g, ' ').trim()
  return flat.length > MESSAGE_CLIP ? `${flat.slice(0, MESSAGE_CLIP)}...` : flat
}

module.exports = { normalize, normalizeResult, normalizeApplyPatch, namesGate }
