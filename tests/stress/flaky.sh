#!/usr/bin/env bash
# 找不穩定的測試：換日期（跨年、閏日、月底、週末、農曆年）、換時區、加上 CPU 負載，重複執行所有測試。
#   ./tests/stress/flaky.sh          約 5 分鐘（2 核心）
# Python / JS 改系統時間需要 libfaketime（pip install libfaketime），沒裝就用現在時間；瀏覽器測試用 E2E_NOW。
set -uo pipefail
cd "$(dirname "$0")/../.."
LIB=$(python3 -c "import glob, libfaketime, os; print(glob.glob(os.path.dirname(libfaketime.__file__) + '/**/libfaketime.so.1', recursive=True)[0])" 2>/dev/null || true)
[ -n "$LIB" ] || echo "沒有 libfaketime：單元測試用現在的日期執行"
fail=0
check() {                          # check <說明> <指令…>：失敗時印出是哪幾個測試
  local name=$1 out; shift
  if out=$("$@" 2>&1); then echo "OK    $name"; else fail=1; echo "FAIL  $name"; echo "$out" | grep -E "^(FAIL|ERROR):|^not ok|Error:" | head -20; fi
}
at() {                             # at <時間> <時區> <指令…>
  local t=$1 tz=$2; shift 2
  if [ -n "$LIB" ]; then env TZ="$tz" LD_PRELOAD="$LIB" FAKETIME="@$t" FAKETIME_NO_CACHE=1 "$@"; else env TZ="$tz" "$@"; fi
}

while IFS='|' read -r t tz; do
  check "JS   $t $tz" at "$t" "$tz" node --test tests/js/*.test.mjs
  check "Py   $t $tz" at "$t" "$tz" python3 -m unittest discover -s tests/py
done <<'DATES'
2026-12-31 23:58:00|UTC
2027-01-01 00:03:00|Asia/Taipei
2028-02-29 06:00:00|America/Los_Angeles
2027-03-31 16:20:00|UTC
2027-06-05 03:00:00|Asia/Taipei
DATES

pids=()                            # 每個 CPU 核心 2 個空轉程序：慢的時候才會出現的時間差問題
for _ in $(seq $(( $(nproc) * 2 ))); do ( while :; do :; done ) & pids+=($!); done
trap 'kill "${pids[@]}" 2>/dev/null' EXIT
for now in "" 2027-01-01T00:05:00+08:00 2026-12-26T14:00:00+08:00 2027-02-08T22:30:00+08:00; do
  check "瀏覽器（高負載）${now:-現在}" env E2E_NOW="$now" python3 tests/e2e/test_dashboard.py
done
[ $fail = 0 ] && echo "全部穩定" || { echo "有不穩定的測試"; exit 1; }
