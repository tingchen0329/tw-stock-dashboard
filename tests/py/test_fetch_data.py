"""
fetch_data.py 單元測試（只用標準函式庫 unittest，不需安裝套件）
執行：python -m unittest discover -s tests/py -v
"""
from __future__ import annotations

import contextlib
import datetime as dt
import functools
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_data as fd

fd.RESTORE_WAITS = (0, 0)          # 測試不等退避（正式 0, 3, 10, 30 秒）
import us_data

WATCH = str(ROOT / "tests/fixtures/watchlist.json")
US_WATCH = str(ROOT / "tests/fixtures/us_watchlist.csv")   # 測試用清單（正式清單 config/watchlist.csv 沒有 fixture）

T86_FIELDS = ["證券代號", "證券名稱", "外陸資買進股數(不含外資自營商)", "外陸資賣出股數(不含外資自營商)",
              "外陸資買賣超股數(不含外資自營商)", "外資自營商買進股數", "外資自營商賣出股數", "外資自營商買賣超股數",
              "投信買進股數", "投信賣出股數", "投信買賣超股數", "自營商買賣超股數", "自營商買進股數(自行買賣)",
              "自營商賣出股數(自行買賣)", "自營商買賣超股數(自行買賣)", "自營商買進股數(避險)",
              "自營商賣出股數(避險)", "自營商買賣超股數(避險)", "三大法人買賣超股數"]


def make_fixtures(tmp: Path, *extra: str) -> Path:
    fx = tmp / "fx"
    subprocess.run([sys.executable, str(ROOT / "tests/fixtures/make_fixtures.py"), str(fx), *extra],
                   check=True, capture_output=True)
    return fx


def fixture_tx_with(tmp: Path, override: dict):
    """fixture 傳輸，但網址含指定字串時改回傳 override 的內容"""
    base = fd.FixtureTransport(make_fixtures(tmp))

    class Tx:
        def get_json(self, url, params=None, kind="public"):
            hit = next((v for k, v in override.items() if k in url), None)
            return hit if hit is not None else base.get_json(url, params, kind)

        def get_text(self, url, kind="public"):
            return base.get_text(url, kind)
    return Tx()


class Parsing(unittest.TestCase):
    def test_to_num_handles_exchange_formats(self):
        self.assertEqual(fd.to_num("1,234.50"), 1234.5)
        self.assertEqual(fd.to_num("+5.00"), 5.0)
        self.assertEqual(fd.to_num("-3"), -3.0)
        self.assertEqual(fd.to_num("X0.00"), 0.0)
        for blank in ("", "--", "---", None, "N/A"):
            self.assertIsNone(fd.to_num(blank))

    def test_roc_to_iso(self):
        self.assertEqual(fd.roc_to_iso("1151019"), "2026-10-19")
        self.assertEqual(fd.roc_to_iso("115/10/19"), "2026-10-19")
        self.assertEqual(fd.roc_to_iso("20261019"), "2026-10-19")
        self.assertEqual(fd.roc_to_iso("2026-10-19"), "2026-10-19")
        self.assertIsNone(fd.roc_to_iso(""))

    def test_t86_dealer_column_is_not_foreign_dealer(self):
        # 外資自營商 = 700、自營商合計 = 50：舊式「包含」比對會把 700 當成自營商
        row = ["2330", "台積電", "0", "0", "1,000", "0", "0", "700", "0", "0", "-200",
               "50", "0", "0", "0", "0", "0", "0", "1,550"]
        out = fd.parse_t86({"stat": "OK", "fields": T86_FIELDS, "data": [row]})
        self.assertEqual(out["2330"], {"foreign": 1700.0, "trust": -200.0, "dealer": 50.0, "inst": 1550.0})

    def test_t86_not_ok_returns_empty(self):
        self.assertEqual(fd.parse_t86({"stat": "很抱歉，沒有符合條件的資料!"}), {})

    def test_twse_valuation_loss_company_pe_is_none(self):
        out = fd.parse_twse_valuation([{"Code": "2409", "PEratio": "", "PBratio": "0.85", "DividendYield": "0.00"}])
        self.assertIsNone(out["2409"]["pe"])
        self.assertEqual(out["2409"]["pb"], 0.85)

    def test_tpex_inst_keyword_heuristics(self):
        rows = [{"SecuritiesCompanyCode": "5289",
                 "ForeignInvestorsIncludeMainlandAreaInvestors-Difference": "1000",
                 "ForeignDealers-Difference": "999",
                 "SecuritiesInvestmentTrustCompanies-Difference": "-20",
                 "Dealers-Difference": "5", "TotalDifference": "985"}]
        self.assertEqual(fd.parse_tpex_inst(rows)["5289"],
                         {"foreign": 1000.0, "trust": -20.0, "dealer": 5.0, "inst": 985.0})

    def test_stock_list_market_follows_official_quotes_and_skips_indexes(self):
        info = [{"stock_id": "7610", "stock_name": "聯友金屬", "type": "emerging", "industry_category": "綠能環保"},
                {"stock_id": "Electronic", "stock_name": "電子類指數", "type": "twse", "industry_category": "Index"},
                {"stock_id": "00679B", "stock_name": "元大美債20年", "type": "twse", "industry_category": "ETF"}]
        rows = fd.build_stock_list(info, {"7610": {"name": "聯友金屬-創"}}, {})
        self.assertEqual(rows, [["00679B", "元大美債20年", "twse", "ETF"], ["7610", "聯友金屬", "twse", "綠能環保"]])

    def test_stock_list_dedup_and_fallback_names(self):
        info = [{"stock_id": "2330", "stock_name": "台積電", "type": "twse", "industry_category": "半導體業"},
                {"stock_id": "2330", "stock_name": "台積電", "type": "twse", "industry_category": "電子工業"},
                {"stock_id": "0000", "stock_name": "", "type": "twse", "industry_category": ""}]
        rows = fd.build_stock_list(info, {"2317": {"name": "鴻海"}}, {"5289": {"name": "宜鼎"}})
        self.assertEqual(rows, [["2317", "鴻海", "twse", ""], ["2330", "台積電", "twse", "半導體業"],
                                ["5289", "宜鼎", "tpex", ""]])

    def test_keep_row_filters_unneeded_accounts(self):
        spec = fd.load_spec()["income"]
        self.assertTrue(fd.keep_row({"type": "EPS", "origin_name": ""}, spec))
        self.assertTrue(fd.keep_row({"type": "Whatever", "origin_name": "基本每股盈餘（元）"}, spec))
        self.assertFalse(fd.keep_row({"type": "Revenue_per", "origin_name": "營業收入"}, spec))
        self.assertFalse(fd.keep_row({"type": "CostOfGoodsSold", "origin_name": "營業成本合計"}, spec))

    @staticmethod
    def _yahoo(closes, price=110):
        day = 86400
        t0 = 1760500000                     # 任意基準時間
        ts = [t0 + i * day for i in range(len(closes))]
        return {"chart": {"result": [{"meta": {"regularMarketPrice": price, "regularMarketTime": ts[-1],
                                               "chartPreviousClose": 50},
                                      "timestamp": ts, "indicators": {"quote": [{"close": closes}]}}]}}

    def test_yahoo_prev_close_after_session(self):
        # 收盤後：今天有 close → 昨收是倒數第二點（不是 chartPreviousClose=50，那是區間起點）
        r = fd.parse_yahoo_chart(self._yahoo([90, 100, 110]))
        self.assertEqual((r["prev"], r["change"]), (100, 10))

    def test_yahoo_prev_close_intraday_null_today(self):
        # 盤中：今天 close 還是 null → 最後有效點 (100) 就是昨收
        r = fd.parse_yahoo_chart(self._yahoo([90, 100, None], price=105))
        self.assertEqual((r["prev"], r["change"]), (100, 5))


class NightFutures(unittest.TestCase):
    NOW = dt.datetime(2026, 10, 23, 22, 5, tzinfo=fd.TPE)

    def q(self, *rows):
        return {"RtData": {"QuoteList": list(rows)}}

    def test_picks_most_traded_single_month_and_skips_spreads_and_spot(self):
        r = fd.parse_taifex_quotes(self.q(
            {"SymbolID": "TXF-S", "CLastPrice": "27000", "CRefPrice": "26900", "CTotalVolume": "0"},
            {"SymbolID": "TXFK6-M", "DispCName": "臺指期116", "CLastPrice": "27050", "CRefPrice": "27120",
             "CTotalVolume": "41235", "CTime": "215803"},
            {"SymbolID": "TXFL6-M", "DispCName": "臺指期126", "CLastPrice": "27010", "CRefPrice": "27080",
             "CTotalVolume": "512", "CTime": "215801"},
            {"SymbolID": "TXFK6/L6-M", "DispCName": "臺指期116/126", "CLastPrice": "40", "CRefPrice": "40",
             "CTotalVolume": "99999"}), self.NOW)
        self.assertEqual((r["contract"], r["value"], r["change"]), ("臺指期116", 27050.0, -70.0))
        self.assertEqual(r["changePct"], round(-70 / 27120 * 100, 2))
        self.assertEqual(r["time"], "2026-10-23T21:58+08:00")

    def test_time_after_midnight_belongs_to_previous_day_when_needed(self):
        just_after = dt.datetime(2026, 10, 24, 0, 3, tzinfo=fd.TPE)
        r = fd.parse_taifex_quotes(self.q({"SymbolID": "TXFK6-M", "CLastPrice": "1", "CRefPrice": "1",
                                           "CTime": "235958"}), just_after)
        self.assertEqual(r["time"], "2026-10-23T23:59+08:00")

    def test_empty_or_changed_format_returns_none(self):
        self.assertIsNone(fd.parse_taifex_quotes({"RtData": {"QuoteList": []}}, self.NOW))
        self.assertIsNone(fd.parse_taifex_quotes({"unexpected": True}, self.NOW))
        self.assertIsNone(fd.parse_taifex_quotes(self.q({"SymbolID": "TXFK6-M", "CLastPrice": "", "CRefPrice": "27120"}), self.NOW))


