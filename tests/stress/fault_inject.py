#!/usr/bin/env python3
"""
故障注入：逐一弄壞每個外部資料來源，跑完整的抓資料流程，確認「不會當機」而且「不會把既有資料弄丟」。

每個來源試 5 種壞法：抓不到、空物件、null、型別錯誤的陣列、缺欄位的物件。
只用合成資料（tests/fixtures/make_fixtures.py），不連網、不需要 token。

  python tests/stress/fault_inject.py                    # auto 模式（盤中更新），2 核心約 5 分鐘
  python tests/stress/fault_inject.py --mode full        # 可選 auto / macro / full
  python tests/stress/fault_inject.py --only tpex,sec    # 只測檔名含這些字的來源

有問題時結束代碼為 1，並列出是哪個來源、哪種壞法。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests/fixtures"
TODAY = "2026-10-19"
FAULTS = {"missing": None, "emptyobj": "{}", "null": "null", "badlist": '["x", 1, null]', "badrows": '[{"foo": "bar"}, {}]'}
KEEP = ("market.json", "stocks.json", "screen.json", "macro.json", "news.json", "sbl.json", "holders.json", "overview.json")
SHRINK = 0.93                       # 輸出檔比正常執行小這麼多 → 視為資料遺失


def pipeline(fx: Path, out: Path, mode: str, base: Path | None) -> str:
    """跑抓資料 + 總覽表，回傳錯誤訊息（空字串 = 正常）"""
    cmd = [sys.executable, str(ROOT / "scripts/fetch_data.py"), "--fixtures", str(fx), "--out", str(out), "--today", TODAY,
           "--watchlist", str(FIX / "watchlist.json"), "--us-watchlist", str(FIX / "us_watchlist.csv"), "--mode", mode]
    if base:
        cmd += ["--fallback-dir", str(base)]
    for c in (cmd, ["node", str(ROOT / "scripts/build_overview.mjs"), str(out)]):
        p = subprocess.run(c, capture_output=True, text=True)
        if p.returncode:
            return (p.stderr.strip().splitlines() or [f"exit {p.returncode}"])[-1][:200]
    return ""


def sources(fx: Path) -> list[str]:
    """要測的 fixture：格式相同的個股檔（FinMind 每個資料集、Yahoo 個股）只取一檔代表"""
    seen, pick = set(), []
    for f in sorted(p.name for p in fx.iterdir() if p.is_file()):
        kind = "_".join(f.split("_")[:2]) if f.startswith("finmind_") else f
        if f.startswith("yahoo_") and "IDX" not in f and "=" not in f:
            kind = "yahoo_stock"
        if kind not in seen:
            seen.add(kind)
            pick.append(f)
    return pick


def main() -> int:
    ap = argparse.ArgumentParser(description="逐一弄壞資料來源，檢查會不會當機或弄丟資料")
    ap.add_argument("--mode", choices=["auto", "macro", "full"], default="auto")
    ap.add_argument("--only", default="", help="只測檔名含這些字的來源（逗號分隔）")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        fx, base = tmp / "fx", tmp / "base"
        subprocess.run([sys.executable, str(FIX / "make_fixtures.py"), str(fx), "--today", TODAY], check=True, capture_output=True)
        err = pipeline(fx, base, "full", None)
        if err:
            print("正常資料就失敗：", err)
            return 1
        ref = tmp / "ref"           # 同一模式、來源都正常時的輸出大小
        pipeline(fx, ref, a.mode, base)
        normal = {k: (ref / k).stat().st_size for k in KEEP}

        def run(job: tuple[str, str]) -> str:
            name, fault = job
            with tempfile.TemporaryDirectory(dir=tmp) as d:
                broken, out = Path(d) / "fx", Path(d) / "out"
                shutil.copytree(fx, broken, copy_function=os.link)
                (broken / name).unlink()
                if FAULTS[fault] is not None:
                    (broken / name).write_text(FAULTS[fault])
                err = pipeline(broken, out, a.mode, base)
                if err:
                    return f"當機　{name}（{fault}）：{err}"
                # full 模式沒有上一份可以沿用，變小是正常的 → 只檢查會不會當機
                lost = [k for k in KEEP if a.mode != "full" and
                        (not (out / k).exists() or (out / k).stat().st_size < normal[k] * SHRINK)]
                return f"資料變少　{name}（{fault}）：{'、'.join(lost)}" if lost else ""

        words = [w for w in a.only.split(",") if w]
        jobs = [(n, f) for n in sources(fx) if not words or any(w in n for w in words) for f in FAULTS]
        print(f"{a.mode}：{len(jobs)} 種故障", flush=True)
        with ThreadPoolExecutor(os.cpu_count()) as pool:
            bad = [r for r in pool.map(run, jobs) if r]
    print("\n".join(bad) if bad else "全部通過：沒有當機、沒有弄丟資料")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
