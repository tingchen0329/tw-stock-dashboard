"""
Kronos 回溯驗證（scripts/kronos_eval.py）：指標、時間點、合併、放上網站

只用標準函式庫；需要 torch 的實際推論測試只有在環境變數 KRONOS_DIR 指向 Kronos 原始碼時才跑：
    KRONOS_DIR=/path/to/Kronos python -m unittest tests.py.test_kronos_eval
"""
import argparse
import json
import math
import os
import random
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import kronos_eval as ke  # noqa: E402


def fake_kline(n_tw=12, n_us=6, days=700, seed=1):
    """隨機漫步的合成 K 線（固定波動），台股、美股各自的交易日"""
    rng = random.Random(seed)
    import datetime as dt
    d0 = dt.date(2023, 1, 2)
    cal = [d0 + dt.timedelta(days=i) for i in range(days * 2) if (d0 + dt.timedelta(days=i)).weekday() < 5][:days]
    stocks = []
    for m, n in (("tw", n_tw), ("us", n_us)):
        for i in range(n):
            c, closes = 100.0, []
            for _ in cal:
                c *= math.exp(rng.gauss(0, 0.02))
                closes.append(round(c, 4))
            stocks.append({"code": f"{m}{i}", "name": "", "market": m, "dates": [d.isoformat() for d in cal],
                           "open": closes, "high": [x * 1.01 for x in closes], "low": [x * 0.99 for x in closes],
                           "close": closes, "volume": [1000] * days})
    return {"generatedAt": "2026-12-20T00:00:00", "sourceAt": "2026-12-19T19:30:00+08:00", "stocks": stocks}


class Stats(unittest.TestCase):
    def test_ranks_ties_and_spearman(self):
        self.assertEqual(ke.ranks([10, 20, 20, 5]), [2, 3.5, 3.5, 1])
        self.assertAlmostEqual(ke.spearman([1, 2, 3, 4, 5], [5, 6, 7, 8, 9]), 1.0)
        self.assertAlmostEqual(ke.spearman([1, 2, 3, 4, 5], [9, 8, 7, 6, 5]), -1.0)
        self.assertIsNone(ke.spearman([1, 2, 3, 4], [1, 2, 3, 4]))           # 少於 5 檔不算
        self.assertIsNone(ke.spearman([1, 1, 1, 1, 1], [1, 2, 3, 4, 5]))     # 沒有變異
        self.assertAlmostEqual(ke.spearman([1, 2, None, 4, 5, 6], [2, 1, 3, 4, 6, 5]), 0.8)

    def test_ic_stats_t_value(self):
        s = ke.ic_stats([0.1, 0.2, 0.3, None])
        self.assertEqual(s["n"], 3)
        self.assertAlmostEqual(s["mean"], 0.2)
        self.assertAlmostEqual(s["t"], round(0.2 / (0.1 / math.sqrt(3)), 2))
        self.assertEqual(s["pos"], 1.0)
        self.assertEqual(ke.ic_stats([None])["mean"], None)

    def test_quantile_matches_numpy_linear(self):
        xs = [3, 1, 4, 1, 5, 9, 2, 6]
        self.assertAlmostEqual(ke.quantile(xs, 0.1), 1.0)
        self.assertAlmostEqual(ke.quantile(xs, 0.5), 3.5)
        self.assertAlmostEqual(ke.quantile(xs, 0.9), 6.9)

    def test_hit_rate_and_spread(self):
        self.assertEqual(ke.hit_rate([1, -1, 1, 1], [0.1, -0.2, -0.1, 0]), round(2 / 3, 4))   # 實際 0 不計
        self.assertAlmostEqual(ke.spread(list(range(10)), [x / 100 for x in range(10)]), 0.08)

    def test_limit_path_tw(self):
        for a, b in zip(ke.limit_path([120, 120, 90], 100, 0.1), [110, 120, 108.0]):
            self.assertAlmostEqual(a, b)
        self.assertEqual(ke.limit_path([120], 100, None), [120])


