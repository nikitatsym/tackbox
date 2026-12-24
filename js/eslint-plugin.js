// ESLint plugin: error-reporting-and-coverage rules for JS/TS/Svelte.
// Mirrors the Go ruleset (ERC001-006) with the frontend variants from
// the error-handling-frontend spec.

const noSwallowCatch = require('./rules/no-swallow-catch')
const noSwallowPromiseCatch = require('./rules/no-swallow-promise-catch')
const noSwallowAllsettled = require('./rules/no-swallow-allsettled')
const noConsoleError = require('./rules/no-console-error')
const validErrorReport = require('./rules/valid-error-report')
const noThrowAndReport = require('./rules/no-throw-and-report')
const noBroadNotify = require('./rules/no-broad-notify')
const noParseFallback = require('./rules/no-parse-fallback')
const validDedupKey = require('./rules/valid-dedup-key')
const tsRethrowWithoutCause = require('./rules/ts-rethrow-without-cause')
const tsUselessCatch = require('./rules/ts-useless-catch')
const tsExitInCatch = require('./rules/ts-exit-in-catch')
const noCheckSuppression = require('./rules/no-check-suppression')
const noSkippedTest = require('./rules/no-skipped-test')
const noFocusedTest = require('./rules/no-focused-test')

const rules = {
  'no-swallow-catch': noSwallowCatch,
  'no-swallow-promise-catch': noSwallowPromiseCatch,
  'no-swallow-allsettled': noSwallowAllsettled,
  'no-console-error': noConsoleError,
  'valid-error-report': validErrorReport,
  'no-throw-and-report': noThrowAndReport,
  'no-broad-notify': noBroadNotify,
  'no-parse-fallback': noParseFallback,
  'valid-dedup-key': validDedupKey,
  'ts-rethrow-without-cause': tsRethrowWithoutCause,
  'ts-useless-catch': tsUselessCatch,
  'ts-exit-in-catch': tsExitInCatch,
  'no-check-suppression': noCheckSuppression,
  'no-skipped-test': noSkippedTest,
  'no-focused-test': noFocusedTest,
}

module.exports = {
  meta: { name: 'tackbox', version: '0.1.0' },
  rules,
  configs: {
    recommended: {
      plugins: ['tackbox', '@typescript-eslint'],
      rules: {
        ...Object.fromEntries(Object.keys(rules).map(name => [`tackbox/${name}`, 'error'])),
        '@typescript-eslint/no-unused-vars': ['error', {
          args: 'after-used',
          argsIgnorePattern: '^_',
          varsIgnorePattern: '^_$',
          ignoreRestSiblings: true,
          caughtErrors: 'all',
        }],
        'no-unused-private-class-members': 'error',
        'no-restricted-syntax': ['error',
          ...[
            "FunctionDeclaration > Identifier.id[name='_']",
            "FunctionExpression > Identifier.id[name='_']",
            "ClassDeclaration > Identifier.id[name='_']",
            "ClassExpression > Identifier.id[name='_']",
            "TSTypeAliasDeclaration > Identifier.id[name='_']",
            "TSInterfaceDeclaration > Identifier.id[name='_']",
            "TSEnumDeclaration > Identifier.id[name='_']",
            "VariableDeclaration:not(ForOfStatement > .left, ForInStatement > .left) > VariableDeclarator > Identifier.id[name='_']",
          ].map(selector => ({ selector, message: 'Bare _ is reserved for required loop bindings; remove this declaration or give it a used name.' })),
        ],
      },
    },
  },
}