class Security(unittest.TestCase):
    def test_token_goes_in_header_never_in_url(self):
        seen = {}

        class Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_urlopen(req, timeout):
            seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
            return Resp(b'{"status":200,"data":[]}')

        tx = fd.HttpTransport("SECRET-TOKEN-123")
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            fd.finmind(tx, "TaiwanStockPrice", "2330", "2026-01-01")
        self.assertNotIn("SECRET-TOKEN-123", seen["url"])
        self.assertEqual(seen["auth"], "Bearer SECRET-TOKEN-123")

    def test_http_402_stops_with_quota_exceeded(self):
        def boom(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 402, "Payment Required", {}, None)
        tx = fd.HttpTransport(None)
        with mock.patch("urllib.request.urlopen", boom), self.assertRaises(fd.QuotaExceeded):
            fd.finmind(tx, "TaiwanStockPrice", "2330")

    def test_truncated_response_is_retried(self):
        import http.client
        calls = {"n": 0}

        class Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def flaky(req, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise http.client.IncompleteRead(b"partial", 100)
            return Resp(b'[{"Code":"2330"}]')
        tx = fd.HttpTransport(None)
        with mock.patch("urllib.request.urlopen", flaky), mock.patch("time.sleep"):
            self.assertEqual(tx.get_json("https://example.test/x"), [{"Code": "2330"}])
        self.assertEqual(calls["n"], 2)

    def test_error_message_does_not_leak_token(self):
        def fail(req, timeout):
            raise urllib.error.URLError("down")
        tx = fd.HttpTransport("SECRET-TOKEN-123")
        with mock.patch("urllib.request.urlopen", fail), mock.patch("time.sleep"):
            with self.assertRaises(RuntimeError) as cm:
                fd.finmind(tx, "TaiwanStockPrice", "2330")
        self.assertNotIn("SECRET-TOKEN-123", str(cm.exception))

    def test_output_containing_token_aborts_publish(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "data"
            out.mkdir()
            (out / "x.json").write_text('{"leak":"SECRET-TOKEN-123"}')
            with self.assertRaises(SystemExit):
                fd.assert_no_secret(out, "SECRET-TOKEN-123")
            self.assertFalse(out.exists(), "整個輸出應被刪除，部署不會發生")


class Valuation(unittest.TestCase):
    def test_zero_pe_from_loss_making_company_is_missing(self):
        rows = [{"Date": "1151022", "Code": "1101", "Name": "台泥", "PEratio": "0.00", "DividendYield": "3.58", "PBratio": "0.85"},
                {"Date": "1151022", "Code": "2330", "Name": "台積電", "PEratio": "27.65", "DividendYield": "1.2", "PBratio": "0"}]
        v = fd.parse_twse_valuation(rows)
        self.assertIsNone(v["1101"]["pe"])
        self.assertEqual(v["1101"]["yield"], 3.58)          # 殖利率 0 有意義（沒配息），只處理 PE / PB
        self.assertEqual(v["2330"]["pe"], 27.65)
        self.assertIsNone(v["2330"]["pb"])


class SmartMode(unittest.TestCase):
    """smart：依時間與上次完整更新決定模式（外部排程重複或延遲觸發都不浪費額度）"""
    PREV = {"fullAt": "2026-10-29T19:45:00+08:00",
            "market": {"holidays": [{"date": "2026-10-26", "name": "補假"}], "closures": ["2026-10-23"]}}

    def mode(self, when: str, prev: dict | None = None) -> str:
        return fd.decide_mode(dt.datetime.fromisoformat(when + "+08:00"), prev or self.PREV)

    def test_trading_day_schedule(self):
        self.assertEqual(self.mode("2026-10-30T10:40"), "auto")      # 盤中
        self.assertEqual(self.mode("2026-10-30T14:40"), "auto")      # 收盤後官方收盤價
        self.assertEqual(self.mode("2026-10-30T16:40"), "full")      # 法人公布後
        self.assertEqual(self.mode("2026-10-30T19:40"), "full")      # 晚間再一次
        done = {**self.PREV, "fullAt": "2026-10-30T19:42:00+08:00"}
        self.assertEqual(self.mode("2026-10-30T21:40", done), "macro")
        self.assertEqual(self.mode("2026-10-31T02:40", done), "macro")
        self.assertEqual(self.mode("2026-10-30T21:40"), "full")      # 今天還沒完整更新過 → 補做

    def test_repeated_or_late_trigger_does_not_refetch(self):
        prev = {**self.PREV, "fullAt": "2026-10-30T16:41:00+08:00"}
        self.assertEqual(self.mode("2026-10-30T17:10", prev), "auto")     # 16:40 已完整更新
        prev = {**self.PREV, "fullAt": "2026-10-30T19:41:00+08:00"}
        self.assertEqual(self.mode("2026-10-30T23:13", prev), "macro")    # 延遲的排程：不再重抓

    def test_holidays_and_weekend_skip_full(self):
        prev = {**self.PREV, "fullAt": "2026-10-22T19:45:00+08:00"}
        self.assertEqual(self.mode("2026-10-23T16:40", prev), "auto")     # 颱風停市日
        self.assertEqual(self.mode("2026-10-24T16:40", prev), "auto")     # 週六
        self.assertEqual(self.mode("2026-10-26T19:40", prev), "full")     # 超過 3 天 → 補做一次

    def test_missing_full_at_means_full(self):
        self.assertEqual(self.mode("2026-10-30T10:40", {"market": {}}), "full")


class Screener(unittest.TestCase):
    def test_parse_revenue_roc_month(self):
        r = fd.parse_revenue([{"資料年月": "11509", "公司代號": "2330", "營業收入-去年同月增減(%)": "31.4",
                               "營業收入-上月比較增減(%)": "-2.1", "累計營業收入-前期比較增減(%)": "36.2"},
                              {"資料年月": "", "公司代號": "9999"}])
        self.assertEqual(r, {"2330": {"ym": "2026-09", "yoy": 31.4, "mom": -2.1, "cumYoy": 36.2}})

    def test_parse_income_margins_and_financials(self):
        r = fd.parse_income([
            {"年度": "115", "季別": "3", "公司代號": "2330", "營業收入": "1000", "營業毛利（毛損）淨額": "590",
             "營業利益（損失）": "490", "基本每股盈餘（元）": "45.2"},
            {"年度": "115", "季別": "3", "公司代號": "2881", "收益合計": "500", "基本每股盈餘（元）": "8.1"}])
        self.assertEqual(r["2330"], {"period": "2026Q3", "eps": 45.2, "gm": 59.0, "om": 49.0})
        self.assertEqual(r["2881"], {"period": "2026Q3", "eps": 8.1, "gm": None, "om": None})

    def test_companies_not_yet_reporting_keep_previous_quarter(self):
        with tempfile.TemporaryDirectory() as d:
            prev = Path(d) / "screen.json"
            prev.write_text(json.dumps({"cols": fd.SCREEN_COLS, "rows": [
                ["1101", "台泥", "twse", "水泥", 0, 0, 0, 0, 0, 0, 0, "2026-09", 1.0, 2.0, 3.0, "2026Q2", 0.9, 20.0, 8.0, 0, 0]]}))
            col = {c: i for i, c in enumerate(fd.MARKET_COLS)}
            m1101 = [None] * len(fd.MARKET_COLS); m2330 = [None] * len(fd.MARKET_COLS)
            for m in (m1101, m2330):
                m[col["close"]], m[col["change"]], m[col["pe"]], m[col["pb"]] = 30.0, 0.5, 15.0, 1.5
            def fake(url, params=None, kind="public"):
                if "t187ap06_L_ci" in url:            # 新一季只有 2330 公布
                    return [{"年度": "115", "季別": "3", "公司代號": "2330", "營業收入": "100", "基本每股盈餘（元）": "50"}]
                return []
            tx = mock.Mock(); tx.get_json.side_effect = fake
            sc = fd.build_screen(tx, fd.SourceReport(), {"1101": m1101, "2330": m2330},
                                 [["1101", "台泥", "twse", "水泥"], ["2330", "台積電", "twse", "半導體業"]], {}, prev)
            rows = {r[0]: dict(zip(sc["cols"], r)) for r in sc["rows"]}
            self.assertEqual((rows["2330"]["epsPeriod"], rows["2330"]["eps"]), ("2026Q3", 50.0))
            self.assertEqual((rows["1101"]["epsPeriod"], rows["1101"]["eps"]), ("2026Q2", 0.9))   # 沿用上一季
            self.assertEqual(sc["asOf"]["income"], "2026Q2～2026Q3")

    def test_unknown_fields_are_reported(self):
        tx = mock.Mock()
        tx.get_json.return_value = [{"Foo": "1", "Bar": "2"}]
        rep = fd.SourceReport()
        self.assertEqual(fd._fetch_parts(tx, rep, "x", ["u"], fd.parse_revenue), {})
        self.assertFalse(rep.items["x"]["ok"])
        self.assertIn("欄位不符", rep.items["x"]["note"])


class USData(unittest.TestCase):
    def test_q4_derived_from_annual_and_frames_aligned(self):
        g = {"Revenues": {"units": {"USD": [
                {"frame": "CY2025Q1", "val": 10}, {"frame": "CY2025Q2", "val": 20}, {"frame": "CY2025Q3", "val": 30},
                {"frame": "CY2025", "val": 100}, {"val": 999}]}},
             "EarningsPerShareDiluted": {"units": {"USD/shares": [{"frame": "CY2025Q3", "val": 1.5}]}},
             "Assets": {"units": {"USD": [{"frame": "CY2025Q3I", "val": 500}]}},
             "StockholdersEquity": {"units": {"USD": [{"frame": "CY2025Q3I", "val": 300}]}}}
        fin = us_data.parse_companyfacts({"facts": {"us-gaap": g, "dei": {"EntityCommonStockSharesOutstanding": {
            "units": {"shares": [{"end": "2025-01-01", "val": 1}, {"end": "2025-10-20", "val": 7}]}}}}})
        inc = {(r[0], r[1]): r[2] for r in fin["income"]["rows"]}
        self.assertEqual(inc[("2025-12-31", "Revenue")], 40)                  # 100 − 10 − 20 − 30
        self.assertEqual(inc[("2025-09-30", "EPS")], 1.5)
        bal = {(r[0], r[1]): r[2] for r in fin["balance"]["rows"]}
        self.assertEqual(bal[("2025-09-30", "Liabilities")], 200)             # 總資產 − 權益
        self.assertEqual(fin["shares"], 7)

    def test_sec_ticker_list_with_wrong_type_does_not_crash(self):
        """SEC 代號表回傳的不是物件（例如錯誤頁）→ 沒有財報，但股價照常更新、流程不中斷"""
        with tempfile.TemporaryDirectory() as d:
            fx = fixture_tx_with(Path(d), {"company_tickers": ["oops"]})
            r = fd.SourceReport()
            out = Path(d) / "out"
            us_data.fetch_us(fx, r, out, ["NVDA"], True, fd.write_json, "2026-10-19T17:00:00+08:00")
            self.assertTrue((out / "us" / "stock" / "NVDA.json").exists())
            self.assertFalse(r.items["sec_tickers"]["ok"])

    def test_us_watchlist_csv(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "us.csv"
            f.write_text("Symbol,Name\nnvda,NVIDIA\nBRK.B,Berkshire\nNVDA,dup\n2330,台股不收\n", "utf-8")
            self.assertEqual(us_data.load_us_watchlist(f), ["NVDA", "BRK-B"])
            # Yahoo Finance 投資組合匯出：多餘欄位、同檔多列、指數 / 外國掛牌略過
            f.write_text("Symbol,Current Price,Date,Time,Change,Open,High,Low,Volume,Trade Date,Purchase Price,Quantity\n"
                         "AAPL,270.1,2026/11/02,16:00 EST,1.2,,,,,,250,10\n"
                         "AAPL,270.1,2026/11/02,16:00 EST,1.2,,,,,,200,5\n"
                         "^GSPC,6800,,,,,,,,,,\n2330.TW,1500,,,,,,,,,,\nBRK-B,500,,,,,,,,,,\nmsft,510,,,,,,,,,,\n", "utf-8")
            self.assertEqual(us_data.load_us_watchlist(f), ["AAPL", "BRK-B", "MSFT"])
        self.assertGreater(len(us_data.load_us_watchlist(ROOT / "config/us_watchlist.csv")), 0)


class Watchlist(unittest.TestCase):
    def load(self, text: str, suffix: str = ".csv") -> list[str]:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / f"w{suffix}"
            f.write_text(text, "utf-8-sig" if suffix == ".csv" else "utf-8")
            return fd.load_watchlist(f)

    def test_csv_from_user_keeps_order_and_reads_code_column(self):
        csv_text = ("項次,股票代號,股票名稱,完整代號 (Yahoo),市場/類別\n"
                    "1,2327,國巨*,2327.TW,上市\n2,5347,世界,5347.TWO,上櫃\n3,00919,群益台灣精選高息,00919.TW,ETF\n"
                    "4,2327,國巨*,2327.TW,上市\n1500,abc,不是代號,,\n")
        self.assertEqual(self.load(csv_text), ["2327", "5347", "00919"])     # 去重、略過無效列、項次不會被當成代號

    def test_yahoo_finance_export_symbols(self):
        csv_text = "Symbol,Current Price,Date\n2330.TW,1000,2026/10/22\n6488.two,500,2026/10/22\n00679b.TW,30,\n"
        self.assertEqual(self.load(csv_text), ["2330", "6488", "00679B"])

    def test_csv_without_header_and_json(self):
        self.assertEqual(self.load("2330\n2454.TW\n"), ["2330", "2454"])
        self.assertEqual(self.load('{"stocks": ["2330", "0050"]}', ".json"), ["2330", "0050"])

    def test_repo_watchlist_is_valid(self):
        codes = fd.load_watchlist(ROOT / "config/watchlist.csv")
        self.assertGreater(len(codes), 0)
        etf = [c for c in codes if fd.is_etf(c)]
        # 每次完整更新的 FinMind 請求數（個股 8、ETF 4，另加清單與總經約 5）要留在免費額度 600 次/小時以內
        self.assertLess((len(codes) - len(etf)) * 8 + len(etf) * 4 + 5, 600)

    def test_etf_skips_per_revenue_and_financials(self):
        tx = fd.FixtureTransport(make_fixtures(Path(tempfile.mkdtemp())))
        d = fd.fetch_stock_detail(tx, "0050", fd.load_spec(), dt.date(2026, 10, 19))
        self.assertEqual(sorted(d["tables"]), ["holding", "inst", "margin", "price"])
        self.assertEqual(d["errors"], {})
        self.assertEqual(tx.finmind_requests, 4)


class MarketCalendar(unittest.TestCase):
    """休市日與臨時休市判斷（以 2026-10 薔琵颱風為例：10/23 五 停市、10/26 一 補假、10/27 二 開盤）"""
    HOL = [{"date": "2026-10-26", "name": "臺灣光復暨金門古寧頭大捷紀念日"}]

    @staticmethod
    def at(day: str, hm: str) -> tuple[dt.date, dt.datetime]:
        d = dt.date.fromisoformat(day)
        return d, dt.datetime.combine(d, dt.time.fromisoformat(hm), tzinfo=fd.TPE)

    def test_year_end_keeps_remaining_holidays_of_this_year(self):
        """年底證交所把預設年度換成明年：今年剩下的休市日（12/25）不能消失"""
        y26, y27 = [["2026-12-25", "行憲紀念日", ""]], [["2027-01-01", "開國紀念日", ""], ["2027-01-04", "國曆新年開始交易日", ""]]
        openapi = [{"Name": "開國紀念日", "Date": "1160101", "Description": ""}]        # OpenAPI 只剩明年

        class Tx:
            def __init__(self, site=True, api=True):
                self.site, self.api = site, api

            def get_json(self, url, params=None, kind="public"):
                if "openapi" in url:
                    if not self.api:
                        raise RuntimeError("HTTP 502")
                    return openapi
                if not self.site:
                    raise RuntimeError("HTTP 502")
                return {"stat": "OK", "data": {"20260101": y26, "20270101": y27}[params["date"]]}

        def days(tx, today, prev=()):
            return [h["date"] for h in fd.fetch_holidays(tx, today, list(prev))]
        eve = dt.date(2026, 12, 24)
        self.assertEqual(days(Tx(), eve), ["2026-12-25", "2027-01-01"])
        prev = [{"date": "2026-12-25", "name": "行憲紀念日"}]
        self.assertEqual(days(Tx(site=False), eve, prev), ["2026-12-25", "2027-01-01"])            # 今年沿用上一份、明年用 OpenAPI
        self.assertEqual(days(Tx(site=False, api=False), eve, prev), ["2026-12-25"])
        r = fd.SourceReport()
        mk = fd.market_block(Tx(site=False, api=False), r, eve, dt.datetime(2026, 12, 24, 22), None, [])
        self.assertEqual((mk["holidays"], mk["holidaysOk"], r.items["twse_holidays"]["ok"]), ([], False, False))

    def test_parse_holidays_excludes_first_and_last_trading_day_rows(self):
        rows = [{"Name": "國慶日", "Date": "1151009", "Weekday": "五", "Description": "放假"},
                {"Name": "國曆新年開始交易日", "Date": "1160104", "Weekday": "一", "Description": ""},
                {"Name": "農曆春節前最後交易日", "Date": "1160203", "Weekday": "三", "Description": ""},
                {"Name": "", "Date": "1160205", "Weekday": "五", "Description": ""}]
        self.assertEqual(fd.parse_holidays(rows), [{"date": "2026-10-09", "name": "國慶日"}])

    def test_typhoon_day_detected_only_after_1500(self):
        self.assertEqual(fd.detect_closures(*self.at("2026-10-23", "14:00"), "2026-10-22", "2026-10-22", self.HOL), [])
        self.assertEqual(fd.detect_closures(*self.at("2026-10-23", "21:47"), "2026-10-22", "2026-10-22", self.HOL),
                         ["2026-10-23"])

    def test_closure_kept_over_weekend_and_scheduled_holiday_excluded(self):
        self.assertEqual(fd.detect_closures(*self.at("2026-10-24", "02:17"), "2026-10-22", "2026-10-22", self.HOL),
                         ["2026-10-23"])
        self.assertEqual(fd.detect_closures(*self.at("2026-10-27", "10:12"), "2026-10-22", "2026-10-22", self.HOL),
                         ["2026-10-23"])                     # 10/26 是排定休市，10/27 還沒收盤

    def test_no_closure_when_only_one_source_is_stale_or_missing(self):
        self.assertEqual(fd.detect_closures(*self.at("2026-10-23", "21:47"), "2026-10-22", "2026-10-23", []), [])
        self.assertEqual(fd.detect_closures(*self.at("2026-10-23", "21:47"), None, "2026-10-22", []), [])


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.fx = make_fixtures(Path(cls.tmp.name))
        cls.out = Path(cls.tmp.name) / "site" / "data"
        with mock.patch.dict(os.environ, {"FINMIND_TOKEN": "SECRET-TOKEN-123"}):
            cls.rc = fd.main(["--watchlist", WATCH, "--us-watchlist", US_WATCH, "--fixtures", str(cls.fx), "--out", str(cls.out), "--today", "2026-10-19"])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_all_outputs_written(self):
        self.assertEqual(self.rc, 0)
        for name in ("meta.json", "stocks.json", "market.json", "macro.json", "quotes.json", "datasets.json"):
            self.assertTrue((self.out / name).exists(), name)
        watch = json.loads(Path(WATCH).read_text())["stocks"]
        for code in watch:
            self.assertTrue((self.out / "stock" / f"{code}.json").exists(), code)

    def test_macro_has_night_futures_dow_nasdaq_in_order(self):
        items = json.loads((self.out / "macro.json").read_text())["items"]
        keys = [m["key"] for m in items]
        self.assertEqual(keys, ["taiex", "otc", "txf_night", "fut_oi", "pcr", "keep", "margin", "dji", "ixic", "spx", "sox", "vix", "usdtwd", "dxy", "us10y", "gold", "fed"])
        night = items[2]
        self.assertEqual((night["label"], night["value"], night["source"]), ("台指期夜盤", 27050.0, "期交所（臺指期116）"))

    def test_holders_and_credit_outputs(self):
        h = json.loads((self.out / "holders.json").read_text())
        self.assertEqual(h["asOf"], "2026-10-16")                    # 最近的週五
        self.assertEqual(h["cols"], fd.HOLDER_COLS)
        row = h["rows"]["2330"][-1]
        self.assertEqual(row[0], "2026-10-16")
        self.assertTrue(0 < row[1] <= row[2] <= 100)                 # 千張以上 ≤ 400 張以上
        sc = json.loads((self.out / "screen.json").read_text())
        self.assertEqual(sc["cols"][-7:], ["big1000", "big1000Chg", "holdersChgPct", "retail10Chg", "sbl", "sblChg", "listed"])
        x = dict(zip(sc["cols"], next(r for r in sc["rows"] if r[0] == "2330")))
        self.assertEqual(x["big1000"], row[1])
        self.assertIsNone(x["big1000Chg"])                            # 第一週沒有變化
        items = {i["key"]: i for i in json.loads((self.out / "macro.json").read_text())["items"]}
        keep = items["keep"]
        self.assertEqual((keep["unit"], keep["label"]), ("%", "擔保維持率"))
        self.assertAlmostEqual(keep["change"], round(keep["value"] - keep["prev"], 2))
        self.assertGreater(items["margin"]["ratio"], 0)
        hist = json.loads((self.out / "macro_hist.json").read_text())["items"]
        self.assertEqual(len(hist["keep"]["dates"]), 60)
        self.assertNotIn("hist", keep)                                # 歷史只放 macro_hist.json
        meta = json.loads((self.out / "meta.json").read_text())
        for f in ("holders.json", "holders_all.json"):
            self.assertIn(f, meta["bytes"])                           # 下次執行會取回

    def test_corporate_actions_whole_market(self):
        act = json.loads((self.out / "actions.json").read_text())
        # 減資只查日線有異常跳動的追蹤清單個股（全市場查詢會被拒）；1101 不在測試清單 → 不查、也不算失敗
        self.assertNotIn("1101", act["rows"])
        self.assertTrue(json.loads((self.out / "meta.json").read_text())["sources"]["finmind_減資"]["ok"])
        self.assertEqual(act["rows"]["1102"][0][1:], [100.0, 400.0, "變更面額"])
        meta = json.loads((self.out / "meta.json").read_text())
        self.assertTrue(meta["sources"]["finmind_分割"]["ok"])            # 期間內沒有分割不算失敗
        self.assertIn("actions.json", meta["bytes"])

    def test_macro_has_benchmarks_for_relative_strength(self):
        bench = json.loads((self.out / "macro.json").read_text())["bench"]
        self.assertEqual(sorted(bench), ["tw", "us"])
        for key, label in (("tw", "加權報酬指數"), ("us", "S&P 500 報酬指數")):
            b = bench[key]
            self.assertEqual(b["label"], label)
            self.assertEqual(b["kind"], "tr")                  # 報酬指數（股利再投入），個股也用還原股價
            self.assertGreaterEqual(len(b["dates"]), 250)
            self.assertEqual(len(b["dates"]), len(b["close"]))
            self.assertEqual(b["dates"], sorted(b["dates"]))

    def test_us_cash_flow_is_quarterly_not_ytd(self):
        d = json.loads((self.out / "us" / "stock" / "NVDA.json").read_text())
        rows = [r for r in d["tables"]["income"]["rows"] if r[1] in ("OperatingCashFlow", "Revenue")]
        by = {}
        for date, typ, val, _ in rows:
            by.setdefault(date, {})[typ] = val
        full = [v for v in by.values() if len(v) == 2]
        self.assertGreaterEqual(len(full), 8)
        for v in full:                                   # 合成資料：營業現金流 = 營收 × 0.4（單季，不是累計）
            self.assertAlmostEqual(v["OperatingCashFlow"] / v["Revenue"], 0.4, places=3)

    def test_night_futures_falls_back_to_finmind_close(self):
        with tempfile.TemporaryDirectory() as d:
            fx = make_fixtures(Path(d))
            (fx / "taifex_quotes_1.json").unlink()           # 期交所 API 失敗
            out = Path(d) / "out"
            fd.main(["--watchlist", WATCH, "--us-watchlist", US_WATCH, "--fixtures", str(fx), "--out", str(out), "--today", "2026-10-19"])
            night = {m["key"]: m for m in json.loads((out / "macro.json").read_text())["items"]}["txf_night"]
            meta = json.loads((out / "meta.json").read_text())
        # 近月（成交量最大的單一月份 202611），排除價差 202611/202612
        self.assertEqual((night["value"], night["change"], night["source"]), (26990.0, -40.0, "FinMind（夜盤收盤）"))
        self.assertFalse(meta["sources"]["taifex_night"]["ok"])
        self.assertIn("FinMind", meta["sources"]["taifex_night"]["note"])

    def test_macro_otc_index_from_finmind(self):
        items = {m["key"]: m for m in json.loads((self.out / "macro.json").read_text())["items"]}
        self.assertEqual(items["otc"]["source"], "FinMind（日收盤）")
        self.assertEqual(items["taiex"]["source"], "Yahoo")          # Yahoo 正常時仍用 Yahoo（有盤中價）
        self.assertEqual([m["key"] for m in json.loads((self.out / "macro.json").read_text())["items"]][:2],
                         ["taiex", "otc"])

    def test_meta_reports_sources_and_demo_flag(self):
        meta = json.loads((self.out / "meta.json").read_text())
        self.assertTrue(meta["demo"])
        self.assertTrue(meta["tokenUsed"])
        self.assertTrue(all(s["ok"] for s in meta["sources"].values()), meta["sources"])

    def test_market_covers_twse_and_tpex_with_institutional(self):
        m = json.loads((self.out / "market.json").read_text())
        cols = m["cols"]
        self.assertIn("2330", m["rows"])
        self.assertIn("5289", m["rows"])                        # 上櫃
        self.assertIsNotNone(m["rows"]["2330"][cols.index("foreign")])
        self.assertEqual(m["asOf"]["twse"], "2026-10-19")

    def test_token_never_in_any_output(self):
        for f in self.out.rglob("*.json"):
            self.assertNotIn("SECRET-TOKEN-123", f.read_text("utf-8"), f.name)

    def test_missing_source_is_reported_not_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            fx = make_fixtures(Path(d))
            (fx / "openapi_v1_tpex_mainboard_quotes.json").unlink()
            out = Path(d) / "out"
            rc = fd.main(["--watchlist", WATCH, "--us-watchlist", US_WATCH, "--fixtures", str(fx), "--out", str(out), "--today", "2026-10-19"])
            meta = json.loads((out / "meta.json").read_text())
            self.assertEqual(rc, 0)
            self.assertFalse(meta["sources"]["tpex_quotes"]["ok"])
            self.assertTrue(meta["sources"]["twse_quotes"]["ok"])

    def test_meta_market_calendar(self):
        meta = json.loads((self.out / "meta.json").read_text())
        mk = meta["market"]
        self.assertEqual(mk["lastTradingDay"], "2026-10-19")
        self.assertEqual([h["date"] for h in mk["holidays"]], ["2026-10-09", "2026-10-26", "2026-12-25", "2027-01-01", "2027-02-05"])
        self.assertEqual(mk["closures"], [])
        self.assertTrue(mk["holidaysOk"])
        self.assertEqual(meta["macroAt"], meta["generatedAt"])

    def test_screen_json_covers_market_without_etf(self):
        sc = json.loads((self.out / "screen.json").read_text())
        rows = [dict(zip(sc["cols"], r)) for r in sc["rows"]]
        codes = {r["code"] for r in rows}
        self.assertIn("2330", codes)
        self.assertIn("5289", codes)                          # 上櫃
        self.assertNotIn("0050", codes)                       # ETF 不列入選股
        tsmc = next(r for r in rows if r["code"] == "2330")
        self.assertEqual(tsmc["roe"], round(tsmc["pb"] / tsmc["pe"] * 100, 2))
        self.assertIsNotNone(tsmc["revYoY"])
        self.assertEqual(sc["asOf"]["revenue"], "2026-09")
        meta = json.loads((self.out / "meta.json").read_text())
        self.assertEqual(meta["fullAt"], meta["generatedAt"])

    def test_us_stock_files(self):
        meta = json.loads((self.out / "meta.json").read_text())
        self.assertEqual(meta["usWatchlist"], ["NVDA", "AAPL", "SPY"])
        nvda = json.loads((self.out / "us/stock/NVDA.json").read_text())
        self.assertEqual(nvda["tables"]["price"]["cols"][:2], ["date", "open"])
        self.assertTrue(nvda["secAt"])
        self.assertIn("us/stock/NVDA.json", meta["bytes"])
        self.assertTrue(meta["sources"]["us_prices"]["ok"])

    def test_t86_falls_back_to_previous_trading_day(self):
        tx = fd.FixtureTransport(self.fx)
        # 週二沒有 T86 fixture（尚未公布）→ 應往回找到週一 2026-10-19
        data, day = fd.fetch_t86(tx, dt.date(2026, 10, 20))
        self.assertEqual(day, "2026-10-19")
        self.assertTrue(data)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):  # 測試時不印存取紀錄
        pass


def serve(directory: Path) -> http.server.ThreadingHTTPServer:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(directory)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def stop(srv: http.server.ThreadingHTTPServer) -> None:
    srv.shutdown()
    srv.server_close()


class MacroOnly(unittest.TestCase):
    """夜間輕量模式：從已部署的網站取回上一份資料，只重抓總經"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.fx = make_fixtures(root)
        cls.site = root / "site"
        fd.main(["--watchlist", WATCH, "--us-watchlist", US_WATCH, "--fixtures", str(cls.fx), "--out", str(cls.site / "data"), "--today", "2026-10-19"])
        cls.srv = serve(cls.site)
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}/"

    @classmethod
    def tearDownClass(cls):
        stop(cls.srv)
        cls.tmp.cleanup()

    def setUp(self):
        # 請求次數的測試不含「股利 / 現金流分批更新」（另有 SlowDatasets 測試）
        p = mock.patch.dict(fd.SLOW_BUDGET, {"full": 0, "auto": 0, "macro": 0})
        p.start()
        self.addCleanup(p.stop)

    def run_macro(self, url: str, out: Path) -> int:
        return fd.main(["--watchlist", WATCH, "--us-watchlist", US_WATCH, "--fixtures", str(self.fx), "--out", str(out), "--today", "2026-10-19",
                        "--mode", "macro", "--base-url", url])

    def test_keeps_previous_data_and_refreshes_macro(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "data"
            self.assertEqual(self.run_macro(self.url, out), 0)
            prev = json.loads((self.site / "data/meta.json").read_text())
            meta = json.loads((out / "meta.json").read_text())
            # 個股、全市場資料與上一份完全相同
            for rel in ("market.json", "stocks.json", "quotes.json", "datasets.json", "stock/2330.json"):
                self.assertEqual((out / rel).read_bytes(), (self.site / "data" / rel).read_bytes(), rel)
            self.assertEqual(meta["generatedAt"], prev["generatedAt"])
            self.assertEqual(meta["mode"], "macro")
            self.assertGreaterEqual(meta["macroAt"], prev["macroAt"])
            self.assertLessEqual(meta["macroFinmindRequests"], 4)
            self.assertEqual(meta["market"]["lastTradingDay"], "2026-10-19")
            self.assertTrue(meta["sources"]["twse_quotes"]["ok"])           # 上一份的來源狀態仍保留
            self.assertEqual(set(meta["bytes"]), set(prev["bytes"]))

    def run_mode(self, mode: str, out: Path, watch: list[str] | None = None, url: str | None = None) -> dict:
        args = ["--fixtures", str(self.fx), "--out", str(out), "--today", "2026-10-19", "--mode", mode,
                "--base-url", url or self.url, "--us-watchlist", US_WATCH]
        if watch is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            wl = out.parent / "wl.json"
            wl.write_text(json.dumps({"stocks": watch}))
            args += ["--watchlist", str(wl)]
        else:
            args += ["--watchlist", WATCH]
        self.assertEqual(fd.main(args), 0)
        return json.loads((out / "meta.json").read_text())

    def serve_without(self, tmp: Path, code: str) -> http.server.ThreadingHTTPServer:
        """複製網站並拿掉一檔個股（meta.bytes 也拿掉，等同這檔從沒抓過）"""
        site = tmp / "site"
        shutil.copytree(self.site, site)
        (site / f"data/stock/{code}.json").unlink()
        meta_f = site / "data/meta.json"
        m = json.loads(meta_f.read_text())
        m["bytes"].pop(f"stock/{code}.json")
        meta_f.write_text(json.dumps(m))
        return serve(site)

    def test_auto_fetches_only_new_stocks_and_drops_removed(self):
        prev = json.loads((self.site / "data/meta.json").read_text())["watchlist"]
        watch = [c for c in prev if c != "2330"] + ["3189"]          # 移除 2330；3189 本來就有
        with tempfile.TemporaryDirectory() as d:
            srv = self.serve_without(Path(d), "2454")          # 網站上缺 2454（模擬「新加入清單」）
            try:
                out = Path(d) / "out" / "data"
                meta = self.run_mode("auto", out, watch, f"http://127.0.0.1:{srv.server_address[1]}/")
            finally:
                stop(srv)
            self.assertEqual(meta["mode"], "auto")
            self.assertTrue((out / "stock/2454.json").exists())                 # 新的：抓了
            self.assertFalse((out / "stock/2330.json").exists())                # 移除的：刪掉
            self.assertNotIn("stock/2330.json", meta["bytes"])
            self.assertEqual((out / "stock/3189.json").read_bytes(), (self.site / "data/stock/3189.json").read_bytes())
            # 只抓 2454 一檔（8 個資料集）+ 股票清單 1 + 總經 3（櫃買、夜盤歷史、Fed）+ 加權報酬指數 1
            self.assertEqual(meta["finmindRequests"], 8 + 1 + 3 + 1)
            self.assertIn("本次更新 1 檔", meta["sources"]["finmind_watchlist"]["note"])
            self.assertTrue(meta["sources"]["finmind_watchlist"]["ok"])

    def test_full_keeps_previous_files_when_quota_runs_out(self):
        real = fd.FixtureTransport.get_json
        def limited(tx, url, params=None, kind="public"):
            if kind == "finmind" and tx.finmind_requests >= 40:            # 第 40 次之後 402
                raise fd.QuotaExceeded("FinMind quota exceeded (HTTP 402)")
            return real(tx, url, params, kind)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fd.FixtureTransport, "get_json", limited):
            out = Path(d) / "data"
            meta = self.run_mode("full", out)
            watch = json.loads(Path(WATCH).read_text())["stocks"]
            for c in watch:                                                  # 每一檔都還有資料（新的或上一份）
                self.assertTrue((out / f"stock/{c}.json").exists(), c)
            self.assertIn("額度用完", meta["sources"]["finmind_watchlist"]["note"])

    def test_macro_mode_fills_missing_stock(self):
        with tempfile.TemporaryDirectory() as d:
            srv = self.serve_without(Path(d), "6669")          # 上次額度用完、沒抓到 6669
            try:
                out = Path(d) / "out" / "data"
                meta = self.run_mode("macro", out, url=f"http://127.0.0.1:{srv.server_address[1]}/")
            finally:
                stop(srv)
            self.assertEqual(meta["mode"], "macro")
            self.assertTrue((out / "stock/6669.json").exists())
            self.assertIn("stock/6669.json", meta["bytes"])
            self.assertEqual(meta["macroFinmindRequests"], 3 + 1 + 8)
            wl = meta["sources"]["finmind_watchlist"]
            self.assertTrue(wl["ok"])
            self.assertEqual(wl["note"], "補抓 1 檔")

    def test_site_unreachable_skips_instead_of_fresh_full(self):
        """網站暫時取不到、也沒有快取 → 不從頭抓（會清掉累積的歷史）、這次不部署；手動 --allow-fresh 才從頭抓"""
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fd, "RESTORE_WAITS", (0, 0)):
            out = Path(d) / "data"
            gho = Path(d) / "gh_out"
            buf = io.StringIO()       # 不要讓 ::warning:: 變成部署流程上的真的註記
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gho)}), contextlib.redirect_stdout(buf):
                self.assertEqual(self.run_macro("http://127.0.0.1:9/", out), 0)
            self.assertIn("::warning title=這次沒有更新::", buf.getvalue())
            self.assertFalse((out / "meta.json").exists())
            self.assertIn("skip=true", gho.read_text())
            out2 = Path(d) / "data2"
            self.assertEqual(fd.main(["--watchlist", WATCH, "--us-watchlist", US_WATCH, "--fixtures", str(self.fx), "--out", str(out2),
                                      "--today", "2026-10-19", "--mode", "macro", "--base-url", "http://127.0.0.1:9/", "--allow-fresh"]), 0)
            self.assertEqual(json.loads((out2 / "meta.json").read_text())["mode"], "full")

    def test_site_unreachable_uses_actions_cache(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fd, "RESTORE_WAITS", (0,)):
            out = Path(d) / "data"
            fd.main(["--watchlist", WATCH, "--us-watchlist", US_WATCH, "--fixtures", str(self.fx), "--out", str(out),
                     "--today", "2026-10-19", "--mode", "macro", "--base-url", "http://127.0.0.1:9/", "--fallback-dir", str(self.site / "data")])
            meta = json.loads((out / "meta.json").read_text())
            self.assertEqual(meta["mode"], "macro")                              # 快取有上一份 → 照常只更新總經
            self.assertTrue((out / "stock" / "2330.json").exists())

    def test_retries_transient_503(self):
        """GitHub Pages 偶爾 503：同一個檔案重試後成功，就不算失敗"""
        hits = {"n": 0}
        site = self.site

        class Flaky(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **k):
                super().__init__(*a, directory=str(site), **k)

            def do_GET(self):
                if "stock/2330.json" in self.path and hits["n"] < 2:
                    hits["n"] += 1
                    self.send_error(503)
                    return
                super().do_GET()

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Flaky)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as d, mock.patch.object(fd, "RESTORE_WAITS", (0, 0, 0)):
                meta, src = fd.restore_previous(f"http://127.0.0.1:{srv.server_address[1]}/", Path(d))
                self.assertEqual(src, "web")
                self.assertEqual(hits["n"], 2)
                self.assertTrue((Path(d) / "stock" / "2330.json").exists())
        finally:
            srv.shutdown()

    def test_missing_listed_file_is_skipped_not_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            broken = Path(d) / "site"
            shutil.copytree(self.site, broken)
            (broken / "data" / "stock" / "2330.json").unlink()
            srv = serve(broken)
            try:
                out = Path(d) / "data"
                self.run_macro(f"http://127.0.0.1:{srv.server_address[1]}/", out)
            finally:
                stop(srv)
            meta = json.loads((out / "meta.json").read_text())
            self.assertEqual(meta["mode"], "macro")                               # 其他照常，只補抓缺的個股
            self.assertTrue((out / "stock" / "2330.json").exists())


if __name__ == "__main__":
    unittest.main()


class SlowDatasets(unittest.TestCase):
    """股利、除權息、現金流量表：每次執行只更新幾檔、最久沒更新的優先、7 天內不重抓"""

    def test_budget_oldest_first_and_ttl(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            fx = make_fixtures(root)
            out = root / "data"
            with mock.patch.dict(fd.SLOW_BUDGET, {"full": 3}):
                fd.main(["--watchlist", WATCH, "--us-watchlist", US_WATCH, "--fixtures", str(fx), "--out", str(out), "--today", "2026-10-19"])
            watch = json.loads(Path(WATCH).read_text())["stocks"]
            have = [c for c in watch if json.loads((out / f"stock/{c}.json").read_text()).get("slowAt")]
            self.assertEqual(len(have), 3)
            spec = fd.load_spec()
            tx = fd.FixtureTransport(fx)
            today = fd.now_tpe().date()
            # 已更新的 3 檔在 7 天內不會再抓；其餘依序補上
            n, quota = fd.refresh_slow(tx, watch, spec, today, out, 100)
            self.assertFalse(quota)
            self.assertEqual(n, len(watch) - 3)
            self.assertEqual(tx.finmind_requests, sum(1 if fd.is_etf(c) else 0 for c in watch if c not in have) * 2
                             + sum(0 if fd.is_etf(c) else 3 for c in watch if c not in have))
            self.assertEqual(fd.refresh_slow(fd.FixtureTransport(fx), watch, spec, today, out, 100)[0], 0)
            # 8 天後到期 → 全部重抓；個股一般更新時保留上一份慢速資料
            n, _ = fd.refresh_slow(fd.FixtureTransport(fx), watch, spec, today + dt.timedelta(days=8), out, 100)
            self.assertEqual(n, len(watch))
            d2330 = json.loads((out / "stock/2330.json").read_text())
            kept = fd.fetch_stock_detail(fd.FixtureTransport(fx), "2330", spec, today, d2330)
            for k in ("dividend", "divResult", "cashflow"):
                self.assertEqual(kept["tables"][k], d2330["tables"][k])
            self.assertEqual(kept["slowAt"], d2330["slowAt"])

    def test_web_never_fetches_slow_datasets_live(self):
        spec = fd.load_spec()
        for k in ("dividend", "divResult", "cashflow"):
            self.assertEqual(spec[k]["wave"], 3)          # data.js 只跑 wave 1、2


class MacroHistory(unittest.TestCase):
    def test_us_index_change_uses_exchange_date(self):
        # 美股 K 棒 = 紐約 09:30（UTC 14:30）；收盤時間 16:00 = 台北隔天 05:00 → 舊版會算成 0.00%
        utc = dt.timezone.utc
        days = [dt.date(2026, 11, 5), dt.date(2026, 11, 6)]
        ts = [int(dt.datetime.combine(d, dt.time(14, 30), utc).timestamp()) for d in days]
        payload = {"chart": {"result": [{"meta": {"regularMarketPrice": 110.0, "gmtoffset": -18000,
                   "regularMarketTime": int(dt.datetime(2026, 11, 6, 21, 0, tzinfo=utc).timestamp())},
                   "timestamp": ts, "indicators": {"quote": [{"close": [100.0, 110.0]}]}}]}}
        r = fd.parse_yahoo_chart(payload)
        self.assertEqual(r["prev"], 100.0)
        self.assertEqual(r["changePct"], 10.0)
        self.assertEqual(r["day"], "2026-11-06")
        self.assertEqual(r["hist"], {"dates": ["2026-11-05", "2026-11-06"], "close": [100.0, 110.0]})

    def test_hist_file_written_and_merged(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            items = [{"key": "spx", "label": "S&P 500", "value": 1, "hist": {"dates": ["2026-11-06"], "close": [1]}},
                     {"key": "dji", "label": "道瓊", "value": 2}]
            (out / "macro_hist.json").write_text(json.dumps({"items": {"dji": {"label": "道瓊", "dates": ["x"], "close": [2]},
                                                                        "gone": {"dates": [], "close": []}}}))
            sizes = fd.write_macro(out, items, {})
            self.assertEqual(set(sizes), {"macro.json", "macro_hist.json"})
            macro = json.loads((out / "macro.json").read_text())
            self.assertNotIn("hist", macro["items"][0])                      # macro.json 保持精簡
            hist = json.loads((out / "macro_hist.json").read_text())["items"]
            self.assertEqual(sorted(hist), ["dji", "spx"])                    # dji 沿用上一份；不在清單的移除


class TotalReturnBench(unittest.TestCase):
    """加權報酬指數：FinMind 不能用時改抓證交所 MFI94U（每月一次），已有的月份不重抓"""

    class Tx:
        def __init__(self, finmind_ok=False):
            self.finmind_ok, self.twse = finmind_ok, []
            self.finmind_requests = 0

        def get_json(self, url, params=None, kind="public"):
            if kind == "finmind":
                raise RuntimeError("FinMind TaiwanStockTotalReturnIndex: 此資料集需要升級會員")
            if url == fd.TWSE_MFI94U:
                self.twse.append(params["date"])
                y, m = int(params["date"][:4]), int(params["date"][4:6])
                days = [dt.date(y, m, d) for d in range(1, 29) if dt.date(y, m, d).weekday() < 5]
                return {"stat": "OK", "data": [[f"{d.year - 1911}/{d.month:02d}/{d.day:02d}", f"{60000 + d.toordinal() % 1000:,}.12"]
                                               for d in days]}
            raise RuntimeError("unexpected " + url)

    def test_twse_fallback_and_incremental(self):
        today = dt.date(2026, 11, 20)
        tx = self.Tx()
        r = fd.tw_total_return(tx, today, None, use_finmind=True)
        self.assertEqual(r["kind"], "tr")
        self.assertEqual(r["source"], "證交所 MFI94U")
        self.assertEqual(r["dates"], sorted(r["dates"]))
        self.assertGreater(len(r["dates"]), 400)
        self.assertEqual(len(tx.twse), 25)                         # 第一次：兩年 25 個月
        tx2 = self.Tx()
        fd.tw_total_return(tx2, today, r, use_finmind=False)
        self.assertEqual(tx2.twse, ["20261001", "20261101"])        # 之後只補最近 2 個月

    def test_parse_mfi94u_roc_dates(self):
        self.assertEqual(fd.parse_mfi94u({"data": [["115/11/03", "63,123.45"], ["bad", "1"], ["115/11/04", "--"]]}),
                         {"2026-11-03": 63123.45})


class CorpActionsFallback(unittest.TestCase):
    """減資資料集全市場查詢被拒（HTTP 400）→ 只查日線有異常跳動的追蹤清單個股"""

    def test_ex_date_on_typhoon_holiday_is_not_suspect(self):
        # 原訂除權息日颱風休市（聯詠 2026-07-10）→ 下一個交易日才除權息，資料仍記原訂日期：不必去查減資
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            (out / "stock").mkdir()
            price = {"cols": ["date", "close"], "rows": [["2026-07-08", 100], ["2026-07-09", 100], ["2026-07-13", 86], ["2026-07-14", 86]]}
            for code, ex in (("3034", "2026-07-10"), ("9999", "2026-07-09"), ("9998", "2026-07-14")):
                (out / "stock" / f"{code}.json").write_text(json.dumps({"tables": {
                    "price": price, "divResult": {"cols": ["date"], "rows": [[ex]]}}}))
            self.assertEqual(fd.unexplained_jumps(out, ["3034", "9999", "9998"], {}), ["9999", "9998"])

    def test_suspects_only(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            (out / "stock").mkdir()
            days = [f"2025-01-{i:02d}" for i in range(1, 11)]
            close = [10, 10, 10, 10, 15, 15, 15, 15, 15, 15]          # 01-05 +50%：疑似減資
            for code, cl in (("3041", close), ("2330", [10] * 10)):
                (out / "stock" / f"{code}.json").write_text(json.dumps({"tables": {
                    "price": {"cols": ["date", "close"], "rows": [[a, b] for a, b in zip(days, cl)]}}}))
            sus = fd.unexplained_jumps(out, ["3041", "2330", "9999"], {})
            self.assertEqual(sus, ["3041"])
            self.assertEqual(fd.unexplained_jumps(out, ["3041"], {"3041": [["2025-01-05", 15, 10, "減資"]]}), [])

            calls = []

            class Tx:
                finmind_requests = 0

                def get_json(self, url, params=None, kind="public"):
                    calls.append(dict(params))
                    if params["dataset"] == "TaiwanStockCapitalReductionReferencePrice":
                        if "data_id" not in params:
                            raise RuntimeError("GET failed: /api/v4/data (HTTP Error 400: Bad Request)")
                        return {"status": 200, "data": [{"date": "2025-01-05", "stock_id": params["data_id"],
                                                         "ClosingPriceonLastTradingDay": 10, "PostReductionReferencePrice": 15}]}
                    return {"status": 200, "data": []}

            report = fd.SourceReport()
            act = fd.fetch_corp_actions(Tx(), report, dt.date(2026, 11, 22), None, sus)
            self.assertEqual(act["rows"], {"3041": [["2025-01-05", 15.0, 10.0, "減資"]]})
            self.assertTrue(report.items["finmind_減資"]["ok"])
            self.assertEqual(sum(1 for c in calls if c.get("data_id")), 1)
            # 下一次完整更新：3041 已有事件、不再是 suspects；新的 suspects（7610）查無減資 → 3041 的減資仍要保留
            act2 = fd.fetch_corp_actions(Tx(), fd.SourceReport(), dt.date(2026, 11, 23), act, ["7610"])
            self.assertEqual(act2["rows"].get("3041"), [["2025-01-05", 15.0, 10.0, "減資"]])


class Holders(unittest.TestCase):
    """集保股權分散表：BOM 欄位、補空白的代號、每週只抓一次、逐週累積、全市場週變化"""

    @staticmethod
    def rows(date, code, big_pct, holders):
        total = 10_000_000
        out = []
        for lv in range(1, 18):
            sh = {15: total * big_pct / 100, 12: total * 0.05, 1: total * (0.95 - big_pct / 100)}.get(lv, 0)
            if lv == 17:
                sh = total
            out.append({"\ufeff資料日期": date.replace("-", ""), "證券代號": f"{code}  ", "持股分級": str(lv),
                        "人  數": str(holders if lv == 17 else 10), "股數": str(int(sh)), "占集保庫存數比例%": "0.00"})
        return out

    class Tx:
        def __init__(self, payload, fail_json=False):
            self.payload, self.fail_json, self.calls = payload, fail_json, []

        def get_json(self, url, params=None, kind="public"):
            self.calls.append(url)
            if self.fail_json:
                raise RuntimeError("HTTP 503")
            return self.payload

        def get_text(self, url, kind="public"):
            self.calls.append(url)
            import csv as _csv
            buf = io.StringIO()
            w = _csv.DictWriter(buf, fieldnames=list(self.payload[0].keys()))
            w.writeheader()
            w.writerows(self.payload)
            return buf.getvalue()

    def test_parse_and_percentages_from_shares(self):
        date, data = fd.parse_tdcc(self.rows("2026-11-20", "2330", 84.14, 3329043))
        self.assertEqual(date, "2026-11-20")
        self.assertEqual(data["2330"], {"p1000": 84.14, "p400": 89.14, "n1000": 10, "holders": 3329043, "p10": 10.86})

    def test_weekly_accumulation_and_csv_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            r = fd.SourceReport()
            tx = self.Tx(self.rows("2026-11-13", "2330", 80.0, 1000))
            fd.update_holders(tx, r, out, dt.date(2026, 11, 14), ["2330"])
            self.assertEqual(len(tx.calls), 1)
            # 6 天內不重抓
            tx2 = self.Tx(self.rows("2026-11-20", "2330", 81.5, 990))
            fd.update_holders(tx2, fd.SourceReport(), out, dt.date(2026, 11, 19), ["2330"])
            self.assertEqual(tx2.calls, [])
            # 滿 7 天：JSON 失敗 → CSV 備援；新的一週累積
            tx3 = self.Tx(self.rows("2026-11-20", "2330", 81.5, 990), fail_json=True)
            r3 = fd.SourceReport()
            sizes = fd.update_holders(tx3, r3, out, dt.date(2026, 11, 20), ["2330"])
            self.assertEqual(tx3.calls, [fd.TDCC_API, fd.TDCC_CSV])
            self.assertIn("CSV", r3.items["tdcc_holders"]["note"])
            self.assertEqual(set(sizes), {"holders.json", "holders_all.json"})
            h = json.loads((out / "holders.json").read_text())
            self.assertEqual([x[0] for x in h["rows"]["2330"]], ["2026-11-13", "2026-11-20"])
            a = json.loads((out / "holders_all.json").read_text())
            self.assertEqual(a["prevDate"], "2026-11-13")
            self.assertEqual(a["rows"]["2330"][1], 1.5)                # 千張大戶週 +1.5 百分點
            self.assertEqual(a["rows"]["2330"][3], -1.0)               # 股東人數週 -1%
            self.assertEqual(a["rows"]["2330"][5], -1.5)               # 散戶（10 張以下）週 -1.5 百分點
            self.assertEqual(h["rows"]["2330"][-1][5], round(95 - 81.5, 2))
            # 集保還沒公布新的一週：資料日期沒變 → 不寫檔、註記
            tx4 = self.Tx(self.rows("2026-11-20", "2330", 99.0, 1))
            r4 = fd.SourceReport()
            fd.update_holders(tx4, r4, out, dt.date(2026, 11, 27), ["2330"])
            self.assertIn("尚未公布", r4.items["tdcc_holders"]["note"])
            self.assertEqual(json.loads((out / "holders.json").read_text())["rows"]["2330"][-1][1], 81.5)

    def test_screen_columns_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            (out / "holders_all.json").write_text(json.dumps({"asOf": "2026-11-20", "prevDate": "2026-11-13",
                                                              "rows": {"2330": [84.1, 0.2, 100, -1.0, 9.5, None]}}))
            sc = {"cols": ["code", "name"], "rows": [["2330", "台積電"], ["2317", "鴻海"]]}
            sc = fd.add_holder_cols(fd.add_holder_cols(sc, out), out)
            self.assertEqual(sc["cols"], ["code", "name", "big1000", "big1000Chg", "holdersChgPct", "retail10Chg"])
            self.assertEqual(sc["rows"], [["2330", "台積電", 84.1, 0.2, -1.0, None], ["2317", "鴻海", None, None, None, None]])
            self.assertEqual(sc["asOf"]["holders"], "2026-11-20")


class Credit(unittest.TestCase):
    """臺股儀表板：一次最多 60 個交易日 → 與上一份歷史合併、往前補到資料起點；失敗沿用上一份卡片"""

    class Tx:
        def __init__(self, fail=False):
            self.fail, self.calls = fail, []

        def get_json(self, url, params=None, kind="public"):
            self.calls.append((url.rsplit("/", 1)[-1], (params or {}).get("date")))
            if self.fail:
                raise RuntimeError("HTTP 403")
            end = dt.date.fromisoformat(f"{params['date'][:4]}-{params['date'][4:6]}-{params['date'][6:]}") if params.get("date") else dt.date(2026, 11, 20)
            days = [end - dt.timedelta(days=i) for i in range(120) if (end - dt.timedelta(days=i)).weekday() < 5]
            days = [d for d in days if d >= dt.date(2026, 8, 3)][:60][::-1]
            if "BFIJ3U" in url:
                return {"stat": "OK", "data": [{"date": f"{d:%Y%m%d}", "keepRate": 150 + d.day / 10, "callAccNum": 6186,
                                                "callAmt": 6.46e9, "exeAmt": 1.5e9} for d in days]}
            return {"stat": "OK", "data": [{"date": f"{d:%Y%m%d}", "marginAmt": 435227267, "marketValue": 1180992.45} for d in days]}

    def test_backfill_merge_and_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            tx = self.Tx()
            items = {i["key"]: i for i in fd.fetch_credit(tx, fd.SourceReport(), out)}
            keep = items["keep"]
            self.assertEqual(keep["hist"]["dates"][0], "2026-08-03")   # 往前補到儀表板資料起點
            self.assertEqual(keep["day"], "2026-11-20")
            self.assertEqual(keep["calls"], 6186)
            self.assertEqual(items["margin"]["value"], 4352.27)        # 千元 → 億元
            self.assertEqual(items["margin"]["ratio"], 0.369)          # 融資占上市市值 %
            # 附帶序列與 dates 對齊：低於 130% 戶數、融資占市值
            self.assertEqual(len(keep["hist"]["calls"]), len(keep["hist"]["dates"]))
            self.assertEqual(keep["hist"]["calls"][-1], 6186)
            self.assertEqual(items["margin"]["hist"]["ratio"][-1], 0.369)
            self.assertEqual(sum(1 for c in tx.calls if c[0] == "BFIJ3U_TREND"), 2)
            # 寫成 macro_hist.json 後：下次只抓最新一段（已經有起點的資料）
            fd.write_macro(out, fd.sort_macro(list(items.values())), {})
            tx2 = self.Tx()
            again = {i["key"]: i for i in fd.fetch_credit(tx2, fd.SourceReport(), out)}
            self.assertEqual(tx2.calls, [("BFIJ3U_TREND", None), ("MI_MARGN_TREND", None)])
            self.assertEqual(again["keep"]["hist"]["dates"][0], "2026-08-03")
            # 證交所限流失敗：沿用上一份卡片，來源標示失敗
            r = fd.SourceReport()
            kept = {i["key"]: i for i in fd.fetch_credit(self.Tx(fail=True), r, out)}
            self.assertEqual(kept["keep"]["value"], keep["value"])
            self.assertFalse(r.items["twse_keep_rate"]["ok"])


class AlertsDerivsSbl(unittest.TestCase):
    """v7.3：注意 / 處置（證交所、櫃買格式不同）、期交所未平倉與 P/C、借券賣出餘額"""

    def test_disposal_formats_and_filters(self):
        tw = fd.parse_disposal([
            {"Code": "2454", "Name": "聯發科", "Date": "1151120", "DispositionPeriod": "115/11/23～115/11/27", "DispositionMeasures": "第一次處置",
             "ReasonsOfDisposition": "連續三次", "Detail": "ａ以人工管制之撮合終端機執行撮合作業（約每五分鐘撮合一次）。"},
            {"Code": "037648", "Name": "國巨統一5C購01", "DispositionPeriod": "115/11/23～115/11/27"}], "twse")   # 權證排除
        self.assertEqual(len(tw), 1)
        self.assertEqual((tw[0]["start"], tw[0]["end"], tw[0]["match"], tw[0]["level"]),
                         ("2026-11-23", "2026-11-27", "約每五分鐘撮合一次", "第一次處置"))
        tp = fd.parse_disposal([{"SecuritiesCompanyCode": "3287", "CompanyName": "廣寰科", "Date": "1151119",
                                 "DispositionPeriod": "1151120~1151126", "DispositionReasons": "連續3個營業日",
                                 "DisposalCondition": "處置措施：(1)以人工管制之撮合終端機執行撮合作業(約每2分鐘撮合一次)；"}], "tpex")
        self.assertEqual((tp[0]["start"], tp[0]["end"], tp[0]["match"], tp[0]["level"]), ("2026-11-20", "2026-11-26", "約每2分鐘撮合一次", None))
        # 證交所非交易日的空白列；櫃買的西元日期
        self.assertEqual(fd.parse_notice([{"Code": "", "Date": "", "Number": "0"}], "twse"), [])
        w = fd.parse_watch([{"Code": "1795", "Name": "美時", "RecentlyMetAttentionSecuritiesCriteria": "115年11月19日至115年11月20日連續二次"},
                            {"SecuritiesCompanyCode": "1569", "CompanyName": "濱川", "Date": "20261120", "AccumulationSituation": "最近10個營業日已有5次"}], "x")
        self.assertEqual([x["date"] for x in w], ["2026-11-20", "2026-11-20"])

    def test_alerts_merge_keeps_30_days_and_failed_market(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            (out / "alerts.json").write_text(json.dumps({"asOf": "2026-11-13", "disposal": [
                {"code": "1111", "market": "twse", "start": "2026-10-01", "end": "2026-10-07"},          # 超過 30 天 → 丟掉
                {"code": "2222", "market": "tpex", "start": "2026-11-10", "end": "2026-11-16"}],
                "notice": [{"code": "3333", "market": "twse", "date": "2026-11-12"}, {"code": "4444", "market": "twse", "date": "2026-10-01"}],
                "watch": [{"code": "5555", "market": "twse", "text": "x"}, {"code": "6666", "market": "tpex", "text": "y"}]}))

            class Tx:
                def get_json(self, url, params=None, kind="public"):
                    if "tpex" in url:
                        raise RuntimeError("HTTP 503")
                    if url.endswith("notice"):
                        return [{"Code": "2330", "Name": "台積電", "Date": "1151120", "TradingInfoForAttention": "漲幅", "NumberOfAnnouncement": "1"}]
                    return []
            r = fd.SourceReport()
            fd.update_alerts(Tx(), r, out, dt.date(2026, 11, 22))
            a = json.loads((out / "alerts.json").read_text())
            self.assertTrue(r.items["twse_alerts"]["ok"])                       # 沒有注意股也算成功
            self.assertFalse(r.items["tpex_alerts"]["ok"])
            self.assertEqual([x["code"] for x in a["disposal"]], ["2222"])        # 櫃買失敗：沿用上一份
            self.assertEqual([x["code"] for x in a["notice"]], ["2330", "3333"])  # 新的 + 30 天內的舊紀錄
            self.assertEqual([x["code"] for x in a["watch"]], ["6666"])           # 證交所成功：可能處置換成新的（空）

    def test_futures_oi_and_pcr_cards(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)

            class Tx:
                def get_json(self, url, params=None, kind="public"):
                    if url == fd.TAIFEX_PCR:
                        return [{"Date": "20261120", "PutCallOIRatio%": "105.5", "PutCallVolumeRatio%": "78.96"},
                                {"Date": "20261119", "PutCallOIRatio%": "101.0", "PutCallVolumeRatio%": "73.38"}]
                    return [{"Date": "20261120", "ContractCode": "臺股期貨", "Item": "外資及陸資", "OpenInterest(Net)": "-97863"},
                            {"Date": "20261120", "ContractCode": "臺股期貨", "Item": "投信", "OpenInterest(Net)": "87599"},
                            {"Date": "20261120", "ContractCode": "小型臺指期貨", "Item": "外資及陸資", "OpenInterest(Net)": "-1"}]
            (out / "macro_hist.json").write_text(json.dumps({"items": {"fut_oi": {"dates": ["2026-11-19"], "close": [-90000.0], "trust": [80000.0]}}}))
            items = {i["key"]: i for i in fd.fetch_derivs(Tx(), fd.SourceReport(), out)}
            oi = items["fut_oi"]
            self.assertEqual((oi["value"], oi["change"], oi["changePct"], oi["unit"]), (-97863.0, -7863.0, None, "口"))
            self.assertEqual(oi["hist"]["trust"], [80000.0, 87599.0])
            self.assertEqual(oi["hist"]["dealer"], [None, None])
            pcr = items["pcr"]
            self.assertEqual((pcr["value"], pcr["change"], pcr["vol"], pcr["day"]), (105.5, 4.5, 78.96, "2026-11-20"))

    def test_sbl_parse_accumulate_and_screen_cols(self):
        fields = ["代號", "名稱", "前日餘額", "賣出", "買進", "現券", "今日餘額", "限額", "前日餘額", "當日賣出", "當日還券", "當日調整", "當日餘額", "可借券賣出限額", "備註"]
        row = lambda c, bal, prev: [c, "x", "0", "0", "0", "0", "59,000", "0", f"{prev:,}", "39,000", "3,000", "0", f"{bal:,}", "1", ""]
        day, data = fd.parse_sbl({"stat": "OK", "date": "20261120", "fields": fields, "data": [row("2330", 24155514, 24119514), row("037648", 1, 1)]})
        self.assertEqual(day, "2026-11-20")
        self.assertEqual(data, {"2330": [24156, 24120, 39, 3, 59]})          # 股 → 張；權證排除
        self.assertEqual(fd.parse_sbl({"stat": "很抱歉，沒有符合條件的資料!"}), (None, {}))
        with self.assertRaises(RuntimeError):
            fd.parse_sbl({"date": "20261120", "fields": fields[:10], "data": [row("2330", 1, 1)]})
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            (out / "macro.json").write_text(json.dumps({"items": [], "bench": {"tw": {"dates": ["2026-11-18", "2026-11-19", "2026-11-20"]}}}))

            class Tx:
                def __init__(self):
                    self.calls = []

                def get_json(self, url, params=None, kind="public"):
                    self.calls.append((url.rsplit("/", 1)[-1], (params or {}).get("date")))
                    if "tpex" in url:                                            # 櫃買：tables 包一層、日期用 YYYY/MM/DD
                        dd = (params or {}).get("date", "2026/11/20").replace("/", "")
                        return {"stat": "ok", "date": dd, "tables": [{"fields": fields, "data": [row("5289", 5429776, 5540776)]}]}
                    dd = (params or {}).get("date", "20261120")
                    if dd == "20261118":
                        return {"stat": "很抱歉，沒有符合條件的資料!"}
                    return {"stat": "OK", "date": dd, "fields": fields, "data": [row("2330", 24155514 if dd == "20261120" else 24119514, 24000000)]}
            tx = Tx()
            fd.update_sbl(tx, fd.SourceReport(), out, dt.date(2026, 11, 22), ["2330", "5289"])
            self.assertIn(("TWT93U", "20261119"), tx.calls)
            self.assertIn(("sbl", "2026/11/19"), tx.calls)
            s = json.loads((out / "sbl.json").read_text())
            self.assertEqual(s["dates"], ["2026-11-18", "2026-11-19", "2026-11-20"])        # 共用日期（櫃買有 11/18）
            self.assertEqual(s["bal"]["2330"], [None, 24120, 24156])                        # 證交所 11/18 沒資料
            self.assertEqual(s["last"]["5289"][1:3], [5430, 5541])
            # 存檔後讀得回來
            self.assertEqual(fd.sbl_rows_of(s)["2330"]["2026-11-20"][:3], ["2026-11-20", 24156, 24000])
            # 第二次執行：查過的日子不再補
            tx2 = Tx()
            fd.update_sbl(tx2, fd.SourceReport(), out, dt.date(2026, 11, 22), ["2330", "5289"])
            self.assertEqual(sorted(c[1] or "" for c in tx2.calls), ["", ""])
            sc = fd.add_sbl_cols(fd.add_sbl_cols({"cols": ["code"], "rows": [["2330"], ["9999"]]}, out), out)
            self.assertEqual(sc["cols"], ["code", "sbl", "sblChg"])
            self.assertEqual(sc["rows"], [["2330", 24156, 156], ["9999", None, None]])


class MarketCarryOver(unittest.TestCase):
    """v7.7：全市場行情某個來源失敗時沿用上一份的那一部分（以前上櫃股票會整批消失）"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.fx = make_fixtures(Path(cls.tmp.name))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def tx(self, *broken, exc=None):
        """fixture 傳輸，但網址含 broken 任一字串時失敗"""
        base = fd.FixtureTransport(self.fx)

        class Tx:
            finmind_requests = 0

            def _check(self, url):
                if any(b in url for b in broken):
                    raise exc or RuntimeError("GET failed: HTTP Error 525")

            def get_json(self, url, params=None, kind="public"):
                self._check(url)
                return base.get_json(url, params, kind)

            def get_text(self, url, kind="public"):
                self._check(url)
                return base.get_text(url, kind)
        return Tx()

    def market(self, out, *broken):
        r = fd.SourceReport()
        mk = fd.fetch_market(self.tx(*broken), r, out, dt.date(2026, 10, 19))
        return mk, json.loads((out / "market.json").read_text()), r

    def seed(self, out):
        """上一份完整資料（market.json + stocks.json）"""
        mk, m, _ = self.market(out)
        fd.write_json(out / "stocks.json", {"cols": [], "rows": fd.build_stock_list([], mk["twse"], mk["tpex"])})
        return m

    def test_uses_same_day_twse_site_then_openapi(self):
        with tempfile.TemporaryDirectory() as d:
            _, m, _ = self.market(Path(d))
            self.assertEqual((m["asOf"]["twse"], m["asOf"]["twsePe"]), ("2026-10-19", "2026-10-19"))
            _, m2, r = self.market(Path(d), "rwd/zh/afterTrading")               # 網站失敗 → OpenAPI（晚一個交易日，日期照實標）
            self.assertEqual((m2["asOf"]["twse"], m2["asOf"]["twsePe"]), ("2026-10-16", "2026-10-16"))
            self.assertEqual(m2["rows"]["2330"], m["rows"]["2330"])
            self.assertTrue(r.items["twse_quotes"]["ok"])

    def test_older_backup_does_not_replace_newer_data(self):
        """已有當天收盤，這次只拿得到晚一天的備援 → 沿用當天的，不可以倒退成前一個交易日"""
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            old = self.seed(out)
            close = old["cols"].index("close")
            old["rows"]["2330"][close] = 1234.5                                  # 與備援的數字不同，才看得出用了哪一份
            fd.write_json(out / "market.json", old)
            _, m, r = self.market(out, "rwd/zh/afterTrading")
            self.assertEqual((m["asOf"]["twse"], m["asOf"]["twsePe"]), ("2026-10-19", "2026-10-19"))
            self.assertEqual(m["rows"]["2330"][close], 1234.5)
            self.assertIn("沿用 2026-10-19 的資料", r.items["twse_quotes"]["note"])

    def test_tpex_failure_keeps_previous_rows_and_date(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            old = self.seed(out)
            old["asOf"] = {**old["asOf"], "tpex": "2026-10-16", "tpexPe": "2026-10-16", "tpexInst": "2026-10-16"}
            fd.write_json(out / "market.json", old)
            mk, m, r = self.market(out, "tpex_mainboard_quotes")
            self.assertEqual(m["rows"]["5289"][:6], old["rows"]["5289"][:6])     # 股價沿用
            self.assertEqual(m["asOf"]["tpex"], "2026-10-16")                    # 日期是舊的那天，不會標成今天
            self.assertEqual(m["asOf"]["tpexPe"], "2026-10-19")                  # 本益比這次有抓到
            self.assertEqual(len(m["rows"]), len(old["rows"]))
            self.assertIn("沿用 2026-10-16 的資料", r.items["tpex_quotes"]["note"])
            self.assertFalse(r.items["tpex_quotes"]["ok"])
            self.assertEqual(mk["tpex"]["5289"]["name"], "宜鼎")                 # 搜尋清單仍有名稱
            _, m, _ = self.market(out, "tpex_mainboard_peratio", "tpex_3insti")
            i = m["cols"].index("pe")
            self.assertEqual(m["rows"]["5289"][i:], old["rows"]["5289"][i:])

    def test_all_failed_without_previous_is_empty_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            mk, m, _ = self.market(Path(d), "http")
            self.assertEqual((m["rows"], mk["asOf"]["twse"], mk["asOf"]["tpex"]), ({}, None, None))

    def test_cloudflare_errors_are_retried(self):
        """櫃買的 520～525 以前不重試、一次就放棄"""
        calls = []

        def fake(req, timeout=0):
            calls.append(req.full_url)
            if len(calls) < 3:
                raise fd.urllib.error.HTTPError(req.full_url, 525, "", {}, None)
            return io.BytesIO(b"[]")
        tx = fd.HttpTransport(None)
        with mock.patch.object(fd.urllib.request, "urlopen", fake), mock.patch.object(fd.time, "sleep"):
            self.assertEqual(tx.get_json("https://www.tpex.org.tw/openapi/v1/x"), [])
            self.assertEqual(len(calls), 3)
            calls.clear()
            with mock.patch.object(fd.urllib.request, "urlopen", side_effect=lambda *a, **k: (calls.append(1), (_ for _ in ()).throw(
                    fd.urllib.error.HTTPError("u", 404, "", {}, None)))):
                with self.assertRaises(RuntimeError):
                    tx.get_json("https://x/y")
            self.assertEqual(len(calls), 1)                                      # 404 不重試

    def test_stock_file_keeps_table_that_failed(self):
        """個股檔：只有股價那張表抓失敗 → 沿用上一份的股價；全部失敗 → 整份不動"""
        spec = fd.load_spec()
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            today = dt.date(2026, 10, 19)
            fd.fetch_details(self.tx(), ["2330"], spec, today, out)
            f = out / "stock" / "2330.json"
            old = json.loads(f.read_text())

            class NoPrice:
                def get_json(_, url, params=None, kind="public"):
                    if params.get("dataset") == spec["price"]["dataset"]:
                        raise RuntimeError("HTTP 500")
                    return fd.FixtureTransport(self.fx).get_json(url, params, kind)
            self.assertEqual(fd.fetch_details(NoPrice(), ["2330"], spec, today, out), (1, False))
            new = json.loads(f.read_text())
            self.assertEqual(new["tables"]["price"], old["tables"]["price"])
            self.assertIn("price", new["errors"])
            before = f.read_text()
            self.assertEqual(fd.fetch_details(self.tx("finmind"), ["2330"], spec, today, out), (0, False))
            self.assertEqual(f.read_text(), before)


class NewsAndEvents(unittest.TestCase):
    """v7.6：重大訊息（累積 30 天）、除權息預告、股東會日期"""
    CONF = {"出表日期": "1151221", "發言日期": "1151220", "發言時間": "164510", "公司代號": "7765", "公司名稱": "中華資安",
            "主旨 ": "本公司受邀參加元大證券舉辦之\r\n法人說明會", "符合條款": "第12款", "事實發生日": "1151223", "說明": "1.事實發生日:115/12/23"}

    def test_parse_both_markets(self):
        r = fd.parse_news([self.CONF])["7765"][0]                  # 證交所：「主旨 」欄位名稱有多餘空白
        self.assertEqual(r[:6], ["2026-12-20", "16:45", "本公司受邀參加元大證券舉辦之法人說明會", "第12款", "conf", "2026-12-23"])
        t = fd.parse_news([{"Date": "1151005", "發言日期": "1151004", "發言時間": "70003", "SecuritiesCompanyCode": "4530",
                            "CompanyName": "天意能創", "主旨": "公告本公司名稱\r\nABC to\r\nDEF", "符合條款": "第53款", "事實發生日": "1150708", "說明": "x" * 500}])["4530"][0]
        self.assertEqual(t[:3], ["2026-10-04", "07:00", "公告本公司名稱 ABC to DEF"])
        self.assertEqual((t[4], t[5]), (None, None))
        self.assertEqual(len(t[6]), fd.NEWS_DETAIL + 1)             # 截斷並加「…」
        with self.assertRaisesRegex(RuntimeError, "解析不出來，欄位：foo"):
            fd.parse_news([{"foo": 1}])
        self.assertEqual(fd.parse_news([]), {})

    def test_event_dates_only_from_fixed_formats(self):
        E = fd.news_event
        self.assertEqual(E("公告本公司115年第1季財務報告董事會召開日期", "1.董事會召集通知日:115/04/27 2.董事會預計召開日期:115/05/06 3.預計", "2026-04-27"), ("board", "2026-05-06"))
        self.assertEqual(E("公告本公司115年第1季財務報告董事會召開日期", "1.董事會召集通知日:115/04/27", "2026-04-27"), (None, None))   # 找不到日期不猜
        self.assertEqual(E("公告本公司董事會通過115年第一季財務報告", "1.提報董事會或經董事會決議日期:115/04/27", "2026-04-27"), (None, None))
        self.assertEqual(E("天鈺115年第一季法人說明會", "1.召開法人說明會之日期:115/05/11", "2026-04-27"), ("conf", "2026-05-11"))
        self.assertEqual(E("公告召開股東常會", "x", "2026-04-27"), (None, None))
        self.assertIsNone(fd._find_date("日期", "日期:115/13/45"))

    def run_news(self, out, today, twse, tpex, codes):
        class Tx:
            def get_json(self, url, params=None, kind="public"):
                v = tpex if "tpex" in url else twse
                if isinstance(v, Exception):
                    raise v
                return v
        r = fd.SourceReport()
        fd.update_news(Tx(), r, out, today, codes)
        read = lambda n: json.loads((out / n).read_text()) if (out / n).exists() else None
        return r, read("news.json"), read("news_all.json")

    def test_accumulates_30_days_keeps_future_events_and_splits_by_watchlist(self):
        N = lambda code, day, subject, **k: {"發言日期": day, "發言時間": "80000", "公司代號": code, "主旨 ": subject, "說明": "內容", **k}
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            _, w, a = self.run_news(out, dt.date(2026, 11, 2), [N("2330", "1151101", "舊公告"), N("2330", "1151101", "法人說明會", 事實發生日="1151230"),
                                                                 N("1101", "1151101", "台泥公告")], RuntimeError("HTTP 503"), ["2330"])
            self.assertEqual([len(w["rows"]["2330"]), list(a["rows"])], [2, ["1101"]])
            self.assertEqual(w["asOf"], {"twse": "2026-11-01"})
            self.assertEqual(len(a["cols"]), len(a["rows"]["1101"][0]))         # 清單外不含說明
            self.assertNotIn("detail", a["cols"])
            # 同一天重抓不重複；40 天後：舊公告過期，日期還沒到的法說會保留；1101 加入清單
            r, w, a = self.run_news(out, dt.date(2026, 12, 12), [N("2330", "1151211", "新公告"), N("2330", "1151211", "新 公告")], [], ["2330", "1101"])
            self.assertEqual([x[2] for x in w["rows"]["2330"]], ["新 公告", "法人說明會"])
            self.assertEqual(w["since"], "2026-11-01")
            self.assertTrue(r.items["tpex_news"]["ok"])                          # 空清單（連假）不算失敗
            self.assertNotIn("1101", w["rows"])
            # 兩邊都失敗：沿用上一份
            r, w2, _ = self.run_news(out, dt.date(2026, 12, 13), RuntimeError("x"), RuntimeError("x"), ["2330", "1101"])
            self.assertEqual(w2["rows"], w["rows"])
            self.assertFalse(r.items["twse_news"]["ok"])

    def test_never_succeeded_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            _, w, a = self.run_news(Path(d), dt.date(2026, 12, 12), RuntimeError("x"), RuntimeError("x"), ["2330"])
            self.assertEqual((w, a), (None, None))

    def test_code_moves_between_files_with_watchlist(self):
        N = {"發言日期": "1151211", "發言時間": "80000", "公司代號": "1101", "主旨 ": "公告", "說明": "內容"}
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            self.run_news(out, dt.date(2026, 12, 12), [N], [], [])
            _, w, a = self.run_news(out, dt.date(2026, 12, 13), RuntimeError("x"), RuntimeError("x"), ["1101"])
            self.assertEqual((list(w["rows"]), list(a["rows"])), (["1101"], []))
            self.assertEqual(len(w["rows"]["1101"][0]), len(w["cols"]))

    def test_events_once_a_day_and_keep_previous_on_failure(self):
        calls = []

        class Tx:
            fail = False

            def get_json(self, url, params=None, kind="public"):
                calls.append(url)
                if "tpex" in url and self.fail:
                    raise RuntimeError("HTTP 503")
                if "TWT48U" in url:
                    return [{"Date": "1151216", "Code": "00404A", "Exdividend": "息", "CashDividend": "0.3"},
                            {"Date": "1160104", "Code": "00406A", "Exdividend": "息", "CashDividend": ""}]
                if "exright_prepost" in url:
                    return [{"ExRrightsExDividendDate": "1160105", "SecuritiesCompanyCode": "5289", "ExRrightsExDividend": "除權息", "CashDividend": "2.5"}]
                if "t187ap41_L" in url:
                    return [{"公司代號": "1201", "股東常(臨時)會": "臨時會", "開會日期": "1151230", "是否改選董監": "是"}]
                return [{"SecuritiesCompanyCode": "5289", "股東常(臨時)會": "常會", "開會日期": "1150610", "是否改選董監": "否"}]
        with tempfile.TemporaryDirectory() as d:
            out, tx = Path(d), Tx()
            fd.update_events(tx, fd.SourceReport(), out, dt.date(2026, 12, 22))
            e = json.loads((out / "events.json").read_text())
            self.assertEqual(e["exdiv"]["twse"]["rows"], {"00406A": [["2027-01-04", "息", None]]})   # 過去的不留；金額未公告 → None
            self.assertEqual(e["exdiv"]["tpex"]["rows"], {"5289": [["2027-01-05", "權息", 2.5]]})
            self.assertEqual(e["agm"]["twse"]["rows"], {"1201": [["2026-12-30", "臨時會", True]]})
            n = len(calls)
            fd.update_events(tx, fd.SourceReport(), out, dt.date(2026, 12, 22))
            self.assertEqual(len(calls), n)                                       # 同一天不重抓
            tx.fail = True
            r = fd.SourceReport()
            fd.update_events(tx, r, out, dt.date(2026, 12, 23))
            e = json.loads((out / "events.json").read_text())
            self.assertEqual(e["exdiv"]["tpex"]["rows"], {"5289": [["2027-01-05", "權息", 2.5]]})   # 櫃買失敗：沿用
            self.assertEqual(e["exdiv"]["tpex"]["asOf"], "2026-12-22")
            self.assertFalse(r.items["tpex_exdiv"]["ok"])


class RunHealth(unittest.TestCase):
    """v7.4：重複 / 週末排程略過、期交所被擋改用 FinMind、Yahoo 限流、減資逐檔、上市日期"""

    def test_plan_skips_duplicates_and_idle_weekends(self):
        T = lambda s: dt.datetime.fromisoformat(s).replace(tzinfo=fd.TPE)
        meta = {"fullAt": "2026-12-18T19:36:00+08:00", "generatedAt": "2026-12-18T19:36:00+08:00", "macroAt": "2026-12-19T05:46:00+08:00",
                "market": {"holidays": []}}
        self.assertEqual(fd.plan_mode("auto", T("2026-12-19T23:00"), meta)[0], "auto")              # 手動 / push 照做
        self.assertEqual(fd.plan_mode("smart", T("2026-12-19T05:50"), meta)[0], "skip")             # 4 分鐘前剛跑過
        self.assertEqual(fd.plan_mode("smart", T("2026-12-19T06:00"), meta)[0], "macro")
        # 週六 06:30 後第一次照跑（抓美股週五收盤），之後到週一 08:00 都略過
        self.assertNotEqual(fd.plan_mode("smart", T("2026-12-19T08:36"), meta)[0], "skip")
        after = {**meta, "macroAt": "2026-12-19T08:40:00+08:00"}
        for t in ("2026-12-19T08:55", "2026-12-20T02:00", "2026-12-21T07:59"):
            self.assertEqual(fd.plan_mode("smart", T(t), after)[0], "skip", t)
        # v7.6：週六、週日 09:00 後各再更新一次（重大訊息每天只公布前一天的，漏一天就補不回來）
        self.assertNotEqual(fd.plan_mode("smart", T("2026-12-19T09:47"), after)[0], "skip")
        sat = {**meta, "macroAt": "2026-12-19T09:50:00+08:00"}
        for t in ("2026-12-19T23:00", "2026-12-20T08:59"):
            self.assertEqual(fd.plan_mode("smart", T(t), sat)[0], "skip", t)
        self.assertNotEqual(fd.plan_mode("smart", T("2026-12-20T09:47"), sat)[0], "skip")
        self.assertEqual(fd.plan_mode("smart", T("2026-12-20T23:00"), {**meta, "macroAt": "2026-12-20T09:50:00+08:00"})[0], "skip")
        self.assertEqual(fd.plan_mode("smart", T("2026-12-21T09:30"), after)[0], "auto")
        self.assertEqual(fd.plan_mode("smart", T("2026-12-19T08:36"), None)[0], "smart")            # 取不到 meta：交給抓取步驟
        # 交易日收盤後該做完整更新時，即使剛跑過也照跑
        busy = {**meta, "fullAt": "2026-12-21T19:40:00+08:00", "generatedAt": "2026-12-22T16:20:00+08:00"}
        self.assertEqual(fd.plan_mode("smart", T("2026-12-22T16:25"), busy)[0], "full")

    def test_plan_cli_writes_github_output(self):
        with tempfile.TemporaryDirectory() as d:
            gho = Path(d) / "o"
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gho)}):
                self.assertEqual(fd.main(["--plan", "--mode", "auto", "--out", str(Path(d) / "x")]), 0)
            self.assertIn("mode=auto", gho.read_text())
            self.assertFalse((Path(d) / "x").exists())                              # 只決定，不輸出資料

    def test_option_expiry_codes(self):
        self.assertEqual(fd._opt_expiry("202612F3"), dt.date(2026, 12, 18))         # 第 3 個週五
        self.assertEqual(fd._opt_expiry("202612W4"), dt.date(2026, 12, 23))         # 第 4 個週三
        self.assertEqual(fd._opt_expiry("202701"), dt.date(2027, 1, 20))            # 月選：第 3 個週三
        self.assertIsNone(fd._opt_expiry("202612W6"))
        self.assertIsNone(fd._opt_expiry("202611/202612"))

    def test_pcr_from_finmind_matches_taifex_method(self):
        rows = [
            # 12/18 到期的週五週選：計入成交量、不計未平倉（期交所公布的是結算後的未平倉）
            {"date": "2026-12-18", "contract_date": "202612F3", "call_put": "call", "volume": 266766, "open_interest": 108556, "trading_session": "position"},
            {"date": "2026-12-18", "contract_date": "202612F3", "call_put": "put", "volume": 249529, "open_interest": 75521, "trading_session": "position"},
            {"date": "2026-12-18", "contract_date": "202701", "call_put": "call", "volume": 50295, "open_interest": 80626, "trading_session": "position"},
            {"date": "2026-12-18", "contract_date": "202701", "call_put": "put", "volume": 25017, "open_interest": 30645, "trading_session": "position"},
            {"date": "2026-12-18", "contract_date": "202701", "call_put": "call", "volume": 139095, "open_interest": 0, "trading_session": "after_market"},
            {"date": "2026-12-18", "contract_date": "202701", "call_put": "put", "volume": 132196, "open_interest": 0, "trading_session": "after_market"},
        ]

        class Tx:
            finmind_requests = 0

            def get_json(self, url, params=None, kind="public"):
                return {"status": 200, "data": rows}
        self.assertEqual(fd.pcr_from_finmind(Tx(), "2026-12-18"), (38.01, 89.17))

    def test_derivs_fall_back_to_finmind_when_taifex_blocked(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            (out / "market.json").write_text(json.dumps({"asOf": {"twse": "2026-12-18"}}))
            calls = []

            class Tx:
                finmind_requests = 0

                def get_json(self, url, params=None, kind="public"):
                    calls.append((params or {}).get("dataset") or url.rsplit("/", 1)[-1])
                    if "taifex" in url:
                        raise RuntimeError("回應不是 JSON（/v1/PutCallRatio，0 字元，開頭：''）")
                    if params["dataset"] == "TaiwanFuturesInstitutionalInvestors":
                        return {"status": 200, "data": [
                            {"date": dd, "institutional_investors": who, "long_open_interest_balance_volume": lo,
                             "short_open_interest_balance_volume": sh}
                            for dd in ("2026-12-17", "2026-12-18")
                            for who, lo, sh in (("外資", 3820, 108451 if dd == "2026-12-18" else 100000), ("投信", 103940, 3391), ("自營商", 1688, 3859))]}
                    return {"status": 200, "data": [
                        {"date": "2026-12-18", "contract_date": "202701", "call_put": cp, "volume": v, "open_interest": oi, "trading_session": "position"}
                        for cp, v, oi in (("call", 100, 200), ("put", 50, 100))]}
            r = fd.SourceReport()
            items = {i["key"]: i for i in fd.fetch_derivs(Tx(), r, out)}
            self.assertEqual(items["fut_oi"]["value"], 3820 - 108451)
            self.assertEqual(items["fut_oi"]["change"], -8451)
            self.assertEqual(items["fut_oi"]["trust"], 103940 - 3391)
            self.assertEqual(items["fut_oi"]["source"], "FinMind（期交所）")
            self.assertEqual((items["pcr"]["value"], items["pcr"]["vol"]), (50.0, 50.0))
            self.assertTrue(r.items["taifex_fut_inst"]["ok"] and r.items["taifex_pcr"]["ok"])
            self.assertIn("改用 FinMind", r.items["taifex_pcr"]["note"])
            # 同一天已經算過 P/C：不再抓 1.4 MB 的選擇權日成交
            (out / "macro_hist.json").write_text(json.dumps({"items": {"pcr": items["pcr"]["hist"], "fut_oi": items["fut_oi"]["hist"]}}))
            calls.clear()
            fd.fetch_derivs(Tx(), fd.SourceReport(), out)
            self.assertNotIn("TaiwanOptionDaily", calls)
            # 額度用完：不用 FinMind，沿用上一份卡片
            (out / "macro.json").write_text(json.dumps({"items": [items["fut_oi"]]}))
            again = fd.fetch_derivs(Tx(), fd.SourceReport(), out, use_finmind=False)
            self.assertIn("fut_oi", [i["key"] for i in again])

    def test_derivs_use_finmind_when_taifex_is_a_day_late(self):
        """期交所 OpenAPI 有回應、但還沒有當天資料（2026-12-28 晚上仍是 12/24）→ 當天用 FinMind；補上後以期交所為準"""
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            (out / "market.json").write_text(json.dumps({"asOf": {"twse": "2026-12-28"}}))
            days = [f"2026-{m:02d}-{x:02d}" for m in (8, 9, 10) for x in range(1, 28)] + ["2026-12-24"]
            hist = {"fut_oi": {"dates": days, "close": [-98603.0] * len(days)}, "pcr": {"dates": ["2026-12-24"], "close": [59.95]}}
            (out / "macro_hist.json").write_text(json.dumps({"items": hist}))
            calls, official = [], ["20261224"]

            class Tx:
                finmind_requests = 0

                def get_json(self, url, params=None, kind="public"):
                    calls.append((params or {}).get("dataset"))
                    if url == fd.TAIFEX_PCR:
                        return [{"Date": official[0], "PutCallOIRatio%": "59.95", "PutCallVolumeRatio%": "125.24"}]
                    if "taifex" in url:
                        return [{"Date": official[0], "ContractCode": "臺股期貨", "Item": "外資及陸資", "OpenInterest(Net)": "-99484"}]
                    if params["dataset"] == "TaiwanFuturesInstitutionalInvestors":
                        return {"status": 200, "data": [{"date": "2026-12-28", "institutional_investors": "外資",
                                                         "long_open_interest_balance_volume": 1000, "short_open_interest_balance_volume": 91000}]}
                    return {"status": 200, "data": [
                        {"date": "2026-12-28", "contract_date": "202701", "call_put": cp, "volume": 1, "open_interest": oi, "trading_session": "position"}
                        for cp, oi in (("call", 200), ("put", 100))]}

            def run(**k):
                calls.clear()
                r = fd.SourceReport()
                items = {i["key"]: i for i in fd.fetch_derivs(Tx(), r, out, **k)}
                return r, items
            # 額度用完：照實顯示 12/24
            self.assertEqual([run(use_finmind=False)[1][k]["day"] for k in fd.DERIV_KEYS], ["2026-12-24"] * 2)
            r, items = run()
            self.assertEqual([(items[k]["day"], items[k]["value"]) for k in fd.DERIV_KEYS], [("2026-12-28", -90000), ("2026-12-28", 50.0)])
            self.assertEqual(items["pcr"]["source"], "FinMind（期交所）")
            self.assertIn("只到 2026-12-24", r.items["taifex_pcr"]["note"])
            # 已經有當天資料：不重抓，來源仍照實標示
            (out / "macro_hist.json").write_text(json.dumps({"items": {k: items[k]["hist"] for k in fd.DERIV_KEYS}}))
            _, items = run()
            self.assertEqual([c for c in calls if c], [])
            self.assertEqual([items[k]["source"] for k in fd.DERIV_KEYS], ["FinMind（期交所）"] * 2)
            # 期交所補上當天 → 換成官方數字
            official[0] = "20261228"
            _, items = run()
            self.assertEqual([(items[k]["value"], items[k]["source"]) for k in fd.DERIV_KEYS], [(-99484, "期交所"), (59.95, "期交所")])

    def test_taifex_asks_for_json_only(self):
        """期交所 OpenAPI 依 Accept 決定格式：預設的 Accept 會拿到 CSV"""
        tx = fd.HttpTransport(None)
        seen = {}

        def fake_get(url, headers=None, **k):
            seen.update(headers or {})
            return b"[]"
        tx._get = fake_get
        tx.get_json(fd.TAIFEX_PCR, kind="json")
        self.assertEqual(seen.get("Accept"), "application/json")

    def test_non_json_error_shows_response_head(self):
        with self.assertRaises(RuntimeError) as cm:
            fd._loads("<html><body>Access Denied</body></html>", "https://openapi.taifex.com.tw/v1/PutCallRatio?x=1")
        self.assertIn("/v1/PutCallRatio", str(cm.exception))
        self.assertIn("Access Denied", str(cm.exception))
        self.assertNotIn("x=1", str(cm.exception))

    def test_yahoo_429_switches_host(self):
        seen = []

        class Tx:
            def get_json(self, url, params=None, kind="public"):
                seen.append(url.split("/")[2])
                if "query1." in url:
                    raise RuntimeError("GET failed: /v8/finance/chart/%5EVIX (HTTP Error 429: Too Many Requests)")
                return {"chart": {"result": [{"meta": {"regularMarketPrice": 16.0, "chartPreviousClose": 15.0, "regularMarketTime": 1766100000,
                                                       "gmtoffset": -18000}, "timestamp": [1766000000, 1766100000],
                                              "indicators": {"quote": [{"close": [15.0, 16.0]}]}}]}}
        self.assertIsNotNone(fd.yahoo(Tx(), "^VIX"))
        self.assertEqual(seen, ["query1.finance.yahoo.com", "query2.finance.yahoo.com"])

    def test_stale_macro_cards_are_kept(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            (out / "macro.json").write_text(json.dumps({"items": [{"key": "vix", "value": 16}, {"key": "taiex", "value": 1}]}))
            got = fd.keep_prev_cards([{"key": "taiex", "value": 2}], out)
            self.assertEqual(got, [{"key": "taiex", "value": 2}, {"key": "vix", "value": 16, "stale": True}])

    def test_capital_reduction_queries_only_suspects(self):
        calls = []

        class Tx:
            finmind_requests = 0

            def get_json(self, url, params=None, kind="public"):
                calls.append(((params or {}).get("dataset"), (params or {}).get("data_id")))
                return {"status": 200, "data": []}
        prev = {"rows": {"3041": [["2025-01-05", 15.0, 10.0, "減資"]]}}
        r = fd.SourceReport()
        act = fd.fetch_corp_actions(Tx(), r, dt.date(2026, 12, 18), prev, [])
        self.assertNotIn(("TaiwanStockCapitalReductionReferencePrice", None), calls)       # 不再做必定 400 的全市場查詢
        self.assertEqual(act["rows"]["3041"], [["2025-01-05", 15.0, 10.0, "減資"]])
        self.assertTrue(r.items["finmind_減資"]["ok"])
        calls.clear()
        fd.fetch_corp_actions(Tx(), fd.SourceReport(), dt.date(2026, 12, 18), prev, ["7610"])
        self.assertIn(("TaiwanStockCapitalReductionReferencePrice", "7610"), calls)

    def test_listing_dates_and_search_codes(self):
        got = fd.parse_companies([{"公司代號": "7610", "上市日期": "20250909"}, {"SecuritiesCompanyCode": "5289", "DateOfListing": "20131127"},
                                  {"公司代號": "1234", "上市日期": ""}])
        self.assertEqual(got, {"7610": ["2025-09-09"], "5289": ["2013-11-27"]})
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "companies.json").write_text(json.dumps({"rows": got}))
            sc = fd.add_company_cols(fd.add_company_cols({"cols": ["code"], "rows": [["7610"], ["2330"]]}, Path(d)), Path(d))
            self.assertEqual(sc, {"cols": ["code", "listed"], "rows": [["7610", "2025-09-09"], ["2330", None]]})
        # 搜尋清單的代號規則不能被注意股的規則覆蓋（特別股、ETF）
        self.assertTrue(fd.STOCK_CODE.fullmatch("2881A") and fd.STOCK_CODE.fullmatch("00981A"))
        self.assertFalse(fd.ALERT_CODE.fullmatch("037648"))


class MergeHist(unittest.TestCase):
    """macro_hist：舊檔沒有附帶序列也能合併；新的日子補 None 以外的值"""

    def test_extra_series_backward_compatible(self):
        old = {"dates": ["2026-11-18", "2026-11-19"], "close": [150.0, 151.0]}
        m = fd._merge_hist(old, {"2026-11-20": 152.0}, {"calls": {"2026-11-20": 6000}})
        self.assertEqual(m["dates"], ["2026-11-18", "2026-11-19", "2026-11-20"])
        self.assertEqual(m["calls"], [None, None, 6000])
        m2 = fd._merge_hist({**m, "label": "x"}, {"2026-11-21": 153.0})          # 沒給 extra：保留舊的附帶序列
        self.assertEqual(m2["calls"], [None, None, 6000, None])
        self.assertNotIn("label", m2)


class CorpActionsDedupe(unittest.TestCase):
    """FinMind 的面額變更也列在「分割」：同日同參考價只能留一筆（國巨 2327、4763 曾被乘兩次因子）"""

    def test_same_event_in_two_datasets(self):
        class Tx:
            finmind_requests = 0

            def get_json(self, url, params=None, kind="public"):
                ds = params["dataset"]
                if ds == "TaiwanStockParValueChange":
                    return {"status": 200, "data": [{"date": "2025-08-25", "stock_id": "2327", "before_close": 546, "after_ref_close": 136.5}]}
                if ds == "TaiwanStockSplitPrice":
                    return {"status": 200, "data": [{"date": "2025-08-25", "stock_id": "2327", "before_price": 546, "after_price": 136.5},
                                                    {"date": "2026-01-05", "stock_id": "9999", "before_price": 100, "after_price": 50}]}
                return {"status": 200, "data": []}

        act = fd.fetch_corp_actions(Tx(), fd.SourceReport(), dt.date(2026, 11, 22), None)
        self.assertEqual(act["rows"]["2327"], [["2025-08-25", 136.5, 546.0, "變更面額"]])
        self.assertEqual(act["rows"]["9999"], [["2026-01-05", 50.0, 100.0, "分割"]])


class RefreshActions(unittest.TestCase):
    """非完整更新：只有「異常跳動、7 天內沒查過」時才補查股本變動；查過的記在 checked"""

    def test_due_only(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            (out / "stock").mkdir()
            days = [f"2025-01-{i:02d}" for i in range(1, 11)]
            close = [10, 10, 10, 10, 15, 15, 15, 15, 15, 15]
            (out / "stock" / "3041.json").write_text(json.dumps({"tables": {
                "price": {"cols": ["date", "close"], "rows": [[a, b] for a, b in zip(days, close)]}}}))
            (out / "actions.json").write_text(json.dumps({"rows": {}, "checked": {}}))
            calls = []

            class Tx:
                finmind_requests = 0

                def get_json(self, url, params=None, kind="public"):
                    calls.append(params)
                    return {"status": 200, "data": []}

            today = dt.date(2026, 11, 22)
            sizes = fd.refresh_actions(Tx(), fd.SourceReport(), out, ["3041"], today, force=False)
            self.assertIn("actions.json", sizes)
            self.assertEqual(json.loads((out / "actions.json").read_text())["checked"], {"3041": "2026-11-22"})
            n = len(calls)
            # 3 天後：查過了 → 不再花請求；8 天後：再查一次
            self.assertEqual(fd.refresh_actions(Tx(), fd.SourceReport(), out, ["3041"], today + dt.timedelta(days=3), force=False), {})
            self.assertEqual(len(calls), n)
            self.assertIn("actions.json", fd.refresh_actions(Tx(), fd.SourceReport(), out, ["3041"], today + dt.timedelta(days=8), force=False))
