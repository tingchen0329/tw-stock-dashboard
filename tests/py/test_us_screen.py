"""美股選股（scripts/us_screen.py）：季別、第四季推算、指標計算"""
from __future__ import annotations

import datetime as dt
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_data as fd
import us_screen as us


class UsScreen(unittest.TestCase):
    def test_quarters_back_starts_at_last_completed_quarter(self):
        self.assertEqual(us.quarters_back(dt.date(2026, 11, 3), 3), [(2026, 3), (2026, 2), (2026, 1)])
        self.assertEqual(us.quarters_back(dt.date(2026, 2, 1), 2), [(2025, 4), (2025, 3)])

    def test_universe_symbols_use_dash(self):
        u = us.load_universe("Symbol,Security,GICS Sector,CIK\nBRK.B,Berkshire,Financials,1067983\n")
        self.assertEqual(u, {"BRK-B": {"name": "Berkshire", "sector": "Financials", "cik": 1067983}})

    def test_q4_derived_from_annual(self):
        qs = us.quarters_back(dt.date(2026, 2, 1), 5)        # 2025Q4..2024Q4
        q = us.build_quarterly({"CY2025Q1": {1: 10}, "CY2025Q2": {1: 20}, "CY2025Q3": {1: 30}, "CY2025": {1: 100}}, qs)
        self.assertEqual(q[1][(2025, 4)], 40)

    def test_metrics_yoy_ttm_and_roe(self):
        qs = us.quarters_back(dt.date(2026, 10, 1), 9)       # 2026Q3..2024Q3
        rev = {k: 100.0 for k in qs}
        rev[qs[0]] = 120.0                                    # 最新一季 +20%
        eps = {k: 1.0 for k in qs}
        ni = {k: 10.0 for k in qs}
        m = us.metrics({"rev": rev, "ni": ni, "eps": eps}, qs, equity=200.0)
        self.assertEqual(m["period"], "2026Q3")
        self.assertEqual(m["revYoY"], 20.0)
        self.assertEqual(m["epsTTM"], 4.0)
        self.assertEqual(m["roe"], 20.0)                      # 近四季淨利 40 ÷ 權益 200
        self.assertAlmostEqual(m["netMargin"], 8.33, places=2)

    def test_missing_quarter_gives_none_not_zero(self):
        qs = us.quarters_back(dt.date(2026, 10, 1), 9)
        m = us.metrics({"rev": {qs[0]: 100.0}, "eps": {qs[0]: 1.0}, "ni": {}}, qs, None)
        self.assertIsNone(m["revYoY"])
        self.assertIsNone(m["epsTTM"])
        self.assertIsNone(m["roe"])

    def test_keeps_previous_when_most_sources_fail(self):
        """Yahoo 限流或 SEC 失敗、大多沒抓到 → 有上一份時不更新；第一次建立（沒有上一份）才照樣輸出"""
        with tempfile.TemporaryDirectory() as d:
            subprocess.run([sys.executable, str(ROOT / "tests/fixtures/make_fixtures.py"), d], check=True, capture_output=True)
            base = fd.FixtureTransport(Path(d))

            def run(broken, have_prev):
                class Tx:
                    def get_text(_, url, kind="public"):
                        return base.get_text(url, kind)

                    def get_json(_, url, params=None, kind="public"):
                        if broken and broken in url:
                            raise RuntimeError("HTTP Error 429")
                        return base.get_json(url, params, kind)
                r = fd.SourceReport()
                return us.build_us_screen(Tx(), r, dt.date(2026, 10, 19), ["NVDA"], have_prev=have_prev), r
            ok, _ = run("", True)
            self.assertGreater(len(ok["rows"]), 0)
            for broken in ("yahoo", "data.sec.gov"):
                sc, r = run(broken, True)
                self.assertIsNone(sc, broken)
                self.assertIn("沿用上一份", r.items["us_screen_prices"]["note"])
            self.assertIsNotNone(run("yahoo", False)[0])


if __name__ == "__main__":
    unittest.main()