class Features(unittest.TestCase):
    def test_features_values(self):
        close = [100.0 * (1.01 ** i) for i in range(100)]
        t = 70
        paths = [[close[t] * (1 + 0.001 * (j + 1)) ** (d + 1) for d in range(20)] for j in range(8)]
        f = ke.features(paths, close, t)
        self.assertAlmostEqual(f["r20"], round(1.01 ** 20 - 1, 6))
        self.assertAlmostEqual(f["r5"], round(1.01 ** 5 - 1, 6))
        self.assertAlmostEqual(f["mom20"], round(1.01 ** 20 - 1, 6))
        self.assertEqual(f["rank"], 8)                        # 實際漲幅高於所有路徑
        self.assertAlmostEqual(f["lo"], round(1.001 ** 20 - 1, 6))
        self.assertAlmostEqual(f["hi"], round(1.008 ** 20 - 1, 6))
        self.assertAlmostEqual(f["hvol"], 0.0, places=6)      # 固定漲幅 → 波動 0
        self.assertLess(f["pvol"], 1e-6)

    def test_calendar_and_anchors(self):
        k = fake_kline(days=700)
        k["stocks"][0]["dates"] = k["stocks"][0]["dates"] + ["2099-01-01"]     # 個別股票的零星日期不算交易日
        cal = ke.calendar(k["stocks"], "tw")
        self.assertNotIn("2099-01-01", cal)
        a = ke.anchor_dates(cal, 50)
        self.assertEqual(a[0], cal[len(cal) - 1 - ke.HORIZON])
        self.assertEqual(cal.index(a[0]) - cal.index(a[1]), ke.STEP)
        self.assertGreaterEqual(cal.index(a[-1]), ke.LOOKBACK - 1)             # 每個時間點都有足夠歷史
        self.assertEqual(len(a), (len(cal) - 1 - ke.HORIZON - (ke.LOOKBACK - 1)) // ke.STEP + 1)

    def test_windows_skip_missing(self):
        k = fake_kline(days=600)
        anchors = ke.market_anchors(k["stocks"], 3)
        s0, s1 = k["stocks"][0], k["stocks"][1]
        t = s0["dates"].index(anchors["tw"][0])
        s0["close"] = s0["close"][:t + 3] + [None] + s0["close"][t + 4:]          # k=0 的未來視窗缺值 → 只略過 k=0
        s1["dates"] = [d for d in s1["dates"] if d != anchors["tw"][1]]           # 當天沒交易 → 略過
        got = {(s["code"], k_) for s, k_, _ in ke.windows(k["stocks"], anchors, [0, 1, 2])}
        self.assertNotIn(("tw0", 0), got)
        self.assertIn(("tw0", 1), got)
        self.assertNotIn(("tw1", 1), got)
        self.assertIn(("us0", 2), got)


def rows_from(pairs, k=0, paths=8, lo=-0.1, hi=0.1):
    return [{"code": f"S{i}", "market": "tw", "k": k, "date": f"2026-0{k + 1}-01", "last": 100, "p5": p / 4, "p20": p,
             "lo": lo, "med": p, "hi": hi, "rank": 4, "pvol": 0.01 + 0.001 * i, "r5": r / 4, "r20": r,
             "rvol": 0.01 + 0.001 * i, "mom20": -p, "hvol": 0.02 + 0.001 * i} for i, (p, r) in enumerate(pairs)]


class Metrics(unittest.TestCase):
    def test_perfect_ranking_passes_rank_check(self):
        rng = random.Random(7)
        rows = []
        for k in range(6):                                    # 實際 = 預測 + 少量雜訊 → 排序能力強但不完美
            rows += rows_from([(x / 100, x / 100 + rng.gauss(0, 0.03)) for x in range(-5, 15)], k=k)
        m = ke.metrics(rows, 8)
        self.assertGreater(m["ic"]["mean"], 0.5)
        self.assertGreater(m["ic"]["t"], 2)
        self.assertLess(m["momIc"]["mean"], -0.5)
        self.assertEqual(m["anchors"], 6)
        self.assertAlmostEqual(m["ideal"], 7 / 9, places=4)
        self.assertEqual(sum(m["pit"]), len(rows))
        v = ke.verdict(m)
        by = {c["key"]: c for c in v["checks"]}
        self.assertTrue(by["rank"]["ok"])
        self.assertTrue(by["vol"]["ok"])                    # 預測波動誤差 0 < 過去波動誤差 0.01，排序相同
        self.assertTrue(v["phase2"])
        self.assertIn("排序分數", v["text"])

    def test_no_skill_fails_and_interval_bias(self):
        rng = random.Random(3)
        rows = []
        for k in range(8):
            rows += rows_from([(rng.gauss(0, 0.05), rng.gauss(0, 0.05)) for _ in range(30)], k=k, lo=0.05, hi=0.3)
        m = ke.metrics(rows, 8)
        v = ke.verdict(m)
        by = {c["key"]: c for c in v["checks"]}
        self.assertFalse(by["rank"]["ok"])
        self.assertFalse(by["interval"]["ok"])
        self.assertIn("偏樂觀", by["interval"]["text"])     # 實際常低於所有路徑
        self.assertFalse(v["phase2"])
        self.assertIn("不建議放上網站", v["text"])


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "kline.json").write_text(json.dumps(fake_kline()))

    def tearDown(self):
        self.tmp.cleanup()

    def run_all(self, models="mini,small", drop=()):
        d = self.d
        self.assertEqual(ke.main(["plan", "--kline", str(d / "kline.json"), "--models", models, "--anchors", "6",
                                  "--out", str(d / "plan.json")]), 0)
        plan = json.loads((d / "plan.json").read_text())
        parts = []
        for job in plan["matrix"]:
            if job["name"] in drop:
                continue
            f = d / "parts" / f"{job['name']}.json"
            self.assertEqual(ke.main(["predict", "--kline", str(d / "kline.json"), "--plan", str(d / "plan.json"),
                                      "--model", job["model"], "--anchors", job["anchors"], "--synthetic",
                                      "--out", str(f)]), 0)
            parts.append(str(f))
        self.assertEqual(ke.main(["merge", *parts, "--plan", str(d / "plan.json"), "--kline", str(d / "kline.json"),
                                  "--out", str(d / "out")]), 0)
        return plan, json.loads((d / "out" / "kronos_eval.json").read_text())

    def test_plan_matrix_split_per_model(self):
        plan, _ = self.run_all()
        names = [j["name"] for j in plan["matrix"]]
        self.assertEqual(plan["n"], 6)
        self.assertEqual([j["anchors"] for j in plan["matrix"] if j["model"] == "mini"], ["0,1,2,3", "4,5"])
        self.assertEqual(len([n for n in names if n.startswith("small")]), 6)
        self.assertEqual(ke.main(["plan", "--kline", str(self.d / "kline.json"), "--models", "huge",
                                  "--out", str(self.d / "p.json")]), 2)

    def test_synthetic_random_walk_is_calibrated_but_has_no_skill(self):
        _, ev = self.run_all(models="mini")
        self.assertTrue(ev["synthetic"])
        r = ev["results"]["mini"]["tw"]
        self.assertEqual(r["anchors"], 6)
        self.assertEqual(r["n"], 12 * 6)
        self.assertLess(abs(r["cover"] - r["ideal"]), 0.12)     # 隨機漫步的路徑與實際同分布 → 涵蓋率接近理想
        self.assertLess(abs(r["ic"]["mean"]), 0.2)
        self.assertFalse(ev["verdict"]["mini"]["tw"]["phase2"])
        self.assertIn("us", ev["results"]["mini"])
        md = (self.d / "out" / "summary.md").read_text()
        self.assertIn("測試結果", md)
        self.assertIn("Kronos-mini", md)
        rows = json.loads((self.d / "out" / "kronos_rows.json").read_text())
        self.assertEqual(rows["cols"][:3], ["model", "code", "market"])

    def test_missing_jobs_reported(self):
        _, ev = self.run_all(drop=("small-03",))
        self.assertEqual(ev["missing"], [{"model": "small", "k": 3}])
        self.assertEqual(ev["results"]["small"]["tw"]["anchors"], 5)

    def test_attach_rules(self):
        _, ev = self.run_all(models="mini")
        site = self.d / "site"
        site.mkdir()
        meta = {"schema": 1, "generatedAt": "x", "bytes": {"meta.json": 1}}
        (site / "meta.json").write_text(json.dumps(meta))
        src = self.d / "out"
        # 合成結果不放上正式網站
        self.assertEqual(ke.main(["attach", "--src", str(src), "--out", str(site)]), 0)
        self.assertFalse((site / ke.EVAL_FILE).exists())
        self.assertNotIn("kronos", json.loads((site / "meta.json").read_text()))
        # --allow-test（預覽 / 測試）→ 放上並登記
        self.assertEqual(ke.main(["attach", "--src", str(src), "--out", str(site), "--allow-test"]), 0)
        m = json.loads((site / "meta.json").read_text())
        self.assertEqual(m["bytes"][ke.EVAL_FILE], (site / ke.EVAL_FILE).stat().st_size)
        self.assertEqual(m["kronos"]["generatedAt"], ev["generatedAt"])
        self.assertTrue(m["kronos"]["test"])
        # 網站上已有較新的 → 不被舊快取覆蓋
        newer = {**ev, "generatedAt": "2099-01-01T00:00:00+08:00", "synthetic": False}
        (site / ke.EVAL_FILE).write_text(json.dumps(newer))
        self.assertEqual(ke.main(["attach", "--src", str(src), "--out", str(site)]), 0)
        self.assertEqual(json.loads((site / ke.EVAL_FILE).read_text())["generatedAt"], newer["generatedAt"])
        self.assertFalse(json.loads((site / "meta.json").read_text())["kronos"]["test"])
        # 沒有快取（--src 不存在）也要保留網站上的結果（meta 每次重寫，需要重新登記）
        (site / "meta.json").write_text(json.dumps(meta))
        self.assertEqual(ke.main(["attach", "--src", str(self.d / "nope"), "--out", str(site)]), 0)
        self.assertIn(ke.EVAL_FILE, json.loads((site / "meta.json").read_text())["bytes"])
        # 損壞的檔案 → 移除，不登記
        (site / ke.EVAL_FILE).write_text("{bad")
        (site / "meta.json").write_text(json.dumps(meta))
        self.assertEqual(ke.main(["attach", "--src", str(self.d / "nope"), "--out", str(site)]), 0)
        self.assertFalse((site / ke.EVAL_FILE).exists())

    def test_demo_command(self):
        self.assertEqual(ke.main(["demo", "--kline", str(self.d / "kline.json"), "--anchors", "3",
                                  "--out", str(self.d / "demo")]), 0)
        ev = json.loads((self.d / "demo" / "kronos_eval.json").read_text())
        self.assertEqual(sorted(ev["results"]), ["mini", "small"])


