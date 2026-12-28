#!/usr/bin/env node
const path = require('path')
const fs = require('fs')
const { ESLint } = require('eslint')
const { setSuppressedReporter } = require('../js/rules/_shared')

const REPORTERS_FLAG = '--reporters='

// Split argv into `--reporters=file#func,...` declarations and the files to lint.
function parseArgv(argv) {
  const decls = []
  const files = []
  let machine = false
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i]
    if (a === '--machine') {
      machine = true
    } else if (a === '--files-from') {
      // The file set rides a list-file, not positional argv (ARG_MAX safety).
      files.push(...readFilesFrom(argv[++i]))
    } else if (a.startsWith(REPORTERS_FLAG)) {
      for (const d of a.slice(REPORTERS_FLAG.length).split(',')) {
        if (!d) continue
        const hash = d.lastIndexOf('#')
        if (hash > 0) decls.push({ raw: d, file: d.slice(0, hash), fn: d.slice(hash + 1) })
      }
    } else {
      files.push(a)
    }
  }
  return { decls, files, machine }
}

// readFilesFrom reads a newline-separated UTF-8 list-file into its non-empty
// paths. Additive to positional paths - the bin is public on npm.
function readFilesFrom(listPath) {
  return fs.readFileSync(listPath, 'utf8').split(/\r?\n/).filter(Boolean)
}

function parseModule(file, code) {
  const ext = path.extname(file)
  if (ext === '.ts' || ext === '.tsx' || ext === '.mts' || ext === '.cts') {
    return require('@typescript-eslint/parser').parse(code, {
      ecmaVersion: 'latest',
      sourceType: 'module',
    })
  }
  if (ext === '.svelte') {
    return require('svelte-eslint-parser').parse(code, {})
  }
  return require('espree').parse(code, { ecmaVersion: 'latest', sourceType: 'module' })
}

// hasBinding: the AST defines a function or const-arrow named `name`. Existence
// check for `.tackbox/reporters` symbol validation; a deep walk keeps it parser
// shape-agnostic across espree / ts / svelte.
function hasBinding(ast, name) {
  const seen = new Set()
  let found = false
  const visit = node => {
    if (found || !node || typeof node !== 'object' || seen.has(node)) return
    seen.add(node)
    if (Array.isArray(node)) {
      for (const c of node) visit(c)
      return
    }
    if (node.type === 'FunctionDeclaration' && node.id && node.id.name === name) {
      found = true
      return
    }
    if (
      node.type === 'VariableDeclarator' &&
      node.id && node.id.type === 'Identifier' && node.id.name === name &&
      node.init &&
      (node.init.type === 'ArrowFunctionExpression' || node.init.type === 'FunctionExpression')
    ) {
      found = true
      return
    }
    for (const k of Object.keys(node)) {
      if (k === 'parent' || k === 'loc' || k === 'range' || k === 'tokens' || k === 'comments') continue
      const c = node[k]
      if (c && typeof c === 'object') visit(c)
    }
  }
  visit(ast)
  return found
}

// Validate every declared symbol regardless of lint scope: a dead `file#function` fails the whole run.
function validateDeclarations(decls) {
  for (const d of decls) {
    const abs = path.resolve(process.cwd(), d.file)
    let code
    try {
      code = fs.readFileSync(abs, 'utf8')
    } catch (e) {
      throw new Error(`.tackbox/reporters: cannot read ${d.file}: ${e.message}`, { cause: e })
    }
    let ast
    try {
      ast = parseModule(d.file, code)
    } catch (e) {
      throw new Error(`.tackbox/reporters: cannot parse ${d.file}: ${e.message}`, { cause: e })
    }
    if (!hasBinding(ast, d.fn)) {
      throw new Error(`.tackbox/reporters: no top-level function ${d.fn} in ${d.file}`)
    }
  }
}

// Machine contract for the hook: one {file, line, rule, message} JSON per error.
// Human (stylish) output is unchanged. A message with no line emits line: null -
// the caller over-reports, never drops it. ESLint gives a file it cannot parse a
// fatal message without a rule id; any other missing id stays null, an invalid
// record to the caller.
function emitMachine(results) {
  for (const r of results) {
    // Contract paths are POSIX; path.relative yields `\` on Windows. Split on
    // path.sep, never blanket-replace: off Windows `\` is part of a file name.
    const file = path.relative(process.cwd(), r.filePath).split(path.sep).join('/')
    for (const m of r.messages) {
      if (m.severity !== 2) continue
      const rule = m.fatal ? 'tackbox/syntax-error' : m.ruleId
      process.stdout.write(JSON.stringify({ file, line: m.line ?? null, rule, message: m.message }) + '\n')
    }
    // ESLint sets `fatal` even for ignored files, where its value is false.
    if (r.messages.every(m => m.fatal === undefined)) {
      process.stdout.write(JSON.stringify({ checked: file }) + '\n')
    }
  }
}

async function main() {
  const { decls, files, machine } = parseArgv(process.argv.slice(2))
  if (files.length === 0) {
    process.stderr.write('tackbox-eslint: no files supplied\n')
    process.exitCode = 2
    return
  }
  if (machine) {
    setSuppressedReporter(finding => {
      const file = path.relative(process.cwd(), finding.file).split(path.sep).join('/')
      process.stdout.write(JSON.stringify({ ...finding, file }) + '\n')
    })
  }
  validateDeclarations(decls)
  const eslint = new ESLint({
    // Even an approved directive must not disable tackbox's own rules.
    allowInlineConfig: false,
    overrideConfigFile: path.join(__dirname, '..', 'eslint.config.preset.js'),
    overrideConfig: [{ settings: { tackbox: { reporters: decls.map(d => d.raw) } } }],
  })
  const results = await eslint.lintFiles(files)
  if (machine) {
    emitMachine(results)
  } else {
    const formatter = await eslint.loadFormatter('stylish')
    const output = await formatter.format(results)
    if (output) process.stdout.write(output + '\n')
  }
  const fail = results.some(r => r.errorCount > 0 || r.fatalErrorCount > 0)
  // process.exit would cut off output still queued for a pipe.
  process.exitCode ??= fail ? 1 : 0
}

process.stdout.on('error', err => {
  process.stderr.write(`tackbox-eslint: cannot write the report: ${err.message}\n`)
  process.exitCode = 2
})

// no-report: CLI bootstrap, no reporter wired before main() runs
main().catch(err => {
  process.stderr.write('tackbox-eslint: ' + (err && err.stack || err) + '\n')
  process.exitCode = 2
})
