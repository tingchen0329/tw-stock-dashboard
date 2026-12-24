#!/usr/bin/env bash
# 找出沒用到的程式碼與常見錯誤（CI 與每週維護都會跑）。需要 ruff、vulture（pip）與 Node.js。
#   ./scripts/lint.sh
# 沒人使用的 export 由 tests/js/unused_exports.test.mjs 檢查。
set -euo pipefail
cd "$(dirname "$0")/.."
ruff check .
vulture scripts --min-confidence 60          # 整個 scripts/ 都沒人呼叫的函式、變數
npx --yes eslint@10.17.0 .
echo "lint OK"
