'use strict'

const { readFileSync } = require('node:fs')
const path = require('node:path')

const ROOT = path.resolve(__dirname, '..', '..')
// The review reproducers the Python tests use too: each text and the gate files it is refused for.
const REPRODUCERS = JSON.parse(readFileSync(path.join(ROOT, 'py', 'tests', 'fixtures', 'gate_reproducers.json'), 'utf8'))
// The core from this checkout.
const CORE = JSON.stringify(['uv', 'run', '--directory', path.join(ROOT, 'py'), 'python', '-m', 'tackbox.cli'])
const WIDTH = 8
// How the core's own refusal of a gate-naming call begins, unlike an unverified block.
const POLICY = /^tackbox did not run this call/

// Each reproducer's mismatch, or null: the first runs alone, so the core builds erclint once for the rest.
async function mismatches(cases, check) {
  const [first, ...rest] = cases
  const found = [await check(first)]
  for (let start = 0; start < rest.length; start += WIDTH) {
    found.push(...(await Promise.all(rest.slice(start, start + WIDTH).map(check))))
  }
  return found.filter(mismatch => mismatch !== null)
}

function refused(item) {
  return item.gates.length > 0
}

module.exports = { CORE, POLICY, REPRODUCERS, mismatches, refused }