class Restore(unittest.TestCase):
    def test_restore_writes_meta_for_export(self):
        """restore 取回的資料要能直接給 export_kline.mjs 用（需要 meta.json）"""
        import fetch_data as fd
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cache = d / "cache"
            (cache / "stock").mkdir(parents=True)
            (cache / "stock" / "2330.json").write_text("{}")
            (cache / "datasets.json").write_text("{}")
            meta = {"schema": 1, "generatedAt": "2026-12-20T19:30:00+08:00", "watchlist": ["2330"],
                    "bytes": {"stock/2330.json": 2}}
            (cache / "meta.json").write_text(json.dumps(meta))
            old = fd.RESTORE_WAITS
            fd.RESTORE_WAITS = (0,)
            try:
                rc = ke.main(["restore", "--site-url", "http://127.0.0.1:9/", "--out", str(d / "site"),
                              "--fallback-dir", str(cache)])
            finally:
                fd.RESTORE_WAITS = old
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads((d / "site" / "meta.json").read_text())["watchlist"], ["2330"])
            self.assertTrue((d / "site" / "stock" / "2330.json").exists())


class Workflow(unittest.TestCase):
    def test_pinned_versions_match_workflow(self):
        wf = (ROOT / ".github/workflows/kronos-eval.yml").read_text()
        self.assertIn(f"ref: {ke.KRONOS_COMMIT}", wf)
        self.assertRegex(ke.MODELS["small"]["revision"], r"^[0-9a-f]{40}$")
        self.assertRegex(ke.MODELS["small"]["tokenizerRevision"], r"^[0-9a-f]{40}$")

    def test_inputs_not_interpolated_into_scripts(self):
        """workflow_dispatch 的輸入只經環境變數傳進 shell（避免指令注入）"""
        wf = (ROOT / ".github/workflows/kronos-eval.yml").read_text()
        runs = re.findall(r"run: \|\n((?:\s{10,}.*\n)+)|run: (.*)", wf)
        for block, line in runs:
            self.assertNotIn("${{ inputs.", block + line)
            self.assertNotIn("${{ matrix.", block + line)

    def test_deploy_attaches_report(self):
        wf = (ROOT / ".github/workflows/deploy.yml").read_text()
        self.assertIn("kronos_eval.py attach --src .kronos --out _site/data", wf)
        self.assertLess(wf.index("kronos_eval.py attach"), wf.index("Save data for next run"))
        self.assertIn("restore-keys: kronos-eval-", wf)


