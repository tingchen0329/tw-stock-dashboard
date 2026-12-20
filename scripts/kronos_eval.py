#!/usr/bin/env python3
"""
Kronos 第一階段：回溯驗證（只產生成績單，網站不顯示任何預測）

Kronos（https://github.com/shiyu-coder/Kronos，MIT 授權）是用 45 個交易所 K 線預訓練的開源模型，
輸入過去的開高低收量，逐日生成未來的 K 線。這個腳本回答「它在我的追蹤清單上到底準不準」：

  每隔 21 個交易日取一個過去的時間點，只給模型「那天以前」的 400 日還原 K 線，
  讓它模擬未來 20 個交易日（每檔 8 條路徑），再和真正發生的走勢比較，並和簡單基準比：
    方向命中率   vs 一律看漲、20 日動能
    排序能力     RankIC（預測報酬與實際報酬的等級相關，逐時間點算）vs 20 日動能
    區間涵蓋率   實際收盤落在模擬路徑最低～最高之間的比例
                 （8 條路徑時理想值 = 7/9 ≈ 78%：真實結果與 8 條路徑同分布時，排在 9 個名次中任一名的機率相同）
    波動度       預測的未來波動 vs 過去 60 日波動（誰比較接近實際）

子指令（只有 predict 需要 torch / pandas 與 Kronos 原始碼，其他只用標準函式庫）：
  restore  取回網站上的資料（與 fetch_data.py 相同的取回方式）
  plan     決定時間點與分工 → GitHub Actions matrix
  predict  跑模型，輸出一個分工的結果（--synthetic：不載入模型、改用隨機漫步，測試與示範用）
  merge    合併各分工 → kronos_eval.json（網站成績單）、kronos_rows.json（逐筆明細）、摘要 markdown
  attach   把 kronos_eval.json 放進網站資料並登記在 meta.json（deploy.yml 每次執行都做，結果才會保留）

用法見 .github/workflows/kronos-eval.yml。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Kronos 原始碼與模型權重固定版本（結果可重現；要升級時改這裡並重跑驗證）
KRONOS_REPO = "https://github.com/shiyu-coder/Kronos"
KRONOS_COMMIT = "67b630e67f6a18c9e9be918d9b4337c960db1e9a"
MODELS = {
    # per_job：每個 GitHub Actions 工作負責幾個時間點（2 核心約 0.5 / 2.6 / 8.3 秒 × 檔數 × 路徑數 × 時間點）
    "mini": {"repo": "NeoQuasar/Kronos-mini", "revision": None, "tokenizer": "NeoQuasar/Kronos-Tokenizer-2k",
             "tokenizerRevision": None, "context": 2048, "params": "4.1M", "per_job": 4},
    "small": {"repo": "NeoQuasar/Kronos-small", "revision": "901c26c1332695a2a8f243eb2f37243a37bea320",
              "tokenizer": "NeoQuasar/Kronos-Tokenizer-base", "tokenizerRevision": "0e0117387f39004a9016484a186a908917e22426",
              "context": 512, "params": "24.7M", "per_job": 1},
    "base": {"repo": "NeoQuasar/Kronos-base", "revision": None,
             "tokenizer": "NeoQuasar/Kronos-Tokenizer-base", "tokenizerRevision": "0e0117387f39004a9016484a186a908917e22426",
             "context": 512, "params": "102.3M", "per_job": 1},
}
# 隨機權重（--random-weights，只用來測試程式流程與計時；架構與正式模型相同）
RANDOM_ARCH = {"mini": dict(n_layers=4, d_model=256, n_heads=4, ff_dim=512),
               "small": dict(n_layers=8, d_model=512, n_heads=8, ff_dim=1024),
               "base": dict(n_layers=12, d_model=832, n_heads=16, ff_dim=2048)}

LOOKBACK = 400      # 給模型看的歷史交易日（官方範例值；small / base 的上限是 512）
HORIZON = 20        # 預測交易日數（約一個月）
SHORT = 5           # 另外看 5 日
STEP = 21           # 時間點間隔（≥ HORIZON → 各時間點的預測期間不重疊，t 值才有意義）
ANCHORS = 12        # 預設時間點數（約一年）
PATHS = 8           # 每檔模擬路徑數（區間涵蓋率需要至少 4 條）
TEMPERATURE = 1.0   # 取樣溫度與 top-p：官方範例值
TOP_P = 0.9
SEED = 20261220
LIMIT = {"tw": 0.10, "us": None}   # 台股漲跌幅 ±10%：每天的模擬收盤限制在前一天模擬收盤的 ±10%
HIST_VOL = 60       # 基準：過去 60 日波動
TOP_SHARE = 0.2     # 前 20% / 後 20% 報酬差

# lo / hi：所有路徑 20 日報酬的最低 / 最高；rank：實際 20 日報酬高於幾條路徑（0～路徑數）
ROW_COLS = ["code", "market", "k", "date", "last", "p5", "p20", "lo", "med", "hi", "rank", "pvol",
            "r5", "r20", "rvol", "mom20", "hvol"]
EVAL_FILE = "kronos_eval.json"
TPE = dt.timezone(dt.timedelta(hours=8))


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def now_iso() -> str:
    return dt.datetime.now(TPE).isoformat(timespec="seconds")


# ──────────────────────────────────────────────────────────────────────
# 時間點
# ──────────────────────────────────────────────────────────────────────
def calendar(stocks: list[dict], market: str) -> list[str]:
    """該市場的交易日：至少一半的個股有資料的日子（排除個別股票的零星日期）"""
    ss = [s for s in stocks if s["market"] == market]
    cnt: dict[str, int] = {}
    for s in ss:
        for d in s["dates"]:
            cnt[d] = cnt.get(d, 0) + 1
    need = max(1, len(ss) // 2)
    return sorted(d for d, c in cnt.items() if c >= need)


def anchor_dates(cal: list[str], n: int, lookback: int = LOOKBACK, horizon: int = HORIZON,
                 step: int = STEP) -> list[str]:
    """第 k 個時間點（k=0 最新）：最後一個「之後已有 horizon 天實際資料」的交易日往回 k × step 天"""
    last = len(cal) - 1 - horizon
    out = []
    for k in range(n):
        i = last - k * step
        if i < lookback - 1:
            break
        out.append(cal[i])
    return out


def market_anchors(stocks: list[dict], n: int, lookback: int = LOOKBACK) -> dict[str, list[str]]:
    return {m: anchor_dates(calendar(stocks, m), n, lookback) for m in ("tw", "us")
            if any(s["market"] == m for s in stocks)}


def windows(stocks: list[dict], anchors: dict[str, list[str]], ks: list[int], lookback: int = LOOKBACK,
            horizon: int = HORIZON):
    """要預測的 (個股, k, 位置 t)：t 當天有資料、之前有 lookback 天、之後有 horizon 天，且視窗內沒有缺值"""
    for k in ks:
        for s in stocks:
            dates = anchors.get(s["market"], [])
            if k >= len(dates):
                continue
            try:
                t = s["dates"].index(dates[k])
            except ValueError:
                continue
            if t < max(lookback - 1, HIST_VOL) or t + horizon >= len(s["dates"]):
                continue
            lo = t - lookback + 1
            ok = all(isinstance(v, (int, float)) and v > 0
                     for col in ("open", "high", "low", "close") for v in s[col][lo:t + horizon + 1])
            if ok:
                yield s, k, t


# ──────────────────────────────────────────────────────────────────────
# 單筆特徵（純 Python）
# ──────────────────────────────────────────────────────────────────────
def limit_path(closes: list[float], last: float, rate: float | None) -> list[float]:
    """漲跌幅限制：每天的收盤限制在前一天收盤的 ±rate（與 Kronos 官方 A 股範例相同的做法）"""
    if not rate:
        return list(closes)
    out, prev = [], last
    for c in closes:
        c = min(max(c, prev * (1 - rate)), prev * (1 + rate))
        out.append(c)
        prev = c
    return out


def _std(xs: list[float]) -> float | None:
    if len(xs) < 2:
        return None
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def _logrets(closes: list[float]) -> list[float]:
    return [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]


def quantile(xs: list[float], q: float) -> float | None:
    """線性內插分位數（與 numpy 預設相同）"""
    if not xs:
        return None
    s = sorted(xs)
    pos = (len(s) - 1) * q
    lo = math.floor(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def features(paths: list[list[float]], close: list[float], t: int, horizon: int = HORIZON,
             short: int = SHORT) -> dict:
    """
    paths：每條模擬路徑的未來 horizon 天收盤；close：該股完整收盤序列；t：時間點位置
    回傳預測與實際的報酬、波動（報酬用小數，波動是日報酬標準差）
    """
    last = close[t]
    fin = [p[horizon - 1] / last - 1 for p in paths]
    real = close[t + horizon] / last - 1
    vols = [v for v in (_std(_logrets([last] + p)) for p in paths) if v is not None]
    hist = close[t - HIST_VOL:t + 1]
    r4 = lambda v: None if v is None else round(v, 6)  # noqa: E731
    return {
        "last": round(last, 4),
        "p5": r4(sum(p[short - 1] / last - 1 for p in paths) / len(paths)),
        "p20": r4(sum(fin) / len(fin)),
        "lo": r4(min(fin)), "med": r4(quantile(fin, 0.5)), "hi": r4(max(fin)),
        "rank": sum(1 for x in fin if x < real),
        "pvol": r4(sum(vols) / len(vols) if vols else None),
        "r5": r4(close[t + short] / last - 1),
        "r20": r4(real),
        "rvol": r4(_std(_logrets(close[t:t + horizon + 1]))),
        "mom20": r4(last / close[t - 20] - 1),
        "hvol": r4(_std(_logrets(hist))),
    }


# ──────────────────────────────────────────────────────────────────────
# 指標（純 Python）
# ──────────────────────────────────────────────────────────────────────
def ranks(xs: list[float]) -> list[float]:
    """平均等級（同分取平均）"""
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return r


def pearson(x: list[float], y: list[float]) -> float | None:
    n = len(x)
    if n < 3:
        return None
    mx, my = sum(x) / n, sum(y) / n
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y))
    sxx = sum((a - mx) ** 2 for a in x)
    syy = sum((b - my) ** 2 for b in y)
    if sxx <= 0 or syy <= 0:
        return None
    return sxy / math.sqrt(sxx * syy)


def spearman(x: list, y: list, min_n: int = 5) -> float | None:
    pairs = [(a, b) for a, b in zip(x, y) if a is not None and b is not None]
    if len(pairs) < min_n:
        return None
    return pearson(ranks([a for a, _ in pairs]), ranks([b for _, b in pairs]))


def ic_stats(vals: list) -> dict:
    """逐時間點 IC 的平均、t 值（平均 ÷ 標準誤）、為正的比例"""
    v = [x for x in vals if x is not None]
    if not v:
        return {"mean": None, "t": None, "pos": None, "n": 0}
    sd = _std(v)
    return {"mean": round(sum(v) / len(v), 4),
            "t": round((sum(v) / len(v)) / (sd / math.sqrt(len(v))), 2) if sd and len(v) >= 3 else None,
            "pos": round(sum(1 for x in v if x > 0) / len(v), 4), "n": len(v)}


def _mean(xs) -> float | None:
    v = [x for x in xs if x is not None]
    return round(sum(v) / len(v), 6) if v else None


def hit_rate(pred, real) -> float | None:
    """方向命中率（實際報酬為 0 的不計）"""
    pairs = [(p, r) for p, r in zip(pred, real) if p is not None and r is not None and r != 0]
    if not pairs:
        return None
    return round(sum(1 for p, r in pairs if (p > 0) == (r > 0)) / len(pairs), 4)


def spread(score, real, share: float = TOP_SHARE) -> float | None:
    """依 score 排序：前 share 的平均實際報酬 − 後 share 的平均實際報酬"""
    pairs = sorted(((s, r) for s, r in zip(score, real) if s is not None and r is not None), key=lambda x: x[0])
    k = int(len(pairs) * share)
    if k < 1 or len(pairs) < 5:
        return None
    return round(sum(r for _, r in pairs[-k:]) / k - sum(r for _, r in pairs[:k]) / k, 6)


def metrics(rows: list[dict], paths: int = PATHS) -> dict:
    """一個模型、一個市場的所有預測 → 成績（paths：每筆預測的路徑數，決定區間涵蓋率的理想值）"""
    col = lambda name, rs=rows: [r[name] for r in rs]  # noqa: E731
    by_k: dict[int, list[dict]] = {}
    for r in rows:
        by_k.setdefault(r["k"], []).append(r)
    per = []
    for k in sorted(by_k):
        rs = by_k[k]
        per.append({
            "k": k, "date": rs[0]["date"], "n": len(rs),
            "ic": _r(spearman(col("p20", rs), col("r20", rs))),
            "momIc": _r(spearman(col("mom20", rs), col("r20", rs))),
            "ic5": _r(spearman(col("p5", rs), col("r5", rs))),
            "volIc": _r(spearman(col("pvol", rs), col("rvol", rs))),
            "hvolIc": _r(spearman(col("hvol", rs), col("rvol", rs))),
            "spread": spread(col("p20", rs), col("r20", rs)),
            "momSpread": spread(col("mom20", rs), col("r20", rs)),
            "hit": hit_rate(col("p20", rs), col("r20", rs)),
            "real": _mean(col("r20", rs)),
        })
    cover = [r["lo"] <= r["r20"] <= r["hi"] for r in rows if None not in (r["lo"], r["hi"], r["r20"])]
    pit = [0] * (paths + 1)                       # 實際報酬排在路徑中的名次分布（校準良好時大致平均）
    for r in rows:
        if r.get("rank") is not None and 0 <= r["rank"] <= paths:
            pit[r["rank"]] += 1
    vol_err = [abs(r["pvol"] - r["rvol"]) for r in rows if None not in (r["pvol"], r["rvol"])]
    hvol_err = [abs(r["hvol"] - r["rvol"]) for r in rows if None not in (r["hvol"], r["rvol"])]
    real = col("r20")
    return {
        "n": len(rows), "stocks": len({r["code"] for r in rows}), "anchors": len(per),
        "hit20": hit_rate(col("p20"), real),
        "upShare20": round(sum(1 for x in real if x is not None and x > 0) / max(1, sum(1 for x in real if x)), 4),
        "momHit20": hit_rate(col("mom20"), real),
        "hit5": hit_rate(col("p5"), col("r5")),
        "upShare5": round(sum(1 for x in col("r5") if x is not None and x > 0) / max(1, sum(1 for x in col("r5") if x)), 4),
        "ic": ic_stats([p["ic"] for p in per]),
        "momIc": ic_stats([p["momIc"] for p in per]),
        "ic5": ic_stats([p["ic5"] for p in per]),
        "spread": ic_stats([p["spread"] for p in per]),
        "momSpread": ic_stats([p["momSpread"] for p in per]),
        "cover": round(sum(cover) / len(cover), 4) if cover else None,
        "below": _share(rows, lambda r: r["r20"] < r["lo"]), "above": _share(rows, lambda r: r["r20"] > r["hi"]),
        "ideal": round((paths - 1) / (paths + 1), 4), "idealTail": round(1 / (paths + 1), 4), "pit": pit,
        "width": _mean([r["hi"] - r["lo"] for r in rows if None not in (r["lo"], r["hi"])]),
        "volMae": _mean(vol_err), "hvolMae": _mean(hvol_err),
        "volIc": ic_stats([p["volIc"] for p in per]),
        "hvolIc": ic_stats([p["hvolIc"] for p in per]),
        "predMean": _mean(col("p20")), "realMean": _mean(real),
        "perAnchor": per,
    }


def _r(v):
    return None if v is None else round(v, 4)


def _share(rows, pred) -> float | None:
    rs = [r for r in rows if None not in (r.get("lo"), r.get("hi"), r.get("r20"))]
    return round(sum(1 for r in rs if pred(r)) / len(rs), 4) if rs else None


def verdict(m: dict) -> dict:
    """
    自動判讀（門檻刻意保守：12 個時間點的樣本很小，寧可錯過也不要誤判有效）
      方向：命中率比「一律看漲」與「20 日動能」中較好的高 3 個百分點以上
      排序：RankIC 平均 ≥ 0.03、t 值 ≥ 2，而且高於 20 日動能
      區間：實際收盤落在模擬路徑最低～最高之間的比例，與理想值（路徑數 n 時為 (n−1)/(n+1)）相差 10 個百分點以內
      波動：預測誤差小於過去 60 日波動，而且波動排序不輸過去 60 日波動
    第二階段建議：排序有效 → 可以做成選股 / 總覽的參考欄位；波動與區間有效 → 可以在個股頁畫「可能區間」
    """
    checks = []
    if m.get("hit20") is not None:
        base = max(x for x in (m.get("upShare20"), m.get("momHit20"), 0) if x is not None)
        ok = m["hit20"] - base >= 0.03
        checks.append({"key": "direction", "ok": ok, "text":
                       f"20 日方向命中率 {m['hit20']:.0%}，基準（一律看漲 / 20 日動能中較好的）{base:.0%}："
                       + ("明顯較好" if ok else "沒有明顯優於基準")})
    ic, mic = m.get("ic") or {}, m.get("momIc") or {}
    if ic.get("mean") is not None:
        ok = ic["mean"] >= 0.03 and (ic.get("t") or 0) >= 2 and ic["mean"] > (mic.get("mean") or 0)
        weak = not ok and ic["mean"] > 0 and (ic.get("t") or 0) >= 1
        text = f"排序能力 RankIC 平均 {ic['mean']:+.3f}（t 值 {ic['t'] if ic.get('t') is not None else 'N/A'}）"
        if mic.get("mean") is not None:
            text += f"，20 日動能 {mic['mean']:+.3f}"
        text += "：" + ("有統計上顯著的排序能力" if ok else "略有排序能力但不顯著" if weak else "沒有排序能力")
        checks.append({"key": "rank", "ok": ok, "text": text})
    if m.get("cover") is not None:
        c, ideal, tail = m["cover"], m.get("ideal", 0.78), m.get("idealTail", 0.11)
        ok = abs(c - ideal) <= 0.10
        text = (f"實際 20 日後收盤落在模擬路徑最低～最高之間 {c:.0%}（理想約 {ideal:.0%}）："
                + ("合理" if ok else "範圍太窄（模型太有自信）" if c < ideal else "範圍太寬（參考價值低）"))
        lo, hi = m.get("below") or 0, m.get("above") or 0
        if max(lo, hi) > 2 * tail and abs(lo - hi) > tail:
            text += f"；實際{'低於所有路徑' if lo > hi else '高於所有路徑'}的情況偏多（{max(lo, hi):.0%}，理想約 {tail:.0%}），" \
                    f"預測整體偏{'樂觀' if lo > hi else '悲觀'}"
        checks.append({"key": "interval", "ok": ok, "text": text})
    if m.get("volMae") is not None and m.get("hvolMae") is not None:
        vi, hi = (m.get("volIc") or {}).get("mean"), (m.get("hvolIc") or {}).get("mean")
        ok = m["volMae"] < m["hvolMae"] and (vi is not None and hi is not None and vi >= hi)
        checks.append({"key": "vol", "ok": ok, "text":
                       f"波動度預測誤差 {m['volMae'] * 100:.2f}%，過去 60 日波動 {m['hvolMae'] * 100:.2f}%："
                       + ("比過去波動更準" if ok else "沒有比直接用過去波動更準")})
    by = {c["key"]: c["ok"] for c in checks}
    uses = []
    if by.get("rank"):
        uses.append("排序分數（選股 / 總覽的參考欄位）")
    if by.get("vol") and by.get("interval"):
        uses.append("個股頁的未來 20 日可能區間")
    return {"checks": checks, "phase2": bool(uses), "uses": uses,
            "text": ("可以進入第二階段：" + "、".join(uses) + "（標示實驗性）") if uses
            else "不建議放上網站：沒有一項明顯優於簡單基準"}


# ──────────────────────────────────────────────────────────────────────
# 子指令
# ──────────────────────────────────────────────────────────────────────
def cmd_restore(a) -> int:
    sys.path.insert(0, str(HERE))
    import fetch_data as fd
    out = Path(a.out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    meta, src = fd.restore_previous(a.site_url, out, Path(a.fallback_dir) if a.fallback_dir else None)
    if src not in ("web", "cache"):
        log(f"取不到網站資料（{src}）")
        return 1
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), "utf-8")   # restore_previous 只取回清單上的檔案
    log(f"已取回網站資料（{src}，{meta.get('generatedAt')}）")
    return 0


def cmd_plan(a) -> int:
    kline = json.loads(Path(a.kline).read_text("utf-8"))
    models = [m.strip() for m in a.models.split(",") if m.strip()]
    bad = [m for m in models if m not in MODELS]
    if bad or not models:
        log(f"不認得的模型：{bad}（可用：{', '.join(MODELS)}）")
        return 2
    anchors = market_anchors(kline["stocks"], a.anchors, a.lookback)
    n = max((len(v) for v in anchors.values()), default=0)
    if not n:
        log("資料不足：沒有可用的時間點")
        return 1
    matrix = []
    for m in models:
        per = MODELS[m]["per_job"]
        for i in range(0, n, per):
            ks = list(range(i, min(n, i + per)))
            matrix.append({"model": m, "anchors": ",".join(map(str, ks)), "name": f"{m}-{ks[0]:02d}"})
    plan = {"models": models, "anchors": anchors, "n": n, "lookback": a.lookback, "paths": a.paths, "matrix": matrix}
    Path(a.out).write_text(json.dumps(plan, ensure_ascii=False), "utf-8")
    log(f"時間點 {n} 個（台股 {anchors.get('tw', [None])[-1]}～{anchors.get('tw', [None])[0]}），分成 {len(matrix)} 個工作")
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a", encoding="utf-8") as f:
            f.write(f"matrix={json.dumps(matrix)}\n")
    return 0


def _load_model(name: str, kronos_dir: str, device: str, random_weights: bool):
    sys.path.insert(0, kronos_dir)
    import torch
    from model import Kronos, KronosPredictor, KronosTokenizer  # type: ignore
    spec = MODELS[name]
    info = {"repo": spec["repo"], "revision": spec["revision"], "tokenizer": spec["tokenizer"],
            "tokenizerRevision": spec["tokenizerRevision"], "params": spec["params"], "random": random_weights}
    if random_weights:
        torch.manual_seed(0)
        tok = KronosTokenizer(d_in=6, d_model=256, n_heads=4, ff_dim=512, n_enc_layers=4, n_dec_layers=4,
                              ffn_dropout_p=0, attn_dropout_p=0, resid_dropout_p=0, s1_bits=10, s2_bits=10,
                              beta=0.05, gamma0=1.0, gamma=1.1, zeta=0.05, group_size=4)
        model = Kronos(s1_bits=10, s2_bits=10, ffn_dropout_p=0, attn_dropout_p=0, resid_dropout_p=0,
                       token_dropout_p=0, learn_te=True, **RANDOM_ARCH[name])
    else:
        tok = KronosTokenizer.from_pretrained(spec["tokenizer"], revision=spec["tokenizerRevision"])
        model = Kronos.from_pretrained(spec["repo"], revision=spec["revision"])
        try:                                          # 記錄實際用到的權重版本（沒有固定版本的模型）
            from huggingface_hub import HfApi
            api = HfApi()
            info["sha"] = api.model_info(spec["repo"], revision=spec["revision"]).sha
            info["tokenizerSha"] = api.model_info(spec["tokenizer"], revision=spec["tokenizerRevision"]).sha
        except Exception as e:  # noqa: BLE001
            log(f"查不到權重版本：{str(e)[:100]}")
    tok.eval()
    model.eval()
    return KronosPredictor(model, tok, device=device, max_context=spec["context"]), info


def _synthetic_paths(s: dict, t: int, paths: int, horizon: int, seed: int) -> list[list[float]]:
    """測試 / 示範用：以過去 60 日波動做隨機漫步（沒有任何預測能力，成績應該接近基準）"""
    import random
    rng = random.Random(f"{seed}:{s['code']}:{t}")
    vol = _std(_logrets(s["close"][t - HIST_VOL:t + 1])) or 0.02
    out = []
    for _ in range(paths):
        c, p = s["close"][t], []
        for _ in range(horizon):
            c *= math.exp(rng.gauss(-vol * vol / 2, vol))
            p.append(c)
        out.append(p)
    return out


def cmd_predict(a) -> int:
    kline = json.loads(Path(a.kline).read_text("utf-8"))
    plan = json.loads(Path(a.plan).read_text("utf-8"))
    anchors = plan["anchors"]
    lookback = plan.get("lookback", LOOKBACK)
    paths = plan.get("paths", PATHS)
    ks = [int(x) for x in a.anchors.split(",")]
    jobs = list(windows(kline["stocks"], anchors, ks, lookback))
    log(f"{a.model}：時間點 {ks}，{len(jobs)} 筆 × {paths} 條路徑")
    t0 = time.time()
    if a.synthetic:
        info = {"repo": MODELS[a.model]["repo"], "params": MODELS[a.model]["params"], "synthetic": True}
        sims = [_synthetic_paths(s, t, paths, HORIZON, SEED) for s, _, t in jobs]
        env = {}
    else:
        import numpy as np
        import pandas as pd
        import torch
        torch.set_num_threads(max(1, os.cpu_count() or 1))
        predictor, info = _load_model(a.model, a.kronos_dir, a.device, a.random_weights)
        env = {"torch": torch.__version__, "threads": torch.get_num_threads(), "device": a.device}
        seqs = []                                     # 每條路徑一個序列（Kronos 的 sample_count 會把路徑平均掉）
        for j, (s, _, t) in enumerate(jobs):
            lo = t - lookback + 1
            df = pd.DataFrame({c: np.asarray(s[c][lo:t + 1], dtype="float64") for c in ("open", "high", "low", "close")})
            df["volume"] = np.asarray([v or 0 for v in s["volume"][lo:t + 1]], dtype="float64")
            xs = pd.Series(pd.to_datetime(s["dates"][lo:t + 1]))
            ys = pd.Series(pd.to_datetime(s["dates"][t + 1:t + HORIZON + 1]))
            seqs += [(j, df, xs, ys)] * paths
        sims = [[] for _ in jobs]
        for b in range(0, len(seqs), a.batch):
            chunk = seqs[b:b + a.batch]
            torch.manual_seed(SEED + 1000 * ks[0] + b)
            tb = time.time()
            with torch.no_grad():
                outs = predictor.predict_batch([c[1] for c in chunk], [c[2] for c in chunk], [c[3] for c in chunk],
                                               pred_len=HORIZON, T=TEMPERATURE, top_k=0, top_p=TOP_P,
                                               sample_count=1, verbose=False)
            for (j, *_), o in zip(chunk, outs):
                sims[j].append([float(x) for x in o["close"].values])
            log(f"  {min(b + a.batch, len(seqs))}/{len(seqs)}（{time.time() - tb:.0f} 秒）")
    rows = []
    for (s, k, t), ps in zip(jobs, sims):
        ps = [limit_path(p, s["close"][t], LIMIT.get(s["market"])) for p in ps]
        f = features(ps, s["close"], t)
        rows.append([s["code"], s["market"], k, s["dates"][t]] + [f[c] for c in ROW_COLS[4:]])
    part = {"model": a.model, "anchors": ks, "info": info, "env": env, "seconds": round(time.time() - t0, 1),
            "paths": paths, "lookback": lookback, "cols": ROW_COLS, "rows": rows}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(part, ensure_ascii=False), "utf-8")
    log(f"完成：{len(rows)} 筆，{part['seconds']} 秒 → {a.out}")
    return 0


def merge_parts(parts: list[dict], plan: dict, kline_meta: dict | None = None) -> tuple[dict, dict]:
    """→ (kronos_eval.json, kronos_rows.json)"""
    models = plan["models"]
    done = {(p["model"], k) for p in parts for k in p["anchors"]}
    expected = [(job["model"], int(k)) for job in plan["matrix"] for k in job["anchors"].split(",")]
    missing = sorted({(m, k) for m, k in expected if (m, k) not in done})
    all_rows, results, verdicts, info = [], {}, {}, {}
    for m in models:
        mine = [p for p in parts if p["model"] == m]
        if not mine:
            continue
        rows = [dict(zip(p["cols"], r)) for p in mine for r in p["rows"]]
        all_rows += [[m] + r for p in mine for r in p["rows"]]
        first = mine[0]
        info[m] = {**first["info"], "seconds": round(sum(p["seconds"] for p in mine), 1), "jobs": len(mine),
                   "env": first.get("env", {})}
        results[m], verdicts[m] = {}, {}
        for mk in ("tw", "us"):
            rs = [r for r in rows if r["market"] == mk]
            if rs:
                results[m][mk] = metrics(rs, plan.get("paths", PATHS))
                verdicts[m][mk] = verdict(results[m][mk])
    tw = {m: results[m]["tw"] for m in results if "tw" in results[m]}
    best = max(tw, key=lambda m: (verdicts[m]["tw"]["phase2"], sum(1 for c in verdicts[m]["tw"]["checks"] if c["ok"]),
                                  (tw[m]["ic"]["mean"] or -1))) if tw else None
    synthetic = any(i.get("synthetic") for i in info.values())
    rnd = any(i.get("random") for i in info.values())
    ev = {
        "schema": 1, "generatedAt": now_iso(), "dataAt": (kline_meta or {}).get("sourceAt"),
        "synthetic": synthetic, "randomWeights": rnd,
        "kronos": {"url": KRONOS_REPO, "commit": KRONOS_COMMIT, "license": "MIT"},
        "setup": {"lookback": plan.get("lookback", LOOKBACK), "horizon": HORIZON, "short": SHORT, "step": STEP,
                  "paths": plan.get("paths", PATHS), "temperature": TEMPERATURE, "topP": TOP_P, "seed": SEED,
                  "limit": LIMIT, "histVol": HIST_VOL, "topShare": TOP_SHARE},
        "anchors": plan["anchors"], "models": info, "results": results, "verdict": verdicts, "best": best,
        "missing": [{"model": m, "k": k} for m, k in missing],
    }
    return ev, {"cols": ["model"] + ROW_COLS, "rows": all_rows}


def summary_md(ev: dict) -> str:
    pct = lambda v: "N/A" if v is None else f"{v:.0%}"  # noqa: E731
    num = lambda v, d=3: "N/A" if v is None else f"{v:+.{d}f}"  # noqa: E731
    out = [f"## Kronos 回溯驗證（{ev['generatedAt']}）", ""]
    if ev.get("synthetic") or ev.get("randomWeights"):
        out += ["> ⚠️ 這是測試結果（合成預測或隨機權重），不是真正的模型成績。", ""]
    s = ev["setup"]
    out.append(f"回看 {s['lookback']} 日、預測 {s['horizon']} 日、每 {s['step']} 個交易日一個時間點、每檔 {s['paths']} 條路徑。")
    if ev.get("missing"):
        out.append(f"\n⚠️ 有 {len(ev['missing'])} 個工作沒有結果（模型 / 時間點）：{ev['missing']}")
    for mk, label in (("tw", "台股"), ("us", "美股")):
        ms = [m for m in ev["results"] if mk in ev["results"][m]]
        if not ms:
            continue
        out += ["", f"### {label}", "", "| 指標 | " + " | ".join(f"Kronos-{m}" for m in ms) + " | 基準 |",
                "|---|" + "---|" * (len(ms) + 1)]
        R = [ev["results"][m][mk] for m in ms]
        b = R[0]
        out.append("| 20 日方向命中率 | " + " | ".join(pct(r["hit20"]) for r in R)
                   + f" | 一律看漲 {pct(b['upShare20'])}、動能 {pct(b['momHit20'])} |")
        out.append("| RankIC 平均（t 值） | " + " | ".join(f"{num(r['ic']['mean'])}（{r['ic']['t']}）" for r in R)
                   + f" | 動能 {num(b['momIc']['mean'])}（{b['momIc']['t']}） |")
        pc1 = lambda v: "N/A" if v is None else f"{v * 100:+.1f}%"  # noqa: E731
        out.append("| 前 20% − 後 20%（每期平均） | " + " | ".join(pc1(r["spread"]["mean"]) for r in R)
                   + f" | 動能 {pc1(b['momSpread']['mean'])} |")
        out.append("| 落在路徑範圍內 | " + " | ".join(pct(r["cover"]) for r in R) + f" | 理想 {pct(b['ideal'])} |")
        hv = "N/A" if b.get("hvolMae") is None else f"{b['hvolMae'] * 100:.2f}%"
        out.append("| 波動預測誤差 | " + " | ".join("N/A" if r["volMae"] is None else f"{r['volMae'] * 100:.2f}%" for r in R)
                   + f" | 過去 60 日 {hv} |")
        out.append("")
        for m in ms:
            v = ev["verdict"][m][mk]
            out.append(f"- **Kronos-{m}**：{v['text']}")
            out += [f"  - {'✅' if c['ok'] else '❌'} {c['text']}" for c in v["checks"]]
    return "\n".join(out) + "\n"


def cmd_merge(a) -> int:
    plan = json.loads(Path(a.plan).read_text("utf-8"))
    parts = []
    for f in a.parts:
        try:
            parts.append(json.loads(Path(f).read_text("utf-8")))
        except Exception as e:  # noqa: BLE001
            log(f"略過 {f}：{e}")
    if not parts:
        log("沒有任何結果")
        return 1
    kmeta = None
    if a.kline and Path(a.kline).exists():
        k = json.loads(Path(a.kline).read_text("utf-8"))
        kmeta = {"sourceAt": k.get("sourceAt")}
    ev, rows = merge_parts(parts, plan, kmeta)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / EVAL_FILE).write_text(json.dumps(ev, ensure_ascii=False, separators=(",", ":")), "utf-8")
    (out / "kronos_rows.json").write_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")), "utf-8")
    md = summary_md(ev)
    (out / "summary.md").write_text(md, "utf-8")
    if not getattr(a, "quiet", False):
        print(md)
    return 0


def cmd_attach(a) -> int:
    """
    把較新的 kronos_eval.json（GitHub Actions 快取 --src）放進網站資料 --out，並登記在 meta.json：
      meta.bytes 有列 → 下次 restore_previous() 會取回（結果一直保留，不必每次重跑驗證）
      meta.kronos     → 網頁據此顯示「Kronos 驗證」入口與快取版本
    合成預測 / 隨機權重的結果不放上正式網站（--allow-test 例外：本機預覽與端對端測試）
    """
    out = Path(a.out)
    meta_f = out / "meta.json"
    if not meta_f.exists():
        log("沒有 meta.json，略過")
        return 0
    read = lambda p: json.loads(p.read_text("utf-8")) if p.exists() else None  # noqa: E731
    cur = _safe_read(out / EVAL_FILE, read)
    new = _safe_read(Path(a.src) / EVAL_FILE, read) if a.src else None
    ok = lambda e: (isinstance(e, dict) and e.get("schema") == 1 and isinstance(e.get("results"), dict)  # noqa: E731
                    and (a.allow_test or not (e.get("synthetic") or e.get("randomWeights"))))
    pick = max((e for e in (cur, new) if ok(e)), key=lambda e: e.get("generatedAt", ""), default=None)
    meta = json.loads(meta_f.read_text("utf-8"))
    if not pick:
        if (out / EVAL_FILE).exists():
            (out / EVAL_FILE).unlink()
        meta.get("bytes", {}).pop(EVAL_FILE, None)
        meta.pop("kronos", None)
        meta_f.write_text(json.dumps(meta, ensure_ascii=False, separators=(",", ":")), "utf-8")
        return 0
    if pick is not cur:
        log(f"Kronos 驗證結果更新為 {pick['generatedAt']}")
    data = json.dumps(pick, ensure_ascii=False, separators=(",", ":"))
    (out / EVAL_FILE).write_text(data, "utf-8")
    meta.setdefault("bytes", {})[EVAL_FILE] = len(data.encode("utf-8"))
    meta["kronos"] = {"generatedAt": pick["generatedAt"], "best": pick.get("best"),
                      "phase2": bool(pick.get("best") and pick["verdict"][pick["best"]].get("tw", {}).get("phase2")),
                      "models": list(pick["results"]), "test": bool(pick.get("synthetic") or pick.get("randomWeights"))}
    meta_f.write_text(json.dumps(meta, ensure_ascii=False, separators=(",", ":")), "utf-8")
    return 0


def _safe_read(p: Path, read):
    try:
        return read(p)
    except Exception as e:  # noqa: BLE001
        log(f"讀不到 {p}：{e}")
        return None


def cmd_demo(a) -> int:
    """本機預覽 / 端對端測試：plan + 合成預測（隨機漫步）+ merge，一次完成（不需要 torch）"""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        rc = cmd_plan(argparse.Namespace(kline=a.kline, models=a.models, anchors=a.anchors, paths=PATHS,
                                         lookback=a.lookback, out=str(tmp / "plan.json")))
        if rc:
            return rc
        plan = json.loads((tmp / "plan.json").read_text("utf-8"))
        parts = []
        for job in plan["matrix"]:
            f = tmp / f"{job['name']}.json"
            cmd_predict(argparse.Namespace(kline=a.kline, plan=str(tmp / "plan.json"), model=job["model"],
                                           anchors=job["anchors"], synthetic=True, out=str(f)))
            parts.append(str(f))
        return cmd_merge(argparse.Namespace(parts=parts, plan=str(tmp / "plan.json"), kline=a.kline, out=a.out, quiet=True))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("restore", help="取回網站資料")
    p.add_argument("--site-url", required=True)
    p.add_argument("--out", default="site")
    p.add_argument("--fallback-dir")
    p = sub.add_parser("plan", help="決定時間點與分工")
    p.add_argument("--kline", required=True)
    p.add_argument("--models", default="mini,small")
    p.add_argument("--anchors", type=int, default=ANCHORS)
    p.add_argument("--paths", type=int, default=PATHS)
    p.add_argument("--lookback", type=int, default=LOOKBACK)
    p.add_argument("--out", default="plan.json")
    p = sub.add_parser("predict", help="跑模型（一個分工）")
    p.add_argument("--kline", required=True)
    p.add_argument("--plan", required=True)
    p.add_argument("--model", required=True, choices=list(MODELS))
    p.add_argument("--anchors", required=True, help="時間點編號，逗號分隔（0 = 最新）")
    p.add_argument("--kronos-dir", default=".kronos-src", help="Kronos 原始碼（固定 commit）")
    p.add_argument("--device", default="cpu")
    p.add_argument("--batch", type=int, default=64, help="每批序列數（路徑 × 個股）")
    p.add_argument("--random-weights", action="store_true", help="不下載權重、用隨機權重（只測流程與速度）")
    p.add_argument("--synthetic", action="store_true", help="不載入模型、用隨機漫步（測試與示範用）")
    p.add_argument("--out", required=True)
    p = sub.add_parser("merge", help="合併結果、算成績")
    p.add_argument("parts", nargs="*")
    p.add_argument("--plan", required=True)
    p.add_argument("--kline")
    p.add_argument("--out", default="kronos")
    p = sub.add_parser("demo", help="合成結果（本機預覽 / 測試）")
    p.add_argument("--kline", required=True)
    p.add_argument("--models", default="mini,small")
    p.add_argument("--anchors", type=int, default=ANCHORS)
    p.add_argument("--lookback", type=int, default=LOOKBACK)
    p.add_argument("--out", required=True)
    p = sub.add_parser("attach", help="放進網站資料")
    p.add_argument("--src", help="新的結果所在資料夾（Actions 快取）")
    p.add_argument("--out", default="_site/data")
    p.add_argument("--allow-test", action="store_true", help="允許合成 / 隨機權重的結果（本機預覽、測試）")
    a = ap.parse_args(argv)
    return {"restore": cmd_restore, "plan": cmd_plan, "predict": cmd_predict, "merge": cmd_merge,
            "attach": cmd_attach, "demo": cmd_demo}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
