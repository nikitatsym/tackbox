#!/usr/bin/env node

'use strict'

function fatal(error) {
  process.exitCode = 2
  process.stderr.write(`tackbox Claude Code hook: ${String((error && error.stack) || error)}\n`)
}

process.once('uncaughtException', fatal)
process.once('unhandledRejection', fatal)
require('../js/claude/hook').main()
