const { markerLine, precedingSvelteSibling, reportOrSuppress } = require('./_shared')

const LINT_DISABLE = /^\s*(?:eslint|oxlint)-disable(?:-next-line|-line)?(?=\s|$)|ast-grep-ignore|NOSONAR/
const SCANNER_IGNORE = /\b(?:nosem(?:grep)?|noopengrep)\b/i
const SVELTE_IGNORE = /^\s*svelte-ignore\s+\S/
const COVERAGE_IGNORE = /^\s*(?:istanbul|c8|v8)\s+ignore\s+(?:file|if|else|next|start)\b/
const NODE_COVERAGE = /^\s*node:coverage\s+(?:disable|ignore\s+next)\b/

const COVERAGE_LINES = /(?:istanbul|[cv]8|node:coverage)\s+ignore\s+(?:start|next\s+\d+)\b/

function disablesLint(text) {
  return LINT_DISABLE.test(text) || SVELTE_IGNORE.test(text) || SCANNER_IGNORE.test(text)
}

function disablesCheck(comment) {
  const text = comment.value
  if (disablesLint(text) || COVERAGE_IGNORE.test(text) || NODE_COVERAGE.test(text) || COVERAGE_LINES.test(text)) return true
  if (comment.type === 'Line') {
    return /^\/?\s*@ts-(?:expect-error|ignore)/.test(text) || /^\/?\s*@ts-nocheck(?=\s|:|$)/i.test(text)
  }
  // TypeScript scans only the closing line of a block for next-line directives.
  const last = Math.max(text.lastIndexOf('\n'), text.lastIndexOf('\r')) + 1
  return /^\s*[*/]*\s*@ts-(?:expect-error|ignore)/.test(text.slice(last))
}

module.exports = {
  meta: {
    type: 'problem',
    docs: { description: 'require approval for inline check suppressions' },
    messages: {
      disabled: 'remove the directive or approve a check-skip: <reason> marker immediately above it',
    },
    schema: [],
  },
  create(context) {
    function report(node, line) {
      reportOrSuppress(context, { node, messageId: 'disabled' }, 'check-skip', module.exports.meta.messages, line)
    }

    return {
      Program() {
        const source = context.sourceCode || context.getSourceCode()
        let marker = null
        let end = 0
        for (const comment of source.getAllComments()) {
          if (comment.type !== 'Line' && comment.type !== 'Block') continue
          const { line, column } = comment.loc.start
          if (line !== end + 1) marker = null
          if (disablesCheck(comment)) {
            report(comment, marker)
            marker = null
          } else if (comment.type === 'Line' && !source.lines[line - 1].slice(0, column).trim()) {
            marker = markerLine(comment, 'check-skip') ?? marker
            end = line
          } else {
            marker = null
          }
        }
      },
      SvelteHTMLComment(node) {
        if (!disablesLint(node.value)) return
        let marker = null
        for (let cur = node; marker === null;) {
          const previous = precedingSvelteSibling(cur)
          if (previous?.type !== 'SvelteHTMLComment' || previous.loc.end.line !== cur.loc.start.line - 1 ||
            disablesLint(previous.value)) break
          marker = markerLine(previous, 'check-skip')
          cur = previous
        }
        report(node, marker)
      },
    }
  },
}