@unittest.skipUnless(os.environ.get("KRONOS_DIR"), "需要 KRONOS_DIR（Kronos 原始碼）與 torch")
class RealModel(unittest.TestCase):
    def test_random_weight_inference(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            k = fake_kline(n_tw=3, n_us=0, days=480)
            (d / "kline.json").write_text(json.dumps(k))
            ke.main(["plan", "--kline", str(d / "kline.json"), "--models", "mini", "--anchors", "1", "--paths", "2",
                     "--out", str(d / "plan.json")])
            self.assertEqual(ke.main(["predict", "--kline", str(d / "kline.json"), "--plan", str(d / "plan.json"),
                                      "--model", "mini", "--anchors", "0", "--random-weights",
                                      "--kronos-dir", os.environ["KRONOS_DIR"], "--out", str(d / "p.json")]), 0)
            p = json.loads((d / "p.json").read_text())
            self.assertEqual(len(p["rows"]), 3)
            self.assertTrue(p["info"]["random"])
            row = dict(zip(p["cols"], p["rows"][0]))
            self.assertGreaterEqual(row["lo"], 0.9 ** 20 - 1 - 1e-6)    # 台股 ±10% 限制
            self.assertLessEqual(row["lo"], row["hi"])


if __name__ == "__main__":
    unittest.main()
