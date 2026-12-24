// JS 檢查規則：只抓真正的問題（未定義、沒用到、寫錯），不管排版。執行：./scripts/lint.sh
const names = (s) => Object.fromEntries(s.trim().split(/\s+/).map((n) => [n, 'readonly']));

export default [
  { ignores: ['assets/vendor/**', '_site/**', 'data/**'] },
  {
    files: ['**/*.js', '**/*.mjs'],
    languageOptions: {
      ecmaVersion: 2024,
      sourceType: 'module',
      globals: names(`
        window document navigator location history localStorage sessionStorage matchMedia getComputedStyle
        requestAnimationFrame cancelAnimationFrame ResizeObserver IntersectionObserver Node HTMLElement Event
        fetch Request Response Headers AbortController DOMException URL URLSearchParams Blob TextEncoder TextDecoder crypto
        setTimeout clearTimeout setInterval clearInterval queueMicrotask structuredClone performance console
        process Buffer`),
    },
    rules: {
      'no-undef': 'error',
      'no-unused-vars': ['error', { args: 'after-used', caughtErrors: 'all', ignoreRestSiblings: true }],
      'no-unreachable': 'error',
      'no-dupe-keys': 'error',
      'no-dupe-else-if': 'error',
      'no-self-assign': 'error',
      'no-constant-condition': 'error',
      'no-fallthrough': 'error',
      'no-redeclare': 'error',
      'no-useless-escape': 'error',
      'no-useless-assignment': 'error',
      'no-loss-of-precision': 'error',
      'use-isnan': 'error',
      'valid-typeof': 'error',
      'array-callback-return': 'error',
      eqeqeq: ['error', 'always', { null: 'ignore' }],
      // replaceChildren(null) / append(null) 會在畫面上印出「null」：先用陣列 .filter(Boolean) 濾掉
      'no-restricted-syntax': ['error', {
        selector: "CallExpression[callee.property.name=/^(replaceChildren|append|prepend)$/] > ConditionalExpression.arguments > Literal[raw='null']",
        message: '條件式可能是 null，會在畫面上印出「null」；請改成 ...[…].filter(Boolean)',
      }],
    },
  },
];
