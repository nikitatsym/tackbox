// Stand-in for the OMP helpers; tests pass inspection results and line runs copied from OMP.

const path = require('node:path')

const HEADER = /^\[(?:(.+)#[0-9A-Fa-f]{4}|([^#]+))\]$/

function fakeHost(inspection = defaultInspection, overrides = {}) {
  return {
    editMode: () => 'replace',
    inspect: (mode, args) => inspection(mode, args),
    magicPaths: () => [],
    rewrites: () => false,
    lineRuns: () => [],
    unwrap: raw => {
      const match = HEADER.exec(raw.trimEnd())
      return match === null ? raw : match[1] || match[2]
    },
    isInternal: target => /^(?:local|ssh|agent):\/\//.test(target),
    resolve: (target, cwd) => path.resolve(cwd, target),
    ...overrides,
  }
}

function defaultInspection(mode, args) {
  return { paths: typeof args.path === 'string' ? [args.path] : [], fileOps: [] }
}

module.exports = { fakeHost }
