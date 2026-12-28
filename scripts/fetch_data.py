#!/usr/bin/env python3
"""
台股儀表板 — 伺服器端資料抓取腳本 (GitHub Actions 執行)
=========================================================

為什麼需要這支腳本？
--------------------
GitHub Pages 是「純靜態」網站：放在網頁裡的任何東西（包含 API token）
都能被任何人用「檢視原始碼」看到。所以 FinMind token **絕對不能**
出現在網頁程式碼裡。

正確做法是：
  1. token 存在 GitHub → Settings → Secrets → `FINMIND_TOKEN`
  2. GitHub Actions 執行本腳本時，以「環境變數」取得 token（只存在於執行中的 runner）
  3. 本腳本在伺服器端抓資料，輸出成「不含 token 的」JSON 檔
  4. 網頁只讀這些 JSON → 瀏覽器永遠看不到 token

順帶好處：伺服器端沒有 CORS 限制，可以直接抓證交所 / 櫃買 / Yahoo。

輸出檔案（--out 目錄下；★ = 逐日或逐週累積，來源只給最新一期，遺失就補不回來）
--------------------------------------------------------------------------
  每次開頁都載入
    meta.json           產生時間、各資料源狀態、追蹤清單、開休市、每個檔案的大小
    stocks.json         全市場股票清單（代號 / 名稱 / 市場 / 產業）→ 搜尋用
    market.json         全市場當日行情 + 本益比 + 三大法人（上市 + 上櫃）
    quotes.json         追蹤清單盤中報價（Yahoo，約延遲 20 分鐘）
    macro.json          總經卡片：指數、匯率、利率、擔保維持率、期貨未平倉…
    actions.json        減資 / 變更面額 / 分割（還原股價用）
    alerts.json       ★ 注意 / 處置股（注意紀錄保留 30 天）
    datasets.json       資料集規格（從 assets/ 複製，網頁即時查詢時共用）
  開個股頁才載入
    stock/<代號>.json   追蹤清單個股完整資料（FinMind）
    holders.json      ★ 千張大戶（追蹤清單，每週一筆）
    sbl.json            借券賣出餘額（追蹤清單，近 120 個交易日）
    news.json         ★ 重大訊息（追蹤清單，30 天）；news_all.json ★ 其他公司（只有主旨）
    events.json         除權息預告、股東會日期
  點開才載入
    macro_hist.json     總經約一年日線
    screen.json         全市場選股資料（併入 holders_all.json ★、sbl_all.json 的欄位）
    us/…                美股總覽、個股、S&P 500 選股（us_data.py、us_screen.py）
  只給下次執行用
    companies.json      上市櫃公司基本資料（股本、上市日期）
  overview.json、backtest.json、checks.json 由之後執行的 scripts/build_overview.mjs 產生。

某個來源失敗時一律沿用上一份的那一部分、日期照實標示，不用空白或 0 蓋掉（見 restore_previous()）。

只用 Python 標準函式庫，不需 pip install。

使用方式
--------
  # 正式抓取（token 從環境變數讀取，沒有 token 也能跑，只是額度較低）
  FINMIND_TOKEN=xxx python scripts/fetch_data.py --out _site/data

  # 離線模式：用 tests/fixtures 的假資料產生網站資料（本機預覽 / 測試用）
  python scripts/fetch_data.py --out _site/data --fixtures tests/fixtures
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import http.client
import http.cookiejar
import io
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import us_data  # 美股（Yahoo + SEC EDGAR）
import us_screen  # 美股選股（S&P 500）

# ──────────────────────────────────────────────────────────────────────
# 常數設定
# ──────────────────────────────────────────────────────────────────────
TPE = ZoneInfo("Asia/Taipei")            # 所有日期以台北時間為準（用 UTC 的話，台北 08:00 前會差一天）
REPO_ROOT = Path(__file__).resolve().parent.parent

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
TWSE_OPENAPI = "https://openapi.twse.com.tw/v1"
TWSE_T86 = "https://www.twse.com.tw/rwd/zh/fund/T86"     # 三大法人（OpenAPI 沒有個股版本）
# 上市行情、本益比：證交所網站收盤後當天就有；OpenAPI 的同名資料要隔天才更新（2026-12-24 19:34 仍是 12/23）→ 只當備援
TWSE_DAY_ALL = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY_ALL?response=json"            # 雖然寫 json，實際回傳 CSV
TWSE_PE_ALL = "https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d"
TWSE_HOLIDAYS = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule"      # 可用 date 指定年份；OpenAPI 只給一個年度
TPEX_OPENAPI = "https://www.tpex.org.tw/openapi/v1"
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"
# 期交所行情網站（mis.taifex.com.tw）的報價 API：網站本身用的 JSON 介面，夜盤進行中也有盤中價。
# 非正式公開 API，格式可能改變 → 解析失敗時改用 FinMind 已收盤的夜盤資料
TAIFEX_QUOTES = "https://mis.taifex.com.tw/futures/api/getQuoteList"
TAIFEX_NIGHT_BODY = {"MarketType": "1", "SymbolType": "F", "KindID": "1", "CID": "TXF", "ExpireMonth": "",
                     "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"}   # MarketType 1 = 盤後（夜盤）

HTTP_TIMEOUT = 25           # 秒；GitHub runner 連台灣站台偶爾較慢
FINMIND_WORKERS = 4         # FinMind 同時連線數。太高會被限流，4 是保守值
TWSE_GAP_SEC = 1.2          # 證交所 www 站有防爬（短時間大量請求會封 IP），每次請求間隔
USER_AGENT = "tw-stock-dashboard/6 (+https://github.com/tingchen0329/tw-stock-dashboard)"
# SEC EDGAR 規定 User-Agent 要有聯絡方式（https://www.sec.gov/os/accessing-edgar-data）
# 可用環境變數覆寫（GitHub → Settings → Secrets and variables → Actions → Variables → SEC_USER_AGENT）
# SEC 會拒絕看起來不像真實聯絡方式的 User-Agent（HTTP 403），建議填「名稱 + 你的 email」
SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT", "").strip() or "tw-stock-dashboard tingchen0329@users.noreply.github.com"


# ──────────────────────────────────────────────────────────────────────
# 小工具
# ──────────────────────────────────────────────────────────────────────
def now_tpe() -> dt.datetime:
    return dt.datetime.now(TPE)


def log(msg: str) -> None:
    """輸出到 GitHub Actions log。注意：任何地方都不可印出 token。"""
    print(f"[{now_tpe():%H:%M:%S}] {msg}", flush=True)


def to_num(v: Any) -> float | None:
    """
    把官方 API 的各種數字字串轉成 float。
    證交所 / 櫃買常見格式："1,234.50"、"+5.00"、"-3"、"--"、""、"X0.00"（X 表示除權息）。
    無法解析時回傳 None（前端顯示 N/A），絕不猜數字。
    """
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("X", "").replace("+", "")
    if s in ("", "-", "--", "---", "N/A", "NaN", "null"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def roc_to_iso(s: Any) -> str | None:
    """民國日期轉西元：'1151019' 或 '115/10/19' → '2026-10-19'。已是西元格式就直接回傳。"""
    if not s:
        return None
    t = str(s).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        return t
    if re.fullmatch(r"\d{8}", t):                       # 20261019
        return f"{t[:4]}-{t[4:6]}-{t[6:]}"
    m = re.fullmatch(r"(\d{2,3})/?(\d{2})/?(\d{2})", t)  # 1151019 或 115/10/19
    if m:
        return f"{int(m.group(1)) + 1911:04d}-{m.group(2)}-{m.group(3)}"
    return None


def positive(v: float | None) -> float | None:
    """本益比 / 股價淨值比：虧損公司官方填 0，0 倍沒有意義 → 當作缺資料（網頁顯示 N/A）"""
    return v if v is not None and v > 0 else None


def pick(row: dict, *keys: str) -> Any:
    """
    依序嘗試多個欄位名稱，回傳第一個存在的值。
    官方 OpenAPI 偶爾改欄位名稱（尤其櫃買），用候選清單提高韌性。
    """
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return row[k]
    return None


def round_or_none(v: float | None, nd: int = 2) -> float | None:
    return None if v is None else round(v, nd)


# ──────────────────────────────────────────────────────────────────────
# 傳輸層：正式環境用 HTTP，測試 / 本機預覽用 fixtures
# 同一套解析程式碼跑在兩種傳輸上 → 測試驗證的就是正式邏輯
# ──────────────────────────────────────────────────────────────────────
class QuotaExceeded(Exception):
    """FinMind 回傳 HTTP 402：本小時額度用完。遇到就停止後續 FinMind 請求。"""


class HttpTransport:
    def __init__(self, finmind_token: str | None):
        # token 只存在記憶體；只放進 HTTP header，不放進 URL（URL 會出現在各種 log 裡）
        self._token = finmind_token or None
        self._twse_lock = threading.Lock()
        self._twse_last = 0.0
        self._sec_lock = threading.Lock()
        # 保留 cookie：證交所的轉址要帶 cookie 才會停止（FinMind token 只放 header，不受影響）
        urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())))
        self._sec_last = 0.0
        self.finmind_requests = 0

    def _get(self, url: str, headers: dict | None = None, retries: int = 2, data: bytes | None = None) -> bytes:
        """GET（或帶 data 時 POST），在 429 / 5xx / 網路錯誤時指數退避重試。402 直接拋出 QuotaExceeded。"""
        hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json,text/csv,*/*"}
        hdrs.update(headers or {})
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            try:
                req = urllib.request.Request(url, headers=hdrs, data=data)
                with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                    return resp.read()
            except urllib.error.HTTPError as e:
                if e.code == 402:
                    raise QuotaExceeded("FinMind quota exceeded (HTTP 402)") from None
                last_err = e
                # 307：證交所網站流量大時先設 cookie 再轉址，沒有 cookie 會一直轉址（2026-11-22 擔保維持率實際發生）
                # 5xx 一律重試：櫃買在 Cloudflare 後面，主機暫時連不上時回 520～525（2026-12 三天約 25 次）
                if e.code not in (307, 429) and e.code < 500:
                    break
                # 429：照伺服器的 Retry-After 等（最多 20 秒）；Yahoo 被限流時常一次全部失敗（2026-12 九次）
                ra = to_num(e.headers.get("Retry-After")) if e.code == 429 and e.headers else None
                if ra and attempt < retries:
                    time.sleep(min(ra, 20))
                    continue
            # http.client.HTTPException 涵蓋 IncompleteRead：伺服器回應到一半斷線
            # （實例 2026-10-20：櫃買法人資料 840 KB 只收到 589 KB）→ 一樣重試
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError) as e:
                last_err = e
            time.sleep(1.5 * (2 ** attempt))
        # 錯誤訊息只含 URL 路徑，不含 header（header 裡才有 token）
        raise RuntimeError(f"{'POST' if data else 'GET'} failed: {urllib.parse.urlsplit(url).path} ({last_err})")

    def _sec_wait(self) -> None:
        """SEC 規定每秒最多 10 個請求 → 每次間隔至少 0.12 秒（多執行緒共用）"""
        with self._sec_lock:
            wait = 0.12 - (time.monotonic() - self._sec_last)
            if wait > 0:
                time.sleep(wait)
            self._sec_last = time.monotonic()

    def _twse_wait(self) -> None:
        """證交所 www 站有防爬：同一時間只放行一個請求，且與上次間隔 TWSE_GAP_SEC"""
        with self._twse_lock:
            wait = TWSE_GAP_SEC - (time.monotonic() - self._twse_last)
            if wait > 0:
                time.sleep(wait)
            self._twse_last = time.monotonic()

    def get_text(self, url: str, kind: str = "public") -> str:
        headers = {}
        if kind == "sec":
            self._sec_wait()
            headers["User-Agent"] = SEC_USER_AGENT
        elif kind == "twse_www":
            self._twse_wait()
        return self._get(url, headers).decode("utf-8-sig")

    def get_json(self, url: str, params: dict | None = None, kind: str = "public") -> Any:
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        headers = {}
        if kind == "finmind":
            self.finmind_requests += 1
            if self._token:
                headers["Authorization"] = f"Bearer {self._token}"
        elif kind == "sec":
            self._sec_wait()
            headers["User-Agent"] = SEC_USER_AGENT
        elif kind == "json":
            # 期交所 OpenAPI 依 Accept 決定格式：預設的「json,text/csv,*/*」在 GitHub 機房會拿到 CSV
            # （2026-12-10 起每次「回應不是 JSON」，錯誤訊息顯示開頭是「日期,商品名稱,身份別…」）→ 只要 JSON
            headers["Accept"] = "application/json"
        elif kind == "twse_www":
            self._twse_wait()
        return _loads(self._get(url, headers).decode("utf-8-sig"), url)

    def post_json(self, url: str, body: dict) -> Any:
        """POST JSON（期交所行情 API 用）。Origin / Referer 比照期交所網站本身送出的請求"""
        origin = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(url))
        headers = {"Content-Type": "application/json;charset=UTF-8", "Origin": origin, "Referer": origin + "/futures/"}
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        return json.loads(self._get(url, headers, data=data).decode("utf-8-sig"))


def _loads(text: str, url: str) -> Any:
    """json.loads；不是 JSON 時錯誤訊息附上回應開頭（被擋時常是 HTML 錯誤頁或空白），方便判斷原因"""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        head = re.sub(r"\s+", " ", text[:80]).strip()
        raise RuntimeError(f"回應不是 JSON（{urllib.parse.urlsplit(url).path}，{len(text)} 字元，開頭：{head!r}）") from None


class FixtureTransport:
    """
    離線傳輸：把 (網址, 參數) 對應到 tests/fixtures/ 底下的檔案。
    檔名規則見 fixture_name()。找不到 fixture 就當作該來源失敗（測試失敗路徑用）。
    """

    def __init__(self, fixture_dir: Path):
        self.dir = fixture_dir
        self.finmind_requests = 0

    @staticmethod
    def fixture_name(url: str, params: dict | None) -> str:
        p = params or {}
        if url.startswith(FINMIND_URL):
            parts = [p.get("dataset", ""), p.get("data_id", "")]
            return "finmind_" + "_".join(x for x in parts if x).replace(" ", "-") + ".json"
        if url.startswith(YAHOO_CHART):
            sym = urllib.parse.unquote(url[len(YAHOO_CHART):]).replace("^", "IDX_").replace("=", "_")
            return f"yahoo_{sym}.json"
        if url.startswith(TWSE_T86):
            return f"twse_T86_{p.get('date', '')}.json"
        path = urllib.parse.urlsplit(url).path.strip("/").replace("/", "_")
        return f"{path}.json"

    def get_json(self, url: str, params: dict | None = None, kind: str = "public") -> Any:
        if kind == "finmind":
            self.finmind_requests += 1
        f = self.dir / self.fixture_name(url, params)
        if not f.exists():
            raise RuntimeError(f"no fixture: {f.name}")
        return json.loads(f.read_text("utf-8"))

    def get_text(self, url: str, kind: str = "public") -> str:
        f = self.dir / self.fixture_name(url, None).removesuffix(".json")
        if not f.exists():
            raise RuntimeError(f"no fixture: {f.name}")
        return f.read_text("utf-8-sig")

    def post_json(self, url: str, body: dict) -> Any:
        f = self.dir / f"taifex_quotes_{body.get('MarketType', '')}.json"
        if not f.exists():
            raise RuntimeError(f"no fixture: {f.name}")
        return json.loads(f.read_text("utf-8"))


# ──────────────────────────────────────────────────────────────────────
# 資料源狀態紀錄：每個來源成功與否、筆數、耗時 → 寫進 meta.json
# 網頁會顯示這份報告，一眼看出是哪個來源失敗
# ──────────────────────────────────────────────────────────────────────
class SourceReport:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self._lock = threading.Lock()

    def run(self, name: str, fn: Callable[[], Any], count: Callable[[Any], int] = len) -> Any:
        t0 = time.monotonic()
        try:
            result = fn()
            rows = count(result) if result is not None else 0
            entry = {"ok": rows > 0, "rows": rows}
            if rows == 0:
                entry["note"] = "回應成功但解析出 0 筆（可能是非交易日或欄位名稱變更）"
        except QuotaExceeded:
            raise
        except Exception as e:  # 單一來源失敗不能拖垮整次執行
            result, entry = None, {"ok": False, "rows": 0, "note": str(e)[:200]}
        entry["ms"] = int((time.monotonic() - t0) * 1000)
        with self._lock:
            self.items[name] = entry
        log(f"{'OK ' if entry['ok'] else 'ERR'} {name:<16} rows={entry['rows']:<5} {entry['ms']}ms {entry.get('note', '')}")
        return result


# ──────────────────────────────────────────────────────────────────────
# 全市場資料：證交所 / 櫃買（免 token，伺服器端無 CORS 問題）
# ──────────────────────────────────────────────────────────────────────
QUOTE_COLS = ["close", "change", "open", "high", "low", "volume"]
VALUE_COLS = ["pe", "pb", "yield"]
INST_COLS = ["foreign", "trust", "dealer", "inst"]
MARKET_COLS = QUOTE_COLS + VALUE_COLS + INST_COLS


def rows_date(rows: Any) -> str | None:
    """官方表格的資料日期：第一筆有日期的列（各來源更新時間不同，日期要各自記錄）"""
    for r in rows if isinstance(rows, list) else []:
        d = roc_to_iso(pick(r, "Date", "日期", "資料日期")) if isinstance(r, dict) else None
        if d:
            return d
    return None


def parse_twse_quotes(rows: list[dict]) -> tuple[dict[str, dict], str | None]:
    """證交所 STOCK_DAY_ALL → {代號: {close, change, ...}}。volume 單位：股。"""
    out, as_of = {}, None
    for r in rows or []:
        code = str(pick(r, "Code", "證券代號") or "").strip()
        if not code:
            continue
        as_of = as_of or roc_to_iso(pick(r, "Date", "日期"))
        out[code] = {
            "name": pick(r, "Name", "證券名稱"),
            "close": to_num(pick(r, "ClosingPrice", "收盤價")),
            "change": to_num(pick(r, "Change", "漲跌價差")),
            "open": to_num(pick(r, "OpeningPrice", "開盤價")),
            "high": to_num(pick(r, "HighestPrice", "最高價")),
            "low": to_num(pick(r, "LowestPrice", "最低價")),
            "volume": to_num(pick(r, "TradeVolume", "成交股數")),
        }
    return out, as_of


def parse_twse_valuation(rows: list[dict]) -> dict[str, dict]:
    """證交所 BWIBBU_ALL → 本益比 / 股價淨值比 / 殖利率。虧損公司 PE 為空字串 → None。"""
    out = {}
    for r in rows or []:
        code = str(pick(r, "Code", "證券代號") or "").strip()
        if code:
            out[code] = {
                "pe": positive(to_num(pick(r, "PEratio", "本益比"))),
                "pb": positive(to_num(pick(r, "PBratio", "股價淨值比"))),
                "yield": to_num(pick(r, "DividendYield", "殖利率(%)")),
            }
    return out


def fetch_twse_quotes(tx) -> tuple[dict[str, dict], str | None]:
    """上市行情：先用證交所網站（CSV，欄名是中文），失敗才用晚一天的 OpenAPI"""
    try:
        got = parse_twse_quotes(list(csv.DictReader(io.StringIO(tx.get_text(TWSE_DAY_ALL, kind="twse_www")))))
        if got[0] and got[1]:
            return got
    except RuntimeError as e:
        log(f"證交所網站的行情取不到，改用 OpenAPI：{str(e)[:120]}")
    return parse_twse_quotes(tx.get_json(f"{TWSE_OPENAPI}/exchangeReport/STOCK_DAY_ALL"))


def fetch_twse_valuation(tx) -> tuple[dict[str, dict], str | None]:
    """上市本益比 / 股價淨值比 / 殖利率：先用證交所網站，失敗才用晚一天的 OpenAPI"""
    try:
        p = tx.get_json(TWSE_PE_ALL, {"response": "json", "selectType": "ALL"}, kind="twse_www")
        got = parse_twse_valuation([dict(zip(p["fields"], r)) for r in p["data"]])
        if got and roc_to_iso(p.get("date")):
            return got, roc_to_iso(p["date"])
    except (RuntimeError, KeyError, TypeError) as e:
        log(f"證交所網站的本益比取不到，改用 OpenAPI：{str(e)[:120]}")
    rows = tx.get_json(f"{TWSE_OPENAPI}/exchangeReport/BWIBBU_ALL")
    return parse_twse_valuation(rows), rows_date(rows)


def parse_t86(payload: dict) -> dict[str, dict]:
    """
    證交所 T86 三大法人（rwd JSON：fields + data 二維陣列）。
    依「欄位名稱」找位置而不是寫死 index，證交所調整欄位順序時不會整個錯位。
    單位：股。外資 = 外陸資(不含外資自營商) + 外資自營商。
    """
    if not payload or payload.get("stat") != "OK":
        return {}
    fields = [str(f).strip() for f in payload.get("fields") or []]

    def idx(name: str, exclude: tuple[str, ...] = ()) -> int | None:
        """先找「完全相同」的欄名；找不到才用「包含」比對，並排除易混淆欄位。"""
        if name in fields:
            return fields.index(name)
        for i, f in enumerate(fields):
            if name in f and not any(x in f for x in exclude):
                return i
        return None

    i_code = idx("證券代號")
    i_fx = idx("外陸資買賣超股數")
    i_fxd = idx("外資自營商買賣超股數")
    i_trust = idx("投信買賣超股數")
    # 注意：「外資自營商買賣超股數」也包含「自營商買賣超股數」字樣，必須排除，
    # 另外「(自行買賣)」「(避險)」是自營商的子項目，要的是合計欄
    i_dealer = idx("自營商買賣超股數", exclude=("外資", "自行", "避險"))
    i_total = idx("三大法人買賣超股數")
    if i_code is None or i_total is None:
        return {}
    out = {}
    for row in payload.get("data") or []:
        code = str(row[i_code]).strip()
        g = lambda i: to_num(row[i]) if i is not None and i < len(row) else None
        foreign = (g(i_fx) or 0) + (g(i_fxd) or 0) if i_fx is not None else None
        out[code] = {"foreign": foreign, "trust": g(i_trust), "dealer": g(i_dealer), "inst": g(i_total)}
    return out


def fetch_t86(tx, today: dt.date) -> tuple[dict, str | None]:
    """T86 只能查單日：從今天往回找最近一個有資料的交易日（最多 7 天）。"""
    for back in range(0, 8):
        d = today - dt.timedelta(days=back)
        if d.weekday() >= 5:      # 週末跳過，少打幾次證交所
            continue
        try:
            payload = tx.get_json(TWSE_T86, {"date": d.strftime("%Y%m%d"),
                                             "selectType": "ALLBUT0999", "response": "json"},
                                  kind="twse_www")
        except RuntimeError:
            continue
        parsed = parse_t86(payload)
        if parsed:
            return parsed, d.isoformat()
    return {}, None


def parse_tpex_quotes(rows: list[dict]) -> tuple[dict[str, dict], str | None]:
    """櫃買上櫃行情。欄位名稱以候選清單比對（櫃買 OpenAPI 文件與實際回應曾不一致）。"""
    out, as_of = {}, None
    for r in rows or []:
        code = str(pick(r, "SecuritiesCompanyCode", "Code", "代號") or "").strip()
        if not code:
            continue
        as_of = as_of or roc_to_iso(pick(r, "Date", "資料日期"))
        out[code] = {
            "name": pick(r, "CompanyName", "Name", "名稱"),
            "close": to_num(pick(r, "Close", "ClosingPrice", "收盤")),
            "change": to_num(pick(r, "Change", "漲跌")),
            "open": to_num(pick(r, "Open", "OpeningPrice", "開盤")),
            "high": to_num(pick(r, "High", "HighestPrice", "最高")),
            "low": to_num(pick(r, "Low", "LowestPrice", "最低")),
            "volume": to_num(pick(r, "TradingShares", "TradeVolume", "TradingVolume", "成交股數")),
        }
    return out, as_of


def parse_tpex_valuation(rows: list[dict]) -> dict[str, dict]:
    out = {}
    for r in rows or []:
        code = str(pick(r, "SecuritiesCompanyCode", "Code", "股票代號") or "").strip()
        if code:
            out[code] = {
                "pe": positive(to_num(pick(r, "PriceEarningRatio", "PEratio", "本益比"))),
                "pb": positive(to_num(pick(r, "PriceBookRatio", "PBratio", "股價淨值比"))),
                "yield": to_num(pick(r, "YieldRatio", "DividendYield", "殖利率")),
            }
    return out


def parse_tpex_inst(rows: list[dict]) -> dict[str, dict]:
    """
    櫃買三大法人（best-effort）。櫃買沒有穩定公開的欄位文件，
    這裡用「欄位名稱關鍵字」判斷：含 Foreign/外資 且含 Net/Diff/買賣超 → 外資淨額，依此類推。
    解析不到時回傳空 dict，追蹤清單內的上櫃股仍有 FinMind 法人資料可用。
    """
    out = {}
    for r in rows or []:
        code = str(pick(r, "SecuritiesCompanyCode", "Code", "代號") or "").strip()
        if not code:
            continue
        rec: dict[str, float | None] = {"foreign": None, "trust": None, "dealer": None, "inst": None}
        for k, v in r.items():
            kl = k.lower()
            if not any(t in kl for t in ("net", "diff", "difference", "買賣超")):
                continue
            n = to_num(v)
            if ("foreign" in kl or "外資" in k) and "dealer" not in kl and rec["foreign"] is None:
                rec["foreign"] = n
            elif ("investmenttrust" in kl or "投信" in k) and rec["trust"] is None:
                rec["trust"] = n
            elif ("dealer" in kl or "自營" in k) and "foreign" not in kl and rec["dealer"] is None:
                rec["dealer"] = n
            elif ("total" in kl or "三大法人" in k) and rec["inst"] is None:
                rec["inst"] = n
        if any(v is not None for v in rec.values()):
            out[code] = rec
    return out


def build_market(quotes: dict, valuation: dict, inst: dict) -> dict[str, list]:
    """合併成「欄位陣列」格式：{代號: [close, change, ...]}，比物件格式小約 60%。"""
    out = {}
    for code, q in quotes.items():
        v, i = valuation.get(code, {}), inst.get(code, {})
        merged = {**q, **v, **i}
        out[code] = [round_or_none(merged.get(c), 4) for c in MARKET_COLS]
    return out


def fetch_market(tx, report: SourceReport, out: Path, today: dt.date) -> dict:
    """
    全市場行情、本益比、三大法人（6 個來源平行抓）→ 寫 market.json，回傳 {twse, tpex, rows, asOf, names}。
    某個來源失敗時沿用上一份的那一部分，並保留它原本的日期（asOf）：
    以前會整份重寫，櫃買一失敗，約 900 檔上櫃股票的股價就從網站消失（2026-12-23、12-24 實際發生）。
    """
    prev = _read_json(out / "market.json") or {}
    prev_cols, prev_as = prev.get("cols") or MARKET_COLS, prev.get("asOf") or {}
    prev_list = {r[0]: r for r in (_read_json(out / "stocks.json") or {}).get("rows") or []}

    def old(market: str, cols: list[str]) -> dict[str, dict]:
        """上一份 market.json 中某市場的部分欄位 → {代號: {欄位: 值}}"""
        got = {}
        for code, row in (prev.get("rows") or {}).items():
            if (prev_list.get(code) or ["", "", ""])[2] != market:
                continue
            x = dict(zip(prev_cols, row))
            if any(x.get(c) is not None for c in cols):
                got[code] = {c: x.get(c) for c in cols}
        return got

    def tpex(path: str, parser: Callable[[Any], dict]) -> tuple[dict, str | None]:
        rows = tx.get_json(f"{TPEX_OPENAPI}/{path}")
        return parser(rows), rows_date(rows)

    jobs = {      # 名稱: (市場, 欄位, 上一份日期的鍵, 抓取函式)
        "twse_quotes": ("twse", QUOTE_COLS, "twse", lambda: fetch_twse_quotes(tx)),
        "twse_valuation": ("twse", VALUE_COLS, "twsePe", lambda: fetch_twse_valuation(tx)),
        "twse_inst": ("twse", INST_COLS, "inst", lambda: fetch_t86(tx, today)),
        "tpex_quotes": ("tpex", QUOTE_COLS, "tpex",
                        lambda: parse_tpex_quotes(tx.get_json(f"{TPEX_OPENAPI}/tpex_mainboard_quotes"))),
        "tpex_valuation": ("tpex", VALUE_COLS, "tpexPe", lambda: tpex("tpex_mainboard_peratio_analysis", parse_tpex_valuation)),
        "tpex_inst": ("tpex", INST_COLS, "tpexInst", lambda: tpex("tpex_3insti_daily_trading", parse_tpex_inst)),
    }
    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = {k: pool.submit(report.run, k, j[3], lambda r: len(r[0])) for k, j in jobs.items()}
        got = {k: f.result() or ({}, None) for k, f in futs.items()}
    data, as_of = {}, {}
    for name, (market, cols, key, _) in jobs.items():
        rows, date = got[name]
        # 沒抓到，或只拿到比上一份更舊的備援（例如證交所網站失敗、OpenAPI 晚一天）→ 沿用上一份，股價不可倒退
        prev_date = prev_as.get(key) or (prev_as.get(market) if cols is not QUOTE_COLS else None)
        if prev_date and (not rows or (date and date < (prev_as.get(key) or ""))):
            kept = old(market, cols)
            if kept:
                if cols is QUOTE_COLS:                          # 名稱給搜尋清單用（FinMind 清單沒有的新股票）
                    kept = {c: {**r, "name": prev_list[c][1]} for c, r in kept.items()}
                rows, date = kept, prev_date
                report.items[name]["note"] = f"{report.items[name].get('note', '')}；沿用 {date} 的資料".lstrip("；")
        data[name], as_of[key] = rows, date if rows else None
    rows = (build_market(data["twse_quotes"], data["twse_valuation"], data["twse_inst"])
            | build_market(data["tpex_quotes"], data["tpex_valuation"], data["tpex_inst"]))
    size = write_json(out / "market.json", {"asOf": as_of, "cols": MARKET_COLS, "rows": rows})
    return {"twse": data["twse_quotes"], "tpex": data["tpex_quotes"], "rows": rows, "asOf": as_of, "size": size}


# ──────────────────────────────────────────────────────────────────────
# FinMind：股票清單、總經、追蹤清單個股
# ──────────────────────────────────────────────────────────────────────
def finmind(tx, dataset: str, data_id: str | None = None, start: str | None = None) -> list[dict]:
    params = {"dataset": dataset}
    if data_id:
        params["data_id"] = data_id
    if start:
        params["start_date"] = start
    payload = tx.get_json(FINMIND_URL, params, kind="finmind")
    if payload.get("status") not in (200, None):
        raise RuntimeError(f"FinMind {dataset}: {payload.get('msg', 'status ' + str(payload.get('status')))}")
    return payload.get("data") or []


MARKET_CODE = {"twse": "twse", "tpex": "tpex", "emerging": "emerging"}
# 個股 / ETF 代號：4–6 碼數字，可帶一個英文字母（00679B 債券 ETF、00981A 主動式 ETF）。
# FinMind TaiwanStockInfo 另含 "Electronic"（電子類指數）等類股指數，搜尋時不需要
STOCK_CODE = re.compile(r"\d{4,6}[A-Z]?")


def build_stock_list(info_rows: list[dict], twse_q: dict, tpex_q: dict) -> list[list[str]]:
    """
    搜尋用全市場清單：[[代號, 名稱, 市場, 產業], ...]
    主要來源 FinMind TaiwanStockInfo（含產業別）；同一檔可能有多筆產業 → 只留第一筆。
    FinMind 失敗時，用證交所 / 櫃買行情的名稱補（沒有產業別）。

    市場別以「今天出現在哪個交易所的行情」為準：FinMind 的 type 可能停留在舊分類
    （實例：7610 聯友金屬已在上市創新板交易，FinMind 仍標「興櫃」）。
    """
    seen: dict[str, list[str]] = {}
    for r in info_rows:
        code = str(r.get("stock_id", "")).strip()
        name = str(r.get("stock_name", "")).strip()
        market = MARKET_CODE.get(str(r.get("type", "")).lower())
        if not STOCK_CODE.fullmatch(code) or not name or not market or code in seen:
            continue
        if code in twse_q:
            market = "twse"
        elif code in tpex_q:
            market = "tpex"
        seen[code] = [code, name, market, str(r.get("industry_category", "")).strip()]
    for quotes, market in ((twse_q, "twse"), (tpex_q, "tpex")):
        for code, q in quotes.items():
            if code not in seen and q.get("name"):
                seen[code] = [code, str(q["name"]).strip(), market, ""]
    return sorted(seen.values(), key=lambda r: r[0])


# CSV 中「像股票代號」的儲存格：2330、00919、2330.TW、5347.TWO
CSV_CODE = re.compile(r"(\d{4,6}[A-Z]?)(?:\.TWO?)?")


def load_watchlist(path: Path) -> list[str]:
    """
    追蹤清單：CSV（Yahoo 自選股匯出或自製清單）或 JSON {"stocks": [...]}。
    CSV 取標題含「代號 / Symbol / Code」的欄位；沒有標題就取每列第一個像代號的儲存格。
    保留原本順序（= 網頁上的顯示順序），去除重複與無效代號。
    """
    text = path.read_text("utf-8-sig")                  # utf-8-sig：Excel 存的 CSV 開頭有 BOM
    if path.suffix.lower() == ".json":
        raw = json.loads(text)["stocks"]
    else:
        rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
        head = [c.strip().lower() for c in rows[0]] if rows else []
        col = next((i for i, c in enumerate(head) if any(k in c for k in ("代號", "symbol", "code", "ticker"))), None)
        raw = []
        for r in rows[1:] if col is not None else rows:
            cells = [r[col]] if col is not None and col < len(r) else r
            m = next((CSV_CODE.fullmatch(c.strip().upper()) for c in cells if CSV_CODE.fullmatch(c.strip().upper())), None)
            if m:
                raw.append(m.group(1))
    out: list[str] = []
    for c in (str(x).strip().upper() for x in raw):
        if STOCK_CODE.fullmatch(c) and c not in out:
            out.append(c)
    return out


def is_etf(code: str) -> bool:
    """台股 ETF 代號一律 00 開頭（0050、00878、00679B）"""
    return code.startswith("00")


def load_spec() -> dict[str, dict]:
    spec = json.loads((REPO_ROOT / "assets" / "datasets.json").read_text("utf-8"))
    return {k: v for k, v in spec.items() if not k.startswith("_")}


def keep_row(row: dict, spec: dict) -> bool:
    """財報資料集一季有上百個科目，只留分析需要的（規格寫在 datasets.json）。"""
    types, origins = spec.get("keep_types"), spec.get("keep_origin")
    if not types and not origins:
        return True
    t = str(row.get("type", ""))
    if t.endswith("_per"):            # FinMind 另外附的「佔比 %」列，用不到
        return False
    o = str(row.get("origin_name", ""))
    return t in (types or []) or any(s in o for s in (origins or []))


def to_table(rows: list[dict], spec: dict) -> dict:
    """FinMind 物件陣列 → {cols, rows} 欄位陣列格式（網頁端用同一套規格還原）。"""
    cols = spec["fields"]
    kept = [r for r in rows if keep_row(r, spec)]
    return {"cols": cols, "rows": [[r.get(c) for c in cols] for r in kept]}


def fetch_stock_detail(tx, code: str, spec: dict, today: dt.date, prev: dict | None = None) -> dict:
    """
    一檔股票的所有 FinMind 資料集。單一資料集失敗只記錄錯誤，不影響其他。
    wave 3（股利、現金流量表：一季 / 一年才變一次）不在這裡抓，沿用上一份，由 refresh_slow() 分批更新。
    """
    tables, errors = {}, {}
    for key in slow_keys(spec):
        if key in ((prev or {}).get("tables") or {}):
            tables[key] = prev["tables"][key]
    for key, s in spec.items():
        if s.get("skipEtf") and is_etf(code):             # ETF 沒有本益比、月營收、財報：不浪費請求
            continue
        if s.get("wave") == 3:
            continue
        start = (today - dt.timedelta(days=int(s["days"]))).isoformat()
        try:
            tables[key] = to_table(finmind(tx, s["dataset"], code, start), s)
        except QuotaExceeded:
            raise
        except Exception as e:
            errors[key] = str(e)[:160]
            if key in ((prev or {}).get("tables") or {}):      # 只有這張表失敗：沿用上一份，不要讓整個區塊消失
                tables[key] = prev["tables"][key]
    return {"code": code, "fetchedAt": now_tpe().isoformat(timespec="seconds"),
            "slowAt": (prev or {}).get("slowAt"), "tables": tables, "errors": errors}


def slow_keys(spec: dict) -> list[str]:
    return [k for k, s in spec.items() if s.get("wave") == 3]


# 每次執行最多更新幾檔的慢速資料（每檔 3 次請求）。完整更新本身約 510 次，加 15 檔 × 3 = 45 次仍低於每小時 600 次；
# 夜間（macro）額度幾乎全空 → 一次更新較多檔。全部 68 檔約 1–2 天補齊，之後每檔每 7 天更新一次
SLOW_BUDGET = {"full": 15, "auto": 10, "macro": 40}


def refresh_slow(tx, codes: list[str], spec: dict, today: dt.date, out: Path, budget: int,
                 report: SourceReport | None = None) -> tuple[int, bool]:
    """
    更新股利政策、除權息結果、現金流量表（wave 3）。最久沒更新的優先；未到期（ttlDays 內）的不抓。
    直接改寫 out/stock/<代號>.json 的 tables 與 slowAt。回傳 (更新檔數, 是否遇到額度用完)。
    """
    keys = slow_keys(spec)
    if not keys or budget <= 0:
        return 0, False
    ttl = min(int(spec[k].get("ttlDays", 7)) for k in keys)
    cand = []
    for c in codes:
        f = out / "stock" / f"{c}.json"
        try:
            d = json.loads(f.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        at = d.get("slowAt")
        try:
            age = (today - dt.date.fromisoformat(str(at)[:10])).days if at else 10**6
        except ValueError:
            age = 10**6
        if age >= ttl:
            cand.append((-age, c, d))
    cand.sort(key=lambda x: x[:2])

    def one(item):
        _, code, d = item
        tables, errors = dict(d.get("tables") or {}), dict(d.get("errors") or {})
        for k in keys:
            s = spec[k]
            if s.get("skipEtf") and is_etf(code):
                continue
            start = (today - dt.timedelta(days=int(s["days"]))).isoformat()
            try:
                tables[k] = to_table(finmind(tx, s["dataset"], code, start), s)
                errors.pop(k, None)
            except QuotaExceeded:
                return code, None, True
            except Exception as e:
                errors[k] = str(e)[:160]
        return code, {**d, "tables": tables, "errors": errors, "slowAt": now_tpe().isoformat(timespec="seconds")}, False

    done, quota = 0, False
    with ThreadPoolExecutor(max_workers=FINMIND_WORKERS) as pool:
        for code, d, hit in pool.map(one, cand[:budget]):
            quota |= hit
            if d:
                write_json(out / "stock" / f"{code}.json", d)
                done += 1
    if report is not None:
        have = sum(1 for c in codes if (out / "stock" / f"{c}.json").exists()
                   and json.loads((out / "stock" / f"{c}.json").read_text("utf-8")).get("slowAt"))
        report.items["finmind_slow"] = {
            "ok": not quota, "rows": done, "ms": 0,
            "note": f"股利 / 除權息 / 現金流量表：本次更新 {done} 檔，已有 {have}/{len(codes)} 檔"
                    + ("；FinMind 額度用完，下次繼續" if quota else "")}
    return done, quota


def fetch_details(tx, codes: list[str], spec: dict, today: dt.date, out: Path) -> tuple[int, bool]:
    """
    抓 codes 的個股資料寫到 out/stock/<代號>.json。回傳 (成功檔數, 是否遇到 FinMind 額度用完)。
    新資料全部失敗、而上一份檔案還在時，保留上一份（寧可舊一點，也不要整頁空白）。
    """
    slow = set(slow_keys(spec))
    def one(code: str) -> tuple[str, dict | None, bool]:
        try:
            prev = json.loads((out / "stock" / f"{code}.json").read_text("utf-8"))
        except (OSError, ValueError):
            prev = None
        try:
            return code, fetch_stock_detail(tx, code, spec, today, prev), False
        except QuotaExceeded:
            return code, None, True
    fetched, quota = 0, False
    with ThreadPoolExecutor(max_workers=FINMIND_WORKERS) as pool:
        for code, detail, hit in pool.map(one, codes):
            f = out / "stock" / f"{code}.json"
            # 這次真的抓到的表（沿用上一份的不算，否則全部失敗也會被當成更新成功、改掉抓取時間）
            new = [k for k in detail["tables"] if k not in slow and k not in detail["errors"]] if detail else []
            if new or (detail and not f.exists()):
                write_json(f, detail)
                fetched += 1 if new else 0
            quota |= hit
    return fetched, quota


def stock_files(out: Path, watchlist: list[str]) -> dict[str, int]:
    """移除已不在清單上的個股檔，回傳 {相對路徑: 位元組}（寫進 meta.bytes，下次可據此取回）"""
    d = out / "stock"
    for f in d.glob("*.json") if d.exists() else []:
        if f.stem not in watchlist:
            f.unlink()
    return {f"stock/{c}.json": (d / f"{c}.json").stat().st_size for c in watchlist if (d / f"{c}.json").exists()}


# ──────────────────────────────────────────────────────────────────────
# Yahoo（伺服器端，無 CORS 問題）：指數、匯率、追蹤清單盤中價
# ──────────────────────────────────────────────────────────────────────
def parse_yahoo_chart(payload: dict) -> dict | None:
    """
    取最新價、前一交易日收盤、近 60 日收盤（迷你走勢圖）。
    注意：range>1d 時 meta.chartPreviousClose 是「整段區間前」的收盤，
    不是昨收。這裡用收盤序列的倒數第二筆當昨收。
    """
    try:
        r = payload["chart"]["result"][0]
        meta = r["meta"]
        ts = r.get("timestamp") or []
        closes = (r.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
    except (KeyError, IndexError, TypeError):
        return None
    pts = [(t, c) for t, c in zip(ts, closes) if c is not None]
    price = meta.get("regularMarketPrice") or (pts[-1][1] if pts else None)
    if price is None or len(pts) < 2:
        return None
    t_last = meta.get("regularMarketTime") or pts[-1][0]
    # 盤中 Yahoo 常把「今天」的 close 留空 (null)：
    #   最後一個有效點是今天 → 昨收 = 倒數第二點
    #   最後一個有效點不是今天（今天尚未寫入）→ 昨收 = 最後一點
    # 「今天」要用交易所當地時間判斷：美股 16:00 收盤 = 台北隔天 05:00，用台北日期會把
    # 今天的收盤誤當昨收 → 漲跌 0.00%（2026-11-07 道瓊、那斯達克、S&P 500 實際發生）
    tz = dt.timezone(dt.timedelta(seconds=meta.get("gmtoffset") or 0)) if "gmtoffset" in meta else TPE
    day = lambda t: dt.datetime.fromtimestamp(t, tz).date()
    prev = pts[-2][1] if day(pts[-1][0]) == day(t_last) else pts[-1][1]
    hist = {}
    for t, c in pts:
        hist[day(t).isoformat()] = round(c, 4)
    if day(t_last).isoformat() not in hist or abs(hist[day(t_last).isoformat()] - price) > 1e-9:
        hist[day(t_last).isoformat()] = round(price, 4)          # 盤中價（今天的 close 還沒寫入時）
    hd = sorted(hist)[-HIST_DAYS:]
    return {
        "value": round(price, 4),
        "prev": round(prev, 4),
        "change": round(price - prev, 4),
        "changePct": round((price - prev) / prev * 100, 2) if prev else None,
        "time": dt.datetime.fromtimestamp(t_last, TPE).isoformat(timespec="minutes"),
        "day": day(t_last).isoformat(),          # 交易所當地的交易日（美股收盤在台北隔天凌晨）
        "spark": [round(c, 4) for _, c in pts[-60:]],
        "hist": {"dates": hd, "close": [hist[d] for d in hd]},
    }


HIST_DAYS = 260            # 總經歷史紀錄：約一年交易日（點總經卡片查看）


YAHOO_CHART2 = YAHOO_CHART.replace("query1.", "query2.")             # 同一份資料的另一台主機（各自限流）


def yahoo(tx, symbol: str, rng: str = "3mo") -> dict | None:
    sym = urllib.parse.quote(symbol, safe="")
    params = {"range": rng, "interval": "1d"}
    try:
        return parse_yahoo_chart(tx.get_json(f"{YAHOO_CHART}{sym}", params))
    except RuntimeError as e:
        if "429" not in str(e):
            raise
        return parse_yahoo_chart(tx.get_json(f"{YAHOO_CHART2}{sym}", params))


MACRO_YAHOO = [
    ("taiex", "加權指數", "^TWII"),
    # 櫃買指數：Yahoo 的 ^TWOII 已回 404（2026-10），改由 FinMind TaiwanStockPrice data_id=TPEx 提供
    ("usdtwd", "美元/台幣", "TWD=X"),
    ("dxy", "美元指數", "DX-Y.NYB"),
    ("us10y", "美債10年", "^TNX"),
    ("gold", "黃金", "GC=F"),
    ("sox", "費城半導體", "^SOX"),
    ("dji", "道瓊工業", "^DJI"),
    ("ixic", "那斯達克", "^IXIC"),
    ("spx", "S&P 500", "^GSPC"),
    ("vix", "VIX 恐慌指數", "^VIX"),
]

# 個股「相對大盤與風險」用的大盤日線（約 2 年）。用「報酬指數」（股利再投入），個股也用還原股價，
# 兩邊都含息才公平；拿不到報酬指數時退回價格指數並標示 kind="price"。
#   台股：FinMind TaiwanStockTotalReturnIndex（TAIEX）→ 證交所 MFI94U（每月一次請求）→ Yahoo ^TWII（價格）
#   美股：Yahoo ^SP500TR → ^GSPC（價格）
BENCH = {"tw": ("加權指數", "^TWII"), "us": ("S&P 500", "^GSPC")}
BENCH_TR = {"tw": "加權報酬指數", "us": "S&P 500 報酬指數"}
TWSE_MFI94U = "https://www.twse.com.tw/rwd/zh/TAIEX/MFI94U"       # 發行量加權股價報酬指數（每月）
BENCH_DAYS = 2 * 366


# FinMind 的台股指數（TaiwanStockPrice 的 data_id）：只有日收盤，沒有盤中
FINMIND_INDEX = {"taiex": ("加權指數", "TAIEX"), "otc": ("櫃買指數", "TPEx")}
# 顯示順序：台股 → 美股 → 匯率 / 利率 / 商品
MACRO_ORDER = ["taiex", "otc", "txf_night", "fut_oi", "pcr", "keep", "margin", "dji", "ixic", "spx", "sox", "vix", "usdtwd", "dxy", "us10y", "gold", "fed"]


def finmind_index(tx, data_id: str, today: dt.date) -> dict | None:
    """FinMind 日線 → 與 parse_yahoo_chart 相同的格式（value/prev/change/changePct/time/spark）"""
    rows = finmind(tx, "TaiwanStockPrice", data_id, (today - dt.timedelta(days=400)).isoformat())
    pts = [(r["date"], to_num(r.get("close"))) for r in rows if to_num(r.get("close"))]
    if len(pts) < 2:
        return None
    v, p = pts[-1][1], pts[-2][1]
    h = pts[-HIST_DAYS:]
    return {"value": v, "prev": p, "change": round(v - p, 4), "changePct": round((v - p) / p * 100, 2),
            "time": pts[-1][0], "spark": [c for _, c in pts[-60:]],
            "hist": {"dates": [d for d, _ in h], "close": [c for _, c in h]}}


def parse_taifex_quotes(payload: dict, now: dt.datetime) -> dict | None:
    """
    期交所行情 → 台指期近月。
    QuoteList 會有多個到期月份與價差組合（SymbolID / 名稱含 "/"），
    取「成交量最大的單一月份」當近月（台指期的流動性幾乎都集中在近月）。
    CRefPrice = 參考價（夜盤為當天日盤的結算價），漲跌以它為基準。
    """
    try:
        quotes = payload["RtData"]["QuoteList"]
    except (KeyError, TypeError):
        return None
    best = None
    for q in quotes or []:
        sym, name = str(q.get("SymbolID") or ""), str(q.get("DispCName") or "")
        if "/" in sym or "/" in name or (sym and not sym.upper().startswith("TXF")):
            continue
        last, ref = to_num(q.get("CLastPrice")), to_num(q.get("CRefPrice"))
        if not last or not ref:
            continue
        vol = to_num(q.get("CTotalVolume")) or 0
        if best is None or vol > best[0]:
            best = (vol, q, last, ref, name or sym)
    if not best:
        return None
    vol, q, last, ref, contract = best
    # CTime 是 HHMMSS（台北時間）。日期用抓取當天；若算出來比現在還晚（跨午夜），往前一天
    when = now
    t = re.sub(r"\D", "", str(q.get("CTime") or ""))
    if len(t) >= 4:
        when = now.replace(hour=int(t[:2]) % 24, minute=int(t[2:4]), second=0, microsecond=0)
        if when > now + dt.timedelta(minutes=10):
            when -= dt.timedelta(days=1)
    return {"value": last, "prev": ref, "change": round(last - ref, 4),
            "changePct": round((last - ref) / ref * 100, 2), "time": when.isoformat(timespec="minutes"),
            "contract": contract, "volume": vol}


def txf_night_rows(tx, today: dt.date) -> list[dict]:
    """FinMind TaiwanFuturesDaily 的 after_market（夜盤）近一年，單一月份（排除價差組合）"""
    rows = finmind(tx, "TaiwanFuturesDaily", "TX", (today - dt.timedelta(days=400)).isoformat())
    return [r for r in rows if r.get("trading_session") == "after_market"
            and "/" not in str(r.get("contract_date", "")) and to_num(r.get("close"))]


def txf_night_hist(night: list[dict]) -> dict | None:
    """每天取成交量最大的月份（近月）收盤 → {dates, close}"""
    best: dict[str, dict] = {}
    for r in night:
        if r["date"] not in best or (to_num(r.get("volume")) or 0) > (to_num(best[r["date"]].get("volume")) or 0):
            best[r["date"]] = r
    ds = sorted(best)[-HIST_DAYS:]
    return {"dates": ds, "close": [to_num(best[d]["close"]) for d in ds]} if ds else None


def finmind_txf_night(tx, today: dt.date, night: list[dict] | None = None) -> dict | None:
    """備援：FinMind TaiwanFuturesDaily 的 after_market（夜盤）收盤。每天 16:30 才更新 → 只有「已收盤」的夜盤"""
    night = night if night is not None else txf_night_rows(tx, today)
    if not night:
        return None
    latest = max(r["date"] for r in night)
    best = max((r for r in night if r["date"] == latest), key=lambda r: to_num(r.get("volume")) or 0)
    close, spread = to_num(best["close"]), to_num(best.get("spread"))
    prev = close - spread if spread is not None else None
    return {"value": close, "prev": prev, "change": spread,
            "changePct": round(spread / prev * 100, 2) if spread is not None and prev else None,
            "time": latest, "contract": str(best.get("contract_date", ""))}


def parse_bench(payload: dict, label: str) -> dict | None:
    """Yahoo 日線 → {label, dates, close}（台北日期；收盤缺值的日子略過）"""
    try:
        r = payload["chart"]["result"][0]
        ts = r.get("timestamp") or []
        closes = (r.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
    except (KeyError, IndexError, TypeError):
        return None
    pts: dict[str, float] = {}
    tz = dt.timezone(dt.timedelta(seconds=r.get("meta", {}).get("gmtoffset") or 0))
    for t, c in zip(ts, closes):
        if c is not None:
            pts[dt.datetime.fromtimestamp(t, tz).date().isoformat()] = round(c, 2)
    if len(pts) < 120:
        return None
    ds = sorted(pts)
    return {"label": label, "dates": ds, "close": [pts[d] for d in ds]}


def _yahoo_bench(tx, sym: str, label: str, kind: str) -> dict | None:
    r = parse_bench(tx.get_json(f"{YAHOO_CHART}{urllib.parse.quote(sym, safe='')}", {"range": "2y", "interval": "1d"}), label)
    return {**r, "kind": kind, "source": f"Yahoo {sym}"} if r else None


def parse_mfi94u(payload: dict) -> dict[str, float]:
    """證交所 MFI94U（一個月）→ {西元日期: 報酬指數}。日期是民國年：115/11/03"""
    out = {}
    for row in (payload or {}).get("data") or []:
        try:
            y, m, d = (int(x) for x in str(row[0]).strip().split("/"))
            v = to_num(row[1])
        except (ValueError, IndexError, TypeError):
            continue
        if v:
            out[dt.date(y + 1911 if y < 1911 else y, m, d).isoformat()] = v
    return out


def tw_total_return(tx, today: dt.date, prev: dict | None, use_finmind: bool) -> dict | None:
    """
    加權報酬指數 2 年日線。先試 FinMind（1 次請求）；不行就用證交所 MFI94U：
    上一份已有的月份不重抓（只補最近 2 個月與缺的月份），第一次約 25 次請求（每次間隔 1.2 秒）。
    """
    start = today - dt.timedelta(days=BENCH_DAYS)
    if use_finmind:
        try:
            rows = finmind(tx, "TaiwanStockTotalReturnIndex", "TAIEX", start.isoformat())
            pts = {r["date"]: to_num(r.get("price")) for r in rows if r.get("date") and to_num(r.get("price"))}
            if len(pts) >= 120:
                ds = sorted(pts)
                return {"label": BENCH_TR["tw"], "dates": ds, "close": [pts[d] for d in ds],
                        "kind": "tr", "source": "FinMind TaiwanStockTotalReturnIndex"}
        except QuotaExceeded:
            raise
        except Exception:  # 免費方案不提供或暫時失敗 → 改用證交所
            pass
    pts: dict[str, float] = {}
    if prev and prev.get("kind") == "tr":
        pts = {d: c for d, c in zip(prev.get("dates", []), prev.get("close", [])) if d >= start.isoformat()}
    have = {d[:7] for d in pts}
    months, m = [], dt.date(start.year, start.month, 1)
    while m <= today:
        months.append(m)
        m = dt.date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    recent = {x.isoformat()[:7] for x in months[-2:]}
    for m in months:
        key = m.isoformat()[:7]
        if key in have and key not in recent:
            continue
        try:
            pts.update(parse_mfi94u(tx.get_json(TWSE_MFI94U, {"date": m.strftime("%Y%m%d"), "response": "json"}, kind="twse_www")))
        except Exception:                        # 某個月沒抓到：下次執行再補
            continue
    ds = sorted(d for d in pts if d >= start.isoformat())
    if len(ds) < 120:
        return None
    return {"label": BENCH_TR["tw"], "dates": ds, "close": [pts[d] for d in ds], "kind": "tr", "source": "證交所 MFI94U"}


def fetch_bench(tx, report: SourceReport, prev: dict | None = None, today: dt.date | None = None,
                use_finmind: bool = True) -> dict:
    """台股 / 美股大盤 2 年日線（優先報酬指數）；全部失敗時沿用上一份"""
    today = today or now_tpe().date()
    prev = prev or {}
    out = dict(prev)
    tw = report.run("bench_tw", lambda: tw_total_return(tx, today, prev.get("tw"), use_finmind)
                    or _yahoo_bench(tx, BENCH["tw"][1], BENCH["tw"][0], "price"),
                    count=lambda r: len(r["dates"]) if r else 0)
    us = report.run("bench_us", lambda: _yahoo_bench(tx, "^SP500TR", BENCH_TR["us"], "tr")
                    or _yahoo_bench(tx, BENCH["us"][1], BENCH["us"][0], "price"),
                    count=lambda r: len(r["dates"]) if r else 0)
    for key, res in (("tw", tw), ("us", us)):
        if res:
            out[key] = res
            if res.get("kind") != "tr":
                report.items[f"bench_{key}"]["note"] = "報酬指數取不到，暫用價格指數（不含息，個股相對大盤會偏高）"
    return out


def read_bench(out: Path) -> dict:
    try:
        return json.loads((out / "macro.json").read_text("utf-8")).get("bench") or {}
    except (OSError, ValueError):
        return {}


def fetch_macro(tx, report: SourceReport, today: dt.date, use_finmind: bool) -> list[dict]:
    items: list[dict] = []
    fed_rows: list[dict] = []
    for key, label, sym in MACRO_YAHOO:
        res = report.run(f"yahoo_{key}", lambda s=sym: yahoo(tx, s, "1y"), count=lambda r: 1 if r else 0)
        if res:
            items.append({"key": key, "label": label, "source": "Yahoo", **res})
    # 台指期夜盤：期交所即時行情優先（夜盤進行中有盤中價）；失敗時用 FinMind 已收盤的夜盤
    now = clock(today)
    # 夜盤歷史（點卡片看）與備援收盤共用同一次 FinMind 請求
    night_rows = (report.run("finmind_txf_hist", lambda: txf_night_rows(tx, today),
                             count=lambda r: len(r or [])) or []) if use_finmind else []
    night = report.run("taifex_night", lambda: parse_taifex_quotes(tx.post_json(TAIFEX_QUOTES, TAIFEX_NIGHT_BODY), now),
                       count=lambda r: 1 if r else 0)
    if night:
        items.append({"key": "txf_night", "label": "台指期夜盤", "source": f"期交所（{night['contract']}）", **night})
    elif use_finmind:
        fb = report.run("finmind_txf_night", lambda: finmind_txf_night(tx, today, night_rows), count=lambda r: 1 if r else 0)
        if fb:
            items.append({"key": "txf_night", "label": "台指期夜盤", "source": "FinMind（夜盤收盤）", **fb})
            report.items["taifex_night"]["note"] = (report.items["taifex_night"].get("note", "") +
                                                    "；已改用 FinMind 的夜盤收盤").lstrip("；")
    if use_finmind:
        # 台股指數：櫃買一律用 FinMind；加權在 Yahoo 失敗時才用 FinMind 補
        for key, (label, data_id) in FINMIND_INDEX.items():
            if any(i["key"] == key for i in items):
                continue
            res = report.run(f"finmind_{key}", lambda d=data_id: finmind_index(tx, d, today),
                             count=lambda r: 1 if r else 0)
            if res:
                items.append({"key": key, "label": label, "source": "FinMind（日收盤）", **res})
        # Fed 利率：FinMind InterestRate（Yahoo 沒有）
        rows = fed_rows = report.run("finmind_fed", lambda: finmind(
            tx, "InterestRate", "FED", (today - dt.timedelta(days=900)).isoformat())) or []
        if rows:
            last = rows[-1]
            prev = next((r for r in reversed(rows) if r.get("interest_rate") != last.get("interest_rate")), None)
            items.append({"key": "fed", "label": "Fed 利率", "source": "FinMind",
                          "value": to_num(last.get("interest_rate")), "time": last.get("date"),
                          "lastChange": prev and {"from": to_num(prev.get("interest_rate")),
                                                  "date": last.get("date")}})
        # Yahoo 匯率失敗時，用台銀即期匯率（FinMind）補
        if not any(i["key"] == "usdtwd" for i in items):
            fx = report.run("finmind_usdtwd", lambda: finmind(
                tx, "TaiwanExchangeRate", "USD", (today - dt.timedelta(days=30)).isoformat()))
            pts = [r for r in fx or [] if to_num(r.get("spot_sell"))]
            if len(pts) >= 2:
                v, p = to_num(pts[-1]["spot_sell"]), to_num(pts[-2]["spot_sell"])
                items.append({"key": "usdtwd", "label": "美元/台幣", "source": "FinMind(台銀)",
                              "value": v, "prev": p, "change": round(v - p, 4),
                              "changePct": round((v - p) / p * 100, 2), "time": pts[-1]["date"]})
    nh = txf_night_hist(night_rows)
    for i in items:
        if i["key"] == "txf_night" and nh:
            # 盤中報價（期交所）比 FinMind 的已收盤夜盤新：把今天的盤中價接在歷史最後
            d = str(i.get("time", ""))[:10]
            if d and d not in nh["dates"] and d > nh["dates"][-1]:
                nh = {"dates": nh["dates"] + [d], "close": nh["close"] + [i["value"]]}
            i["hist"] = nh
        if i["key"] == "fed" and use_finmind and fed_rows:
            i["hist"] = {"dates": [r["date"] for r in fed_rows], "close": [to_num(r.get("interest_rate")) for r in fed_rows]}
    return sort_macro(items)


def keep_prev_cards(items: list[dict], out: Path) -> list[dict]:
    """這次沒抓到的總經卡片沿用上一份（標 stale），不讓卡片在 Yahoo 限流等暫時失敗時消失"""
    prev = {i.get("key"): i for i in (_read_json(out / "macro.json") or {}).get("items", []) if isinstance(i, dict)}
    have = {i["key"] for i in items}
    return items + [{**prev[k], "stale": True} for k in MACRO_ORDER if k not in have and k in prev]


def sort_macro(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda x: MACRO_ORDER.index(x["key"]) if x["key"] in MACRO_ORDER else 50)


def write_macro(out: Path, items: list[dict], bench: dict) -> dict[str, int]:
    """
    macro.json（每次載入網頁都讀，維持精簡）與 macro_hist.json（約一年日線，點總經卡片時才讀）。
    這次沒抓到歷史的項目沿用上一份 macro_hist.json。
    """
    try:
        hist = json.loads((out / "macro_hist.json").read_text("utf-8")).get("items") or {}
    except (OSError, ValueError):
        hist = {}
    slim = []
    for i in items:
        i = dict(i)
        h = i.pop("hist", None)
        if h and h.get("dates"):
            hist[i["key"]] = {"label": i["label"], "source": i.get("source", ""), **h}
        slim.append(i)
    keep = {i["key"] for i in slim} | set(MACRO_ORDER)
    hist = {k: v for k, v in hist.items() if k in keep}
    return {"macro.json": write_json(out / "macro.json", {"items": slim, "bench": bench}),
            "macro_hist.json": write_json(out / "macro_hist.json", {"items": hist})}


# ──────────────────────────────────────────────────────────────────────
# 減資、變更面額、股票分割（還原股價要用；除權息以外會讓股價「跳一階」的事件）
# 三個 FinMind 免費資料集都可一次查全市場（不帶 data_id）→ 完整更新時共 3 次請求
CORP_ACTIONS = [
    # (資料集, 類別, 恢復買賣參考價欄位, 停止買賣前收盤欄位（沒有就用股價日線推算）)
    ("TaiwanStockCapitalReductionReferencePrice", "減資", "PostReductionReferencePrice", "ClosingPriceonLastTradingDay"),
    ("TaiwanStockParValueChange", "變更面額", "after_ref_close", "before_close"),
    ("TaiwanStockSplitPrice", "分割", "after_price", "before_price"),
]
CORP_DAYS = 3 * 366 + 30
# 全市場查詢一律回 HTTP 400 的資料集（2026-11 起，一個月 71 次）→ 直接只查有異常跳動的個股：
# 減資恢復買賣一定伴隨參考價調整，日線上會是一次「沒有除權息卻超過漲跌幅」的跳動（unexplained_jumps）
CORP_PER_STOCK = {"TaiwanStockCapitalReductionReferencePrice"}


def unexplained_jumps(out: Path, codes: list[str], known: dict[str, list]) -> list[str]:
    """追蹤清單中，日線有「單日漲跌超過 10.5% 且不是除權息日 / 已知股本變動日」的代號（疑似減資等事件）"""
    found = []
    for c in codes:
        try:
            t = json.loads((out / "stock" / f"{c}.json").read_text("utf-8")).get("tables") or {}
        except (OSError, ValueError):
            continue
        events = {e[0] for e in known.get(c, [])}
        dr = t.get("divResult") or {}
        if "date" in (dr.get("cols") or []):
            i = dr["cols"].index("date")
            events |= {r[i] for r in dr.get("rows") or []}
        pt = t.get("price") or {}
        cols = pt.get("cols") or []
        if "date" not in cols or "close" not in cols:
            continue
        di, ci = cols.index("date"), cols.index("close")
        pts = [(r[di], to_num(r[ci])) for r in pt.get("rows") or [] if to_num(r[ci])]
        # 除權息日碰上颱風休市會順延，資料仍記原訂日期 → 上一個交易日之後、到當天為止有事件就不算（與 checks.js 相同）
        if any(p and abs(c2 / p - 1) > 0.105 and not any(d0 < e <= d for e in events) for (d0, p), (d, c2) in zip(pts, pts[1:])):
            found.append(c)
    return found


def fetch_corp_actions(tx, report: SourceReport, today: dt.date, prev: dict | None,
                       suspects: list[str] | None = None) -> dict:
    """
    → {"asOf", "rows": {代號: [[恢復買賣日, 參考價, 停止前收盤 | None, 類別], ...]}}
    單一資料集失敗沿用上一份同類別的事件（不讓還原股價突然少掉一段）。
    全市場查詢被拒（減資資料集曾回 HTTP 400）時，改為只查 suspects（日線有異常跳動的追蹤清單個股，最多 15 檔）。
    """
    start = (today - dt.timedelta(days=CORP_DAYS)).isoformat()
    old = (prev or {}).get("rows") or {}
    rows: dict[str, list] = {}
    for dataset, kind, after_col, before_col in CORP_ACTIONS:
        per_stock = dataset in CORP_PER_STOCK
        if per_stock and not suspects:
            # 沒有需要查的個股：沿用上一份事件，不花請求、也不算來源失敗
            n_old = sum(1 for evs in old.values() for e in evs if e[3] == kind)
            report.items[f"finmind_{kind}"] = {"ok": True, "rows": n_old, "ms": 0,
                                               "note": "沒有需要查的異常跳動，沿用上一份" if old else "沒有需要查的異常跳動"}
            for code, evs in old.items():
                rows.setdefault(code, []).extend(e for e in evs if e[3] == kind)
            continue
        got = None if per_stock else report.run(f"finmind_{kind}", lambda d=dataset: finmind(tx, d, None, start),
                                                count=lambda r: len(r or []))
        if got is None and suspects:
            per: list[dict] = []
            asked: set[str] = set()
            for code in suspects[:15]:
                try:
                    per.extend(finmind(tx, dataset, code, start))
                    asked.add(code)
                except QuotaExceeded:
                    raise
                except Exception:                # 這檔沒查到：不記錄成「查過」，下次再試
                    continue
            # 沒有重查的個股沿用上一份同類別事件（上一次已經查到的減資不能因為這次沒列入 suspects 而消失）
            for code, evs in old.items():
                if code not in asked:
                    per.extend({"stock_id": code, "date": e[0], after_col: e[1], before_col: e[2]} for e in evs if e[3] == kind)
            got = per
            report.items[f"finmind_{kind}"] = {"ok": True, "rows": len(per), "ms": 0,
                                               "note": f"{'只' if per_stock else '全市場查詢被拒，改'}查 {min(len(suspects), 15)} 檔有異常跳動的個股，其餘沿用上一份"}
        if got == []:                       # 三年內沒有這類事件是正常的，不算來源失敗
            report.items[f"finmind_{kind}"].update(ok=True, note=report.items[f"finmind_{kind}"].get("note") or "期間內沒有事件")
        if got is None:
            for code, evs in old.items():
                rows.setdefault(code, []).extend(e for e in evs if e[3] == kind)
            continue
        for r in got:
            code, date, after = str(r.get("stock_id") or "").strip(), r.get("date"), to_num(r.get(after_col))
            if code and date and after and after > 0:
                rows.setdefault(code, []).append([date, after, to_num(r.get(before_col)), kind])
    # 這次檢查過的疑似個股（7 天內不再因為同一個跳動重查，見 refresh_actions）
    checked = {c: d for c, d in ((prev or {}).get("checked") or {}).items()
               if d >= (today - dt.timedelta(days=30)).isoformat()}
    checked.update({c: today.isoformat() for c in (suspects or [])[:15]})
    for code, evs in rows.items():
        # FinMind 的面額變更也會列在「分割」資料集 → 同日同參考價只留一筆（否則還原因子會乘兩次）
        seen, uniq = set(), []
        for e in sorted(evs, key=lambda e: (e[0], [k for _, k, _, _ in CORP_ACTIONS].index(e[3]) if e[3] in [k for _, k, _, _ in CORP_ACTIONS] else 9)):
            key = (e[0], round(e[1], 4))
            if key not in seen:
                seen.add(key)
                uniq.append(e)
        rows[code] = uniq
    return {"asOf": today.isoformat(), "rows": rows, "checked": checked}


ACTIONS_RECHECK_DAYS = 7


def refresh_actions(tx, report: SourceReport, out: Path, watchlist: list[str], today: dt.date,
                    force: bool) -> dict[str, int]:
    """
    完整更新（force）或檔案不存在 → 重抓；否則只在追蹤清單有「異常跳動、7 天內沒查過」的個股時補查
    （例如新加入清單的減資股、上一次查詢失敗）。不需要時不花任何 FinMind 請求。
    """
    path = out / "actions.json"
    prev = _read_json(path) if path.exists() else None
    suspects = unexplained_jumps(out, watchlist, (prev or {}).get("rows") or {})
    checked = (prev or {}).get("checked") or {}
    cutoff = (today - dt.timedelta(days=ACTIONS_RECHECK_DAYS)).isoformat()
    due = [c for c in suspects if checked.get(c, "") < cutoff]
    if not (force or prev is None or due):
        return {}
    return {"actions.json": write_json(path, fetch_corp_actions(tx, report, today, prev, suspects if force else due))}


# ──────────────────────────────────────────────────────────────────────
# 集保戶股權分散表（千張大戶）：集保結算所開放資料，每週最後一個營業日盤後更新
#   只提供「最新一週」的全市場檔案（約 6 MB）→ 每週抓一次，自己累積歷史
#   FinMind 同一份資料（TaiwanStockHoldingSharesPer）是付費會員資料集，所以直接用集保的免費檔
#   持股分級：1–15 由小到大（15 = 1,000,001 股以上 = 千張以上），16 = 差異數調整，17 = 合計
# 輸出：holders.json（追蹤清單逐週歷史，個股頁讀）、holders_all.json（全市場最新一週，併入選股表用）
# ──────────────────────────────────────────────────────────────────────
TDCC_API = "https://openapi.tdcc.com.tw/v1/opendata/1-5"            # JSON（欄位名稱是中文，第一欄帶 BOM）
TDCC_CSV = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"         # 同內容的 CSV（備援）
HOLDER_WEEKS = 60
HOLDER_COLS = ["date", "p1000", "p400", "n1000", "holders", "p10"]
HOLDER_ALL_COLS = ["p1000", "p1000Chg", "holders", "holdersChgPct", "p10", "p10Chg"]


def _tdcc_key(k: Any) -> str:
    k = str(k).lstrip("﻿").replace(" ", "").replace("　", "")
    for word, key in (("日期", "date"), ("代號", "code"), ("分級", "level"), ("人數", "people"), ("股數", "shares"), ("比例", "pct")):
        if word in k:
            return key
    return k


def parse_tdcc(rows: list[dict]) -> tuple[str | None, dict[str, dict]]:
    """
    集保 1-5 → (資料日期 ISO, {代號: {p1000, p400, n1000, holders}})
      p1000 = 千張以上（分級 15）持股比例 %、p400 = 400 張以上（分級 12–15）
      p10 = 10 張以下（分級 1–3：1–999 股、1–5 張、5–10 張）的「散戶」持股比例 %
      比例用股數重算（官方「占集保庫存數比例」只有 2 位小數，加總會有誤差）
    """
    by: dict[str, dict[int, tuple]] = {}
    date = None
    for raw in rows or []:
        r = {_tdcc_key(k): v for k, v in raw.items()}
        code, lv = str(r.get("code") or "").strip(), to_num(r.get("level"))
        if not code or lv is None:
            continue
        d = re.sub(r"\D", "", str(r.get("date") or ""))
        if len(d) == 8:
            date = max(date or "", f"{d[:4]}-{d[4:6]}-{d[6:]}")
        by.setdefault(code, {})[int(lv)] = (to_num(r.get("people")) or 0, to_num(r.get("shares")) or 0)
    out = {}
    for code, lv in by.items():
        people, total = lv.get(17, (0, 0))
        if not total:
            continue
        sh = lambda levels: sum(lv.get(i, (0, 0))[1] for i in levels)
        out[code] = {"p1000": round(sh([15]) / total * 100, 2), "p400": round(sh(range(12, 16)) / total * 100, 2),
                     "n1000": int(lv.get(15, (0, 0))[0]), "holders": int(people),
                     "p10": round(sh(range(1, 4)) / total * 100, 2)}
    return date, out


def fetch_tdcc(tx) -> tuple[str | None, dict[str, dict], str]:
    """JSON 優先、CSV 備援 → (資料日期, 各股統計, 來源說明)"""
    try:
        rows = tx.get_json(TDCC_API)
        if isinstance(rows, list) and rows:
            date, data = parse_tdcc(rows)
            if data:
                return date, data, "集保 OpenAPI"
    except Exception as e:
        log(f"集保 OpenAPI 失敗（{str(e)[:80]}）→ 改用 CSV")
    date, data = parse_tdcc(list(csv.DictReader(io.StringIO(tx.get_text(TDCC_CSV)))))
    return date, data, "集保開放資料 CSV"


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text("utf-8")) if path.exists() else None
    except (OSError, ValueError):
        return None


def update_holders(tx, report: SourceReport, out: Path, today: dt.date, codes: list[str]) -> dict[str, int]:
    """
    距上次資料日期滿 7 天才抓（集保每週更新一次；週五盤後還沒公布時，下次執行會再試）。
    回傳寫出的檔案大小（沒更新就回傳現有檔案大小，讓 meta.bytes 保留、下次取回）。
    """
    hp, ap = out / "holders.json", out / "holders_all.json"
    prev, prev_all = _read_json(hp), _read_json(ap)
    sizes = lambda: {p.name: p.stat().st_size for p in (hp, ap) if p.exists()}
    last = (prev or {}).get("asOf")
    if last and (today - dt.date.fromisoformat(last)).days < 7:
        report.items["tdcc_holders"] = {"ok": True, "rows": len((prev or {}).get("rows") or {}), "ms": 0,
                                        "note": f"沿用 {last} 的資料（集保每週更新一次）"}
        return sizes()
    res = report.run("tdcc_holders", lambda: fetch_tdcc(tx), count=lambda r: len(r[1]) if r else 0)
    if not res:
        return sizes()
    date, data, src = res
    if not date or (last and date <= last):
        report.items["tdcc_holders"]["note"] = f"集保尚未公布新的一週（目前最新 {last or date}）"
        return sizes()
    report.items["tdcc_holders"]["note"] = f"{src}，資料日期 {date}"
    old_rows = (prev or {}).get("rows") or {}
    rows = {}
    for c in codes:
        hist = [r for r in old_rows.get(c, []) if r[0] != date]
        x = data.get(c)
        if x:
            hist.append([date, x["p1000"], x["p400"], x["n1000"], x["holders"], x["p10"]])
        if hist:
            rows[c] = sorted(hist)[-HOLDER_WEEKS:]
    pm = (prev_all or {}).get("rows") or {}
    all_rows = {}
    for c, x in data.items():
        if not re.fullmatch(r"\d{4,6}[A-Z]?", c):       # 只留股票與 ETF（權證、債券等代號不同）
            continue
        o = pm.get(c)
        all_rows[c] = [x["p1000"],
                       round(x["p1000"] - o[0], 2) if o and isinstance(o[0], (int, float)) else None,
                       x["holders"],
                       round((x["holders"] / o[2] - 1) * 100, 2) if o and o[2] else None,
                       x["p10"],
                       round(x["p10"] - o[4], 2) if o and isinstance(o[4], (int, float)) else None]
    write_json(hp, {"asOf": date, "source": src, "cols": HOLDER_COLS, "rows": rows})
    write_json(ap, {"asOf": date, "prevDate": (prev_all or {}).get("asOf"), "source": src,
                    "cols": HOLDER_ALL_COLS, "rows": all_rows})
    return sizes()


def add_holder_cols(screen: dict, out: Path) -> dict:
    """選股表加上千張大戶持股、週變化、股東人數週增減（集保沒有資料的股票填 None）"""
    ha = _read_json(out / "holders_all.json")
    extra = ["big1000", "big1000Chg", "holdersChgPct", "retail10Chg"]
    rows = (ha or {}).get("rows") or {}
    keep = [i for i, c in enumerate(screen["cols"]) if c not in extra]      # 重複執行時先拿掉舊的欄位
    code_i = screen["cols"].index("code")
    screen["cols"] = [screen["cols"][i] for i in keep] + extra
    for n, r in enumerate(screen["rows"]):
        x = rows.get(r[code_i])
        screen["rows"][n] = [r[i] for i in keep] + ([x[0], x[1], x[3], x[5]] if x else [None] * 4)
    if ha:
        screen["asOf"] = {**screen.get("asOf", {}), "holders": ha.get("asOf"), "holdersPrev": ha.get("prevDate")}
    return screen


# ──────────────────────────────────────────────────────────────────────
# 信用交易（證交所「臺股儀表板」，2026-09-23 上線；資料自 2026-08-03 起）
#   BFIJ3U_TREND：全市場擔保維持率（融資融券整戶合併）、追繳戶數、處分金額
#   MI_MARGN_TREND：上市融資金額、融券張數、上市總市值
#   兩者一次最多回傳 60 個交易日 → 與上一份 macro_hist.json 合併，自己累積更長的歷史
# ──────────────────────────────────────────────────────────────────────
TWSE_KEEP_TREND = "https://www.twse.com.tw/rwd/zh/marginTrading/BFIJ3U_TREND"
TWSE_MARGIN_TREND = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN_TREND"
CREDIT_START = "2026-08-03"
CREDIT_BACKFILL = 2          # 每次執行最多往前補幾段（每段 60 個交易日）


def _ymd(s: Any) -> str | None:
    d = re.sub(r"\D", "", str(s or ""))
    return f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else None


def _credit_rows(tx, url: str, before: str | None = None) -> list[dict]:
    params = {"response": "json", "days": 60}
    if before:
        params["date"] = before.replace("-", "")
    p = tx.get_json(url, params, kind="twse_www")
    if str(p.get("stat", "")).upper() != "OK":
        raise RuntimeError(f"stat={p.get('stat')}")
    return [r for r in p.get("data") or [] if _ymd(r.get("date"))]


def _merge_hist(old: dict | None, new: dict[str, float], extra: dict[str, dict[str, float]] | None = None) -> dict:
    """
    合併歷史：{dates, close} + 新的 {日期: 值}。extra = {欄位: {日期: 值}} 是附帶的同日序列
    （例如擔保維持率的「低於 130% 戶數」calls），與 dates 對齊，缺的日子為 None。
    """
    old = old or {}
    od = old.get("dates") or []
    pts = dict(zip(od, old.get("close") or []))
    pts.update(new)
    ds = sorted(d for d, v in pts.items() if v is not None)[-750:]
    out = {"dates": ds, "close": [pts[d] for d in ds]}
    names = set(extra or {}) | {k for k in old if k not in ("dates", "close", "label", "source")}
    for name in sorted(names):
        vals = dict(zip(od, old.get(name) or [])) if isinstance(old.get(name), list) else {}
        vals.update((extra or {}).get(name) or {})
        out[name] = [vals.get(d) for d in ds]
    return out


def fetch_credit(tx, report: SourceReport, out: Path) -> list[dict]:
    """→ 總經列的兩張卡片（keep：全市場擔保維持率、margin：上市融資餘額），各帶合併後的歷史"""
    old = ((_read_json(out / "macro_hist.json") or {}).get("items") or {})
    items = []

    def series(url: str, key: str, value: Callable[[dict], float | None],
               extras: dict[str, Callable[[dict], float | None]] | None = None) -> tuple[dict, list[dict]]:
        ex = lambda rs: {n: {_ymd(r["date"]): f(r) for r in rs} for n, f in (extras or {}).items()}
        rows = _credit_rows(tx, url)
        pts = {_ymd(r["date"]): value(r) for r in rows}
        hist = _merge_hist(old.get(key), pts, ex(rows))
        for _ in range(CREDIT_BACKFILL):                # 第一次執行：往前補到儀表板資料起點
            first = hist["dates"][0] if hist["dates"] else None
            if not first or first <= CREDIT_START:
                break
            more = _credit_rows(tx, url, (dt.date.fromisoformat(first) - dt.timedelta(days=1)).isoformat())
            if not more:
                break
            hist = _merge_hist(hist, {_ymd(r["date"]): value(r) for r in more}, ex(more))
        return hist, rows

    def card(key: str, label: str, hist: dict, extra: dict, unit: str = "") -> dict | None:
        d, c = hist["dates"], hist["close"]
        if not c:
            return None
        v, p = c[-1], (c[-2] if len(c) > 1 else None)
        return {"key": key, "label": label, "source": "證交所臺股儀表板", "value": v, "prev": p,
                "change": round(v - p, 2) if p is not None else None,
                "changePct": round((v / p - 1) * 100, 2) if p else None,
                "time": d[-1], "day": d[-1], "unit": unit, "hist": hist, **extra}

    calls = lambda r: int(to_num(r.get("callAccNum"))) if to_num(r.get("callAccNum")) is not None else None
    res = report.run("twse_keep_rate", lambda: series(TWSE_KEEP_TREND, "keep", lambda r: to_num(r.get("keepRate")),
                                                      {"calls": calls}),
                     count=lambda r: len(r[0]["dates"]) if r else 0)
    if res:
        hist, rows = res
        last = rows[-1] if rows else {}
        item = card("keep", "擔保維持率", hist, {
            "calls": int(to_num(last.get("callAccNum"))) if to_num(last.get("callAccNum")) is not None else None,  # 整戶維持率低於 130% 的戶數
            "callAmt": to_num(last.get("callAmt")),           # 當日通知追繳金額（元）
            "exeAmt": to_num(last.get("exeAmt")),             # 次一營業日處分金額（元）
            "note": "全市場（上市＋上櫃）融資融券整戶合併計算；低於 130% 券商會通知追繳",
        }, "%")
        if item:
            items.append(item)
    ratio = lambda r: (round(to_num(r.get("marginAmt")) / 1e5 / to_num(r.get("marketValue")) * 100, 3)
                       if to_num(r.get("marginAmt")) and to_num(r.get("marketValue")) else None)
    res = report.run("twse_margin_trend", lambda: series(
        TWSE_MARGIN_TREND, "margin", lambda r: round(to_num(r.get("marginAmt")) / 1e5, 2) if to_num(r.get("marginAmt")) else None,
        {"ratio": ratio}),
        count=lambda r: len(r[0]["dates"]) if r else 0)
    if res:
        hist, rows = res
        last = rows[-1] if rows else {}
        amt, mv = to_num(last.get("marginAmt")), to_num(last.get("marketValue"))
        item = card("margin", "上市融資(億)", hist, {
            "ratio": round(amt / 1e5 / mv * 100, 3) if amt and mv else None,    # 融資餘額占上市市值 %
            "note": "上市股票融資金額餘額（億元）",
        })
        if item:
            items.append(item)
    # 證交所 www 站偶爾限流失敗：沿用上一份的卡片（日資料，晚一次更新影響不大）
    prev_items = {i.get("key"): i for i in (_read_json(out / "macro.json") or {}).get("items", [])}
    have = {i["key"] for i in items}
    items += [prev_items[k] for k in ("keep", "margin") if k not in have and k in prev_items]
    return items


# ──────────────────────────────────────────────────────────────────────
# 注意股 / 處置股（證交所、櫃買 OpenAPI，每日，免 token）→ alerts.json
#   注意：達「公布注意交易資訊」標準（短期漲跌、週轉率、本益比異常等）
#   處置：連續 3 次注意等 → 處置期間人工管制撮合（約每數分鐘撮合一次）、預收款券，流動性變差
#   可能處置：注意累計次數接近處置標準（證交所 notetrans、櫃買 tpex_trading_warning_note）
# ──────────────────────────────────────────────────────────────────────
TWSE_PUNISH = f"{TWSE_OPENAPI}/announcement/punish"
TWSE_NOTICE = f"{TWSE_OPENAPI}/announcement/notice"
TWSE_NOTETRANS = f"{TWSE_OPENAPI}/announcement/notetrans"
TPEX_DISPOSAL = f"{TPEX_OPENAPI}/tpex_disposal_information"
TPEX_WARNING = f"{TPEX_OPENAPI}/tpex_trading_warning_information"
TPEX_WARNING_NOTE = f"{TPEX_OPENAPI}/tpex_trading_warning_note"
ALERT_DAYS = 30
ALERT_CODE = re.compile(r"\d{4}|00\d{3,4}[A-Z]?")       # 股票與 ETF（排除權證 03xxxx、債券等）；與上面的 STOCK_CODE（搜尋清單用）規則不同，不可同名


def _period(s: Any) -> tuple[str | None, str | None]:
    """處置期間：'115/11/23～115/11/27'（證交所）、'1151120~1151126'（櫃買）→ 西元起訖"""
    parts = re.split(r"\s*[～~]\s*", str(s or "").strip())
    return (roc_to_iso(parts[0]), roc_to_iso(parts[1])) if len(parts) == 2 else (None, None)


def _roc_text_date(s: Any) -> str | None:
    """'115年11月19日至115年11月20日連續二次' → 最後一個日期 '2026-11-20'"""
    m = re.findall(r"(\d{2,3})年(\d{1,2})月(\d{1,2})日", str(s or ""))
    return f"{int(m[-1][0]) + 1911:04d}-{int(m[-1][1]):02d}-{int(m[-1][2]):02d}" if m else None


def parse_disposal(rows: Any, market: str) -> list[dict]:
    out = []
    for r in rows if isinstance(rows, list) else []:
        code = str(pick(r, "Code", "SecuritiesCompanyCode") or "").strip()
        start, end = _period(pick(r, "DispositionPeriod"))
        if not ALERT_CODE.fullmatch(code) or not end:
            continue
        detail = re.sub(r"\s+", " ", str(pick(r, "Detail", "DisposalCondition") or "")).strip()
        m = re.search(r"約每[^）)，,]{1,6}?分鐘撮合一次", detail)
        out.append({"code": code, "name": str(pick(r, "Name", "CompanyName") or "").strip(), "market": market,
                    "date": roc_to_iso(pick(r, "Date")), "start": start, "end": end,
                    "reason": str(pick(r, "ReasonsOfDisposition", "DispositionReasons") or "").strip() or None,
                    "level": str(pick(r, "DispositionMeasures") or "").strip() or None,   # 第一次處置 / 第二次處置（證交所）
                    "match": m.group(0) if m else None, "detail": detail[:600] or None})
    return out


def parse_notice(rows: Any, market: str) -> list[dict]:
    out = []
    for r in rows if isinstance(rows, list) else []:
        code = str(pick(r, "Code", "SecuritiesCompanyCode") or "").strip()
        d = roc_to_iso(pick(r, "Date"))
        if not ALERT_CODE.fullmatch(code) or not d:            # 證交所非交易日回傳一筆空白列
            continue
        n = to_num(pick(r, "NumberOfAnnouncement"))
        out.append({"code": code, "name": str(pick(r, "Name", "CompanyName") or "").strip(), "market": market, "date": d,
                    "info": str(pick(r, "TradingInfoForAttention", "TradingInformation") or "").strip() or None,
                    "count": int(n) if n else None})
    return out


def parse_watch(rows: Any, market: str) -> list[dict]:
    out = []
    for r in rows if isinstance(rows, list) else []:
        code = str(pick(r, "Code", "SecuritiesCompanyCode") or "").strip()
        text = str(pick(r, "RecentlyMetAttentionSecuritiesCriteria", "AccumulationSituation") or "").strip()
        if not ALERT_CODE.fullmatch(code) or not text:
            continue
        out.append({"code": code, "name": str(pick(r, "Name", "CompanyName") or "").strip(), "market": market,
                    "date": _roc_text_date(text) or roc_to_iso(pick(r, "Date")), "text": text})
    return out


def update_alerts(tx, report: SourceReport, out: Path, today: dt.date) -> dict[str, int]:
    """
    注意 / 處置 / 可能處置 → alerts.json。官方只給「目前」的清單 → 與上一份合併，保留近 30 天的注意紀錄
    （網頁據此算「近 30 天被注意幾次」）。某個市場抓失敗時沿用上一份該市場的資料。
    """
    path = out / "alerts.json"
    prev = _read_json(path) or {}
    since = (today - dt.timedelta(days=ALERT_DAYS)).isoformat()
    srcs = {"twse": (TWSE_PUNISH, TWSE_NOTICE, TWSE_NOTETRANS), "tpex": (TPEX_DISPOSAL, TPEX_WARNING, TPEX_WARNING_NOTE)}
    fresh: dict[str, dict] = {}
    for market, (u_disp, u_note, u_watch) in srcs.items():
        name = f"{market}_alerts"
        res = report.run(name, lambda a=u_disp, b=u_note, c=u_watch, m=market: {
            "disposal": parse_disposal(tx.get_json(a), m), "notice": parse_notice(tx.get_json(b), m),
            "watch": parse_watch(tx.get_json(c), m)}, count=lambda r: sum(len(v) for v in r.values()))
        if res is not None:
            fresh[market] = res
            it = report.items[name]
            it["ok"] = True
            it["note"] = f"處置 {len(res['disposal'])}、注意 {len(res['notice'])}、可能處置 {len(res['watch'])}（股票與 ETF）"
    if not fresh:
        return {path.name: path.stat().st_size} if path.exists() else {}

    def merge(kind: str, key: Callable[[dict], tuple], keep: Callable[[dict], bool]) -> list[dict]:
        rows = {}
        for x in prev.get(kind) or []:                       # 上一份：抓失敗的市場整份沿用；成功的市場只留還在期間內的歷史
            if keep(x) and (x.get("market") not in fresh or kind != "watch"):
                rows[key(x)] = x
        for m in fresh.values():
            for x in m[kind]:
                rows[key(x)] = x
        return list(rows.values())

    data = {
        "asOf": today.isoformat(),
        "disposal": sorted(merge("disposal", lambda x: (x["code"], x["start"]), lambda x: (x.get("end") or "") >= since),
                           key=lambda x: (x["start"] or "", x["code"]), reverse=True),
        "notice": sorted(merge("notice", lambda x: (x["code"], x["date"]), lambda x: (x.get("date") or "") >= since),
                         key=lambda x: (x["date"], x["code"]), reverse=True),
        "watch": sorted(merge("watch", lambda x: (x["code"],), lambda x: True), key=lambda x: x["code"]),
    }
    return {path.name: write_json(path, data)}


# ──────────────────────────────────────────────────────────────────────
# 重大訊息（證交所 t187ap04_L、櫃買 mopsfin_t187ap04_O，每日，免 token）→ news.json / news_all.json
#   官方每天清晨公布「前一個發言日」的完整清單（櫃買約再晚一天），沒有歷史 → 每次執行合併累積，保留近 30 天
#   news.json     追蹤清單（含說明開頭），個股頁背景載入
#   news_all.json 其他上市櫃公司（只留主旨），查清單外的個股才載入
#   kind / eventDate：法人說明會、提報財報的董事會日期 → 事件時間表（日期還沒到的公告超過 30 天也保留）
# ──────────────────────────────────────────────────────────────────────
TWSE_NEWS = f"{TWSE_OPENAPI}/opendata/t187ap04_L"
TPEX_NEWS = f"{TPEX_OPENAPI}/mopsfin_t187ap04_O"
NEWS_DAYS = 30
NEWS_COLS = ["date", "time", "subject", "clause", "kind", "eventDate", "detail"]
NEWS_DETAIL = 240                         # 說明只留開頭（全文到公開資訊觀測站看）
_ROC_DATE = r"(?:民國)?\s*(\d{2,3})\s*[/年.]\s*(\d{1,2})\s*[/月.]\s*(\d{1,2})"


def _strip_keys(r: dict) -> dict:
    """官方 JSON 的欄位名稱偶有多餘空白（證交所重大訊息的「主旨 」）"""
    return {str(k).strip(): v for k, v in r.items()}


def _one_line(s: Any) -> str:
    """公告內文的硬換行：中文字之間直接接起來，其他地方留一個空白"""
    t = re.sub(r"(?<=[\u3000-\u9fff\uff00-\uffef])\s*[\r\n]+\s*(?=[\u3000-\u9fff\uff00-\uffef])", "", str(s or ""))
    return re.sub(r"\s+", " ", t).strip()


def _find_date(pattern: str, text: str) -> str | None:
    m = re.search(pattern + r"[:：]?\s*" + _ROC_DATE, text)
    if not m:
        return None
    try:
        return dt.date(int(m[1]) + 1911, int(m[2]), int(m[3])).isoformat()
    except ValueError:
        return None


def news_event(subject: str, detail: str, fact_date: str | None) -> tuple[str | None, str | None]:
    """
    公告 → (事件類型, 事件日期)。只認兩種有固定格式的預告：
      conf  法人說明會：說明的「召開法人說明會之日期」，沒有就用事實發生日（官方定義 = 召開日）
      board 提報財報的董事會：說明的「董事會預計召開日期」（找不到日期就不列，不猜）
    """
    if re.search(r"董事會.{0,8}召開日期", subject) and re.search(r"財務|財報|自結", subject + detail):
        d = _find_date(r"董事會(?:預計)?召開日期", detail)
        return ("board", d) if d else (None, None)
    if re.search(r"法人說明會|法說會", subject):
        d = _find_date(r"法人說明會之日期", detail) or fact_date
        return ("conf", d) if d else (None, None)
    return None, None


def parse_news(rows: Any) -> dict[str, list[list]]:
    """→ {代號: [NEWS_COLS 列]}；兩個市場的欄位名稱不同（櫃買的代號、名稱是英文欄位）"""
    out: dict[str, list[list]] = {}
    rows = [_strip_keys(r) for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    for r in rows:
        code, d = _code(r), roc_to_iso(pick(r, "發言日期"))
        subject = _one_line(pick(r, "主旨"))
        if not code or not d or not subject:
            continue
        t = re.sub(r"\D", "", str(pick(r, "發言時間") or "")).zfill(6)            # '70003' → 07:00:03
        raw = str(pick(r, "說明") or "")
        kind, ev = news_event(subject, _one_line(raw), roc_to_iso(pick(r, "事實發生日")))
        detail = _one_line(raw)
        out.setdefault(code, []).append([
            d, f"{t[:2]}:{t[2:4]}", subject[:160], str(pick(r, "符合條款") or "").strip() or None, kind, ev,
            detail[:NEWS_DETAIL] + ("…" if len(detail) > NEWS_DETAIL else "") or None])
    if rows and not out:
        raise RuntimeError(f"有 {len(rows)} 筆但解析不出來，欄位：{'、'.join(list(rows[0])[:12])}")
    return out


def update_news(tx, report: SourceReport, out: Path, today: dt.date, codes: list[str]) -> dict[str, int]:
    wp, ap = out / "news.json", out / "news_all.json"
    prev_w, prev_a = _read_json(wp) or {}, _read_json(ap) or {}
    rows: dict[str, dict[tuple, list]] = {}

    def add(code: str, r: list) -> None:
        rows.setdefault(code, {})[(r[0], r[1], re.sub(r"\s", "", r[2]))] = r

    for prev in (prev_a, prev_w):                                    # 清單有增減時，兩份之間互相搬移
        for code, rs in (prev.get("rows") or {}).items():
            for r in rs:
                add(code, (list(r) + [None] * len(NEWS_COLS))[:len(NEWS_COLS)])
    as_of = dict(prev_w.get("asOf") or {})
    first = []
    for market, url in (("twse", TWSE_NEWS), ("tpex", TPEX_NEWS)):
        res = report.run(f"{market}_news", lambda u=url: parse_news(tx.get_json(u)),
                         count=lambda r: sum(len(v) for v in r.values()))
        if res == {}:                                                # 連假時清單可能是空的，不算失敗
            report.items[f"{market}_news"].update(ok=True, note="前一日沒有公告")
        if not res:
            continue
        dates = [r[0] for rs in res.values() for r in rs]
        as_of[market] = max(dates + [as_of.get(market) or ""])
        first.append(min(dates))
        for code, rs in res.items():
            for r in rs:
                add(code, r)
    if not as_of:                                                    # 從來沒成功過 → 不寫檔（網頁顯示 N/A）
        return {}
    since = (today - dt.timedelta(days=NEWS_DAYS)).isoformat()
    keep = {c: sorted((r for r in m.values() if r[0] >= since or (r[5] and r[5] >= today.isoformat())),
                      key=lambda r: (r[0], r[1]), reverse=True) for c, m in rows.items()}
    started = prev_w.get("since") or min(first, default=today.isoformat())
    base = {"asOf": as_of, "since": started, "days": NEWS_DAYS}
    watch = set(codes)
    return {
        wp.name: write_json(wp, {**base, "cols": NEWS_COLS, "rows": {c: keep[c] for c in codes if keep.get(c)}}),
        ap.name: write_json(ap, {**base, "cols": NEWS_COLS[:-1],
                                 "rows": {c: [r[:-1] for r in rs] for c, rs in sorted(keep.items()) if rs and c not in watch}}),
    }


# ──────────────────────────────────────────────────────────────────────
# 公司事件（證交所、櫃買 OpenAPI，每天抓一次，免 token）→ events.json
#   exdiv 除權除息預告表：TWT48U_ALL、tpex_exright_prepost
#   agm   股東常會 / 臨時會日期：t187ap41_L、t187ap41_O（櫃買這支沒有 mopsfin_ 前綴）
# 只留今天以後的日期；某個來源失敗時沿用上一份。月營收、財報期限由網頁依規定日期計算（analytics.js）
# ──────────────────────────────────────────────────────────────────────
EVENT_SOURCES = {
    "exdiv": {"twse": f"{TWSE_OPENAPI}/exchangeReport/TWT48U_ALL", "tpex": f"{TPEX_OPENAPI}/tpex_exright_prepost"},
    "agm": {"twse": f"{TWSE_OPENAPI}/opendata/t187ap41_L", "tpex": f"{TPEX_OPENAPI}/t187ap41_O"},
}


def parse_exdiv(rows: Any) -> dict[str, list[list]]:
    """→ {代號: [[除權息日, '息'|'權'|'權息', 現金股利或 None（尚未公告）]]}（櫃買欄位名稱官方拼成 ExRrights）"""
    out: dict[str, list[list]] = {}
    for r in rows if isinstance(rows, list) else []:
        code = _code(r)
        d = roc_to_iso(pick(r, "ExRrightsExDividendDate", "ExRightsExDividendDate", "Date"))
        kind = str(pick(r, "Exdividend", "ExRrightsExDividend", "ExRightsExDividend") or "").strip().removeprefix("除")
        if code and d and kind:
            cash = to_num(pick(r, "CashDividend"))
            out.setdefault(code, []).append([d, kind, cash if cash else None])
    if rows and not out:
        raise RuntimeError(f"有 {len(rows)} 筆但解析不出來，欄位：{'、'.join(list(rows[0])[:12])}")
    return out


def parse_agm(rows: Any) -> dict[str, list[list]]:
    """→ {代號: [[開會日期, '常會'|'臨時會', 是否改選董監]]}"""
    out: dict[str, list[list]] = {}
    rows = [_strip_keys(r) for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    for r in rows:
        code = _code(r)
        d = roc_to_iso(pick(r, "開會日期", "MeetingDate", "DateOfMeeting"))
        if code and d:
            kind = str(pick(r, "股東常(臨時)會", "股東常（臨時）會", "MeetingType") or "").strip()
            out.setdefault(code, []).append([d, kind or "股東會", str(pick(r, "是否改選董監") or "").strip() == "是"])
    if rows and not out:
        raise RuntimeError(f"有 {len(rows)} 筆但解析不出來，欄位：{'、'.join(list(rows[0])[:12])}")
    return out


def update_events(tx, report: SourceReport, out: Path, today: dt.date) -> dict[str, int]:
    path = out / "events.json"
    prev = _read_json(path) or {}
    data: dict[str, dict] = {}
    parsers = {"exdiv": parse_exdiv, "agm": parse_agm}
    for kind, srcs in EVENT_SOURCES.items():
        for market, url in srcs.items():
            old = (prev.get(kind) or {}).get(market) or {}
            entry = old
            if old.get("asOf") != today.isoformat():                 # 每天一次；失敗的下次執行再試
                res = report.run(f"{market}_{kind}", lambda u=url, f=parsers[kind]: f(tx.get_json(u)),
                                 count=lambda r: sum(len(v) for v in r.values()))
                if res:
                    entry = {"asOf": today.isoformat(), "rows": res}
            if entry:
                rows = {c: sorted(x for x in rs if x[0] >= today.isoformat()) for c, rs in (entry.get("rows") or {}).items()}
                data.setdefault(kind, {})[market] = {"asOf": entry.get("asOf"), "rows": {c: rs for c, rs in sorted(rows.items()) if rs}}
    if not data:
        return {path.name: path.stat().st_size} if path.exists() else {}
    return {path.name: write_json(path, data)}


# ──────────────────────────────────────────────────────────────────────
# 期貨 / 選擇權（期交所 OpenAPI，每日，免 token）→ 總經列兩張卡片
#   fut_oi：外資台指期貨淨未平倉（口）；附投信、自營商
#   pcr：臺指選擇權 Put/Call 未平倉比（%）；附成交量比
# ──────────────────────────────────────────────────────────────────────
TAIFEX_OPENAPI = "https://openapi.taifex.com.tw/v1"
TAIFEX_FUT_INST = f"{TAIFEX_OPENAPI}/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
TAIFEX_PCR = f"{TAIFEX_OPENAPI}/PutCallRatio"
DERIV_KEYS = ("fut_oi", "pcr")


def parse_fut_inst(rows: Any) -> tuple[str, dict[str, float | None]]:
    """三大法人各期貨契約（依日期）→ (日期, {foreign, trust, dealer} 臺股期貨淨未平倉口數)"""
    date, by = None, {}
    for r in rows if isinstance(rows, list) else []:
        if str(r.get("ContractCode", "")).strip() not in ("臺股期貨", "台股期貨"):
            continue
        who = str(r.get("Item", ""))
        k = "foreign" if "外資" in who else "trust" if "投信" in who else "dealer" if "自營" in who else None
        if k:
            by[k] = to_num(pick(r, "OpenInterest(Net)", "OpenInterestNet"))
            date = _ymd(r.get("Date")) or date
    if not date or by.get("foreign") is None:
        raise RuntimeError("找不到臺股期貨外資未平倉（欄位名稱可能改變）")
    return date, by


FUT_BACKFILL_DAYS = 400       # 外資台指期歷史不到 60 天時，用 FinMind 一次補約一年（1 次請求）


def fut_from_finmind(tx, since: str) -> dict[str, dict[str, float | None]]:
    """FinMind TaiwanFuturesInstitutionalInvestors（TX = 臺股期貨大台）→ {日期: {foreign, trust, dealer} 淨未平倉口數}"""
    by: dict[str, dict] = {}
    for r in finmind(tx, "TaiwanFuturesInstitutionalInvestors", "TX", since):
        who = str(r.get("institutional_investors", ""))
        k = "foreign" if "外資" in who else "trust" if "投信" in who else "dealer" if "自營" in who else None
        lo, sh, d = to_num(r.get("long_open_interest_balance_volume")), to_num(r.get("short_open_interest_balance_volume")), r.get("date")
        if k and d and lo is not None and sh is not None:
            by.setdefault(d, {})[k] = lo - sh
    return {d: v for d, v in by.items() if v.get("foreign") is not None}


def _opt_expiry(code: str) -> dt.date | None:
    """
    臺指選擇權契約代號 → 到期日：202701 月選（第 3 個週三）、202612W4 週三週選（第 4 個週三）、
    202612F3 週五週選（第 3 個週五）。遇假日順延的情況不處理（少數幾天 P/C 會略有差異）
    """
    m = re.fullmatch(r"(\d{4})(\d{2})(?:([WF])(\d))?", str(code).strip())
    if not m:
        return None
    y, mo, kind, n = int(m[1]), int(m[2]), m[3], int(m[4] or 3)
    wd = 4 if kind == "F" else 2
    first = dt.date(y, mo, 1)
    d = first + dt.timedelta(days=(wd - first.weekday()) % 7 + 7 * (n - 1))
    return d if d.month == mo else None


def pcr_from_finmind(tx, day: str) -> tuple[float, float] | None:
    """
    FinMind TaiwanOptionDaily（TXO，單日約 6,000 筆、1.4 MB）→ (未平倉 P/C %, 成交量 P/C %)，算法對照期交所 PutCallRatio：
      未平倉：一般交易時段、排除「當天到期」的契約（期交所公布的是結算後的未平倉）
      成交量：含盤後交易時段、全部契約
    2026-12-18 實測：未平倉 30,645 / 80,626 = 38.01%、成交量 406,742 / 456,156 = 89.17%，與期交所一致
    """
    rows = finmind(tx, "TaiwanOptionDaily", "TXO", day)
    rows = [r for r in rows if r.get("date") == day]
    if not rows:
        return None
    exp = dt.date.fromisoformat(day)
    oi = {"put": 0.0, "call": 0.0}
    vol = {"put": 0.0, "call": 0.0}
    for r in rows:
        cp = r.get("call_put")
        if cp not in oi:
            continue
        vol[cp] += to_num(r.get("volume")) or 0
        if r.get("trading_session", "position") == "position" and _opt_expiry(r.get("contract_date", "")) != exp:
            oi[cp] += to_num(r.get("open_interest")) or 0
    if not oi["call"] or not vol["call"]:
        return None
    return round(oi["put"] / oi["call"] * 100, 2), round(vol["put"] / vol["call"] * 100, 2)


def fetch_derivs(tx, report: SourceReport, out: Path, use_finmind: bool = True) -> list[dict]:
    """
    期交所 OpenAPI 優先（Accept 只給 JSON，否則會拿到 CSV）；失敗，或還沒有最近一個交易日的資料時改用 FinMind
    （OpenAPI 當天晚上仍是前一個交易日，FinMind 當天傍晚就有）。之後 OpenAPI 補上時以期交所為準。
    外資台指期歷史不足時一次用 FinMind 補約一年。
    """
    old = ((_read_json(out / "macro_hist.json") or {}).get("items") or {})
    items = []
    day = ((_read_json(out / "market.json") or {}).get("asOf") or {}).get("twse") or ""       # 最近一個交易日（證交所收盤日）

    def card(key: str, label: str, hist: dict, extra: dict, unit: str, source: str) -> dict | None:
        d, c = hist["dates"], hist["close"]
        if not c:
            return None
        v, p = c[-1], (c[-2] if len(c) > 1 else None)
        return {"key": key, "label": label, "source": source, "value": v, "prev": p,
                "change": round(v - p, 2) if p is not None else None,
                "changePct": round((v / p - 1) * 100, 2) if p and unit != "口" else None,
                "time": d[-1], "day": d[-1], "unit": unit, "hist": hist, **extra}

    def fallback_ok(name: str, why: str, rows: int) -> None:
        err = report.items.get(name, {}).get("error") or report.items.get(name, {}).get("note") or ""
        report.items[name] = {"ok": True, "rows": rows, "ms": 0, "note": f"{why}（期交所 OpenAPI：{str(err)[:60]}）"}

    # ── 外資台指期淨未平倉 ──
    pts: dict[str, dict] = {}
    src = "期交所"
    res = report.run("taifex_fut_inst", lambda: parse_fut_inst(tx.get_json(TAIFEX_FUT_INST, kind="json")), count=lambda r: len(r[1]))
    if res:
        pts[res[0]] = res[1]
    oh = old.get("fut_oi") or {}
    short = len(oh.get("dates") or []) < 60
    late = bool(res) and res[0] < day and day not in (oh.get("dates") or [])
    if use_finmind and (not res or short or late):
        last = (oh.get("dates") or [None])[-1]
        since = (now_tpe().date() - dt.timedelta(days=FUT_BACKFILL_DAYS)).isoformat() if short or not last else last
        try:
            fm = fut_from_finmind(tx, since)
        except QuotaExceeded:
            raise
        except Exception as e:
            fm = {}
            log(f"FinMind 期貨法人也失敗：{str(e)[:100]}")
        for d, v in fm.items():
            pts.setdefault(d, v)                     # 同一天以期交所為準
        if fm and not res:
            src = "FinMind（期交所）"
            fallback_ok("taifex_fut_inst", f"改用 FinMind，補 {len(fm)} 天", len(fm))
        elif late and day in fm:
            src = "FinMind（期交所）"
            report.items["taifex_fut_inst"]["note"] = f"期交所 OpenAPI 只到 {res[0]}，{day} 用 FinMind"
        elif fm:
            report.items["taifex_fut_inst"]["note"] = f"另用 FinMind 補歷史 {len(fm)} 天"
    if pts:
        hist = _merge_hist(oh or None, {d: v["foreign"] for d, v in pts.items()},
                           {"trust": {d: v.get("trust") for d, v in pts.items()},
                            "dealer": {d: v.get("dealer") for d, v in pts.items()}})
        lastd = hist["dates"][-1]
        lv = pts.get(lastd) or {}
        item = card("fut_oi", "外資台指淨單(口)", hist, {
            "trust": lv.get("trust", hist["trust"][-1] if hist.get("trust") else None),
            "dealer": lv.get("dealer", hist["dealer"][-1] if hist.get("dealer") else None),
            "note": "外資及陸資在臺股期貨（大台）的多單減空單未平倉口數；負數 = 淨空單。只計大台，不含小台、微台",
        }, "口", src if not res or res[0] >= lastd else "FinMind（期交所）")
        if item:
            items.append(item)

    # ── 臺指選擇權 Put/Call 比 ──
    def pcr():
        rows = tx.get_json(TAIFEX_PCR, kind="json")
        rows = [r for r in rows if isinstance(r, dict) and _ymd(r.get("Date"))] if isinstance(rows, list) else []
        if not rows:
            raise RuntimeError("沒有 Put/Call 比資料")
        return rows
    res = report.run("taifex_pcr", pcr)
    ph = old.get("pcr") or {}
    pts_p = {_ymd(r["Date"]): to_num(r.get("PutCallOIRatio%")) for r in res or []}
    vol = {_ymd(r["Date"]): to_num(r.get("PutCallVolumeRatio%")) for r in res or []}
    src_p, newest = "期交所", max(pts_p, default="")
    if newest < day or not res:
        # 只算最近一個交易日，已經有就不重抓（單日 1.4 MB）
        if use_finmind and day and day not in (ph.get("dates") or []):
            try:
                got = pcr_from_finmind(tx, day)
            except QuotaExceeded:
                raise
            except Exception as e:
                got = None
                log(f"FinMind 選擇權也失敗：{str(e)[:100]}")
            if got:
                pts_p[day], vol[day] = got
                src_p = "FinMind（期交所）"
                if res:
                    report.items["taifex_pcr"]["note"] = f"期交所 OpenAPI 只到 {newest}，{day} 用 FinMind 選擇權日成交計算"
                else:
                    fallback_ok("taifex_pcr", f"改用 FinMind 選擇權日成交計算 {day}", 1)
        elif not res and ph.get("dates"):
            fallback_ok("taifex_pcr", f"已有 {ph['dates'][-1]}，不重算", 0)
    if pts_p or ph.get("dates"):
        hist = _merge_hist(ph or None, pts_p, {"vol": vol})
        item = card("pcr", "P/C 未平倉比", hist, {
            "vol": hist["vol"][-1] if hist.get("vol") else None,
            "note": "臺指選擇權：賣權（Put）未平倉口數 ÷ 買權（Call）未平倉口數",
        }, "%", src_p if not res or newest >= hist["dates"][-1] else "FinMind（期交所）")
        if item:
            items.append(item)
    prev_items = {i.get("key"): i for i in (_read_json(out / "macro.json") or {}).get("items", [])}
    have = {i["key"] for i in items}
    items += [prev_items[k] for k in DERIV_KEYS if k not in have and k in prev_items]     # 抓失敗：沿用上一份
    return items


# ──────────────────────────────────────────────────────────────────────
# 借券賣出餘額（證交所 TWT93U、櫃買 sbl「信用額度總量管制餘額表」，每日晚間約 20:30 / 22:30 更新）
#   兩者欄位相同：[0]代號 [1]名稱 [2–7]融券（前日、賣出、買進、現券、今日餘額、限額）
#   [8–13]借券賣出（前日餘額、當日賣出、當日還券、當日調整、當日餘額、次一營業日可借券賣出限額）
#   → sbl.json（追蹤清單逐日累積）、sbl_all.json（全市場最新一天，併入 screen.json）
# ──────────────────────────────────────────────────────────────────────
TWSE_SBL = "https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U"
TPEX_SBL = "https://www.tpex.org.tw/www/zh-tw/margin/sbl"
SBL_DAYS = 120               # 追蹤清單保留的交易日數
SBL_BACKFILL = 8             # 每次執行、每個市場最多往前補幾個交易日（證交所 www 站有防爬）
SBL_COLS = ["date", "bal", "prev", "sell", "ret", "short"]       # 張：借券賣出餘額、前日餘額、當日借券賣出、當日還券、融券餘額


def parse_sbl(payload: Any) -> tuple[str | None, dict[str, list]]:
    if not isinstance(payload, dict):
        return None, {}
    tb = payload["tables"][0] if payload.get("tables") else payload        # 櫃買包在 tables 裡
    fields, data = tb.get("fields") or [], tb.get("data") or []
    if not data:
        return None, {}                                                     # 非交易日：沒有資料
    if len(fields) < 13 or "餘額" not in str(fields[12]) or "賣出" not in str(fields[9]):
        raise RuntimeError(f"欄位格式改變：{fields[:14]}")
    lots = lambda v: int(round(to_num(v) / 1000)) if to_num(v) is not None else None  # 股 → 張
    rows = {}
    for r in data:
        code = str(r[0]).strip()
        if ALERT_CODE.fullmatch(code) and len(r) > 12:
            rows[code] = [lots(r[12]), lots(r[8]), lots(r[9]), lots(r[10]), lots(r[6])]
    return _ymd(payload.get("date") or tb.get("date")), rows


def sbl_pack(rows: dict[str, dict[str, list]]) -> dict:
    """
    sbl.json（個股頁背景載入，日期共用一份以縮小檔案）：
      dates 共用日期、bal {代號: 借券賣出餘額（與 dates 對齊，缺的日子 null）}、
      last {代號: 最新一天完整一列 [日期, 餘額, 前日餘額, 當日賣出, 當日還券, 融券餘額]}
    """
    dates = sorted({d for v in rows.values() for d in v})[-SBL_DAYS:]
    bal, last = {}, {}
    for c, v in rows.items():
        if not v:
            continue
        bal[c] = [v[d][1] if d in v else None for d in dates]
        last[c] = v[max(v)]
    return {"cols": SBL_COLS, "dates": dates, "bal": bal, "last": last}


def sbl_rows_of(prev: dict) -> dict[str, dict[str, list]]:
    """sbl_pack() 的反向：讀上一份 sbl.json → {代號: {日期: 列}}（只有最新一天有完整欄位）"""
    dates = prev.get("dates") or []
    rows: dict[str, dict[str, list]] = {}
    for c, vals in (prev.get("bal") or {}).items():
        rows[c] = {d: [d, v, None, None, None, None] for d, v in zip(dates, vals) if v is not None}
    for c, r in (prev.get("last") or {}).items():
        rows.setdefault(c, {})[r[0]] = list(r)
    return rows


def update_sbl(tx, report: SourceReport, out: Path, today: dt.date, codes: list[str]) -> dict[str, int]:
    sp, ap = out / "sbl.json", out / "sbl_all.json"
    prev, prev_all = _read_json(sp) or {}, _read_json(ap) or {}
    rows: dict[str, dict[str, list]] = sbl_rows_of(prev)
    seen: dict[str, set] = {m: set(v) for m, v in (prev.get("days") or {}).items()}
    trade_days = [d for d in (read_bench(out).get("tw") or {}).get("dates") or [] if d <= today.isoformat()][-SBL_DAYS:]
    want = set(codes)
    all_out = {m: prev_all.get(m) for m in ("twse", "tpex") if prev_all.get(m)}

    def get(market: str, day: str | None):
        if market == "twse":
            params = {"response": "json", **({"date": day.replace("-", "")} if day else {})}
            return parse_sbl(tx.get_json(TWSE_SBL, params, kind="twse_www"))
        params = {"response": "json", **({"date": day.replace("-", "/")} if day else {})}
        return parse_sbl(tx.get_json(TPEX_SBL, params))

    def keep(market: str, day: str, data: dict) -> None:
        seen.setdefault(market, set()).add(day)
        for c in want & data.keys():
            rows.setdefault(c, {})[day] = [day, *data[c]]

    for market in ("twse", "tpex"):
        def run(m=market) -> tuple[str, int, int]:
            day, data = get(m, None)
            if not day:
                raise RuntimeError("沒有資料（非交易日或尚未更新）")
            keep(m, day, data)
            all_out[m] = {"asOf": day, "cols": ["bal", "chg"],
                          "rows": {c: [x[0], x[0] - x[1] if x[0] is not None and x[1] is not None else None] for c, x in data.items()}}
            filled = 0
            todo = [d for d in reversed(trade_days) if d < day and d not in seen.get(m, set())][:SBL_BACKFILL]
            for d in todo:                                    # 往前補：第一次執行時累積歷史，之後每天只補缺的
                try:
                    got, more = get(m, d)
                except Exception:  # 補歷史失敗不影響最新一天
                    break
                seen.setdefault(m, set()).add(d)
                if got == d:
                    keep(m, d, more)
                    filled += 1
            return day, len(data), filled
        res = report.run(f"{market}_sbl", run, count=lambda r: r[1])
        if res:
            report.items[f"{market}_sbl"]["note"] = f"資料日期 {res[0]}" + (f"，補歷史 {res[2]} 天" if res[2] else "")
    if not any(report.items.get(f"{m}_sbl", {}).get("ok") for m in ("twse", "tpex")):
        return {p.name: p.stat().st_size for p in (sp, ap) if p.exists()}
    asof = max((x.get("asOf") or "" for x in all_out.values()), default=None)
    sizes = {sp.name: write_json(sp, {"asOf": asof, **sbl_pack({c: v for c, v in rows.items() if c in want}),
                                      "days": {m: sorted(v)[-SBL_DAYS:] for m, v in seen.items()}})}
    sizes[ap.name] = write_json(ap, all_out)
    return sizes


# ──────────────────────────────────────────────────────────────────────
# 上市 / 上櫃日期（證交所 t187ap03_L、櫃買 mopsfin_t187ap03_O 公司基本資料）→ companies.json
#   資料驗證用：上市前的興櫃期間、上市後前 5 個交易日沒有漲跌幅限制，價格跳動不算異常
#   基本資料很少變動 → 完整更新或超過 7 天才重抓（約 2 MB，不花 FinMind）
# ──────────────────────────────────────────────────────────────────────
TWSE_COMPANY = f"{TWSE_OPENAPI}/opendata/t187ap03_L"
TPEX_COMPANY = f"{TPEX_OPENAPI}/mopsfin_t187ap03_O"
COMPANY_DAYS = 7


def parse_companies(rows: Any) -> dict[str, list]:
    out = {}
    for r in rows if isinstance(rows, list) else []:
        code = _code(r)
        listed = roc_to_iso(pick(r, "上市日期", "DateOfListing", "上櫃日期"))
        if code and listed:
            out[code] = [listed]
    return out


def update_companies(tx, report: SourceReport, out: Path, today: dt.date, force: bool) -> dict[str, int]:
    path = out / "companies.json"
    prev = _read_json(path) or {}
    fresh = prev.get("asOf") and prev["asOf"] >= (today - dt.timedelta(days=COMPANY_DAYS)).isoformat()
    if fresh and not force:
        return {path.name: path.stat().st_size}
    rows = dict(prev.get("rows") or {})
    got = 0
    for market, url in (("twse", TWSE_COMPANY), ("tpex", TPEX_COMPANY)):
        res = report.run(f"{market}_companies", lambda u=url: parse_companies(tx.get_json(u)))
        if res:
            rows.update(res)
            got += 1
    if not got:
        return {path.name: path.stat().st_size} if path.exists() else {}
    return {path.name: write_json(path, {"asOf": today.isoformat(), "cols": ["listed"], "rows": rows})}


def add_company_cols(screen: dict, out: Path) -> dict:
    """選股表加上上市（櫃）日期（重複執行時先拿掉舊欄位）"""
    rows = (_read_json(out / "companies.json") or {}).get("rows") or {}
    extra = ["listed"]
    keep = [i for i, c in enumerate(screen["cols"]) if c not in extra]
    code_i = screen["cols"].index("code")
    screen["cols"] = [screen["cols"][i] for i in keep] + extra
    for n, r in enumerate(screen["rows"]):
        x = rows.get(r[code_i])
        screen["rows"][n] = [r[i] for i in keep] + [x[0] if x else None]
    return screen


def add_sbl_cols(screen: dict, out: Path) -> dict:
    """選股表加上借券賣出餘額（張）與日增減（重複執行時先拿掉舊欄位）"""
    sa = _read_json(out / "sbl_all.json") or {}
    extra = ["sbl", "sblChg"]
    rows = {}
    for m in ("twse", "tpex"):
        rows.update((sa.get(m) or {}).get("rows") or {})
    keep = [i for i, c in enumerate(screen["cols"]) if c not in extra]
    code_i = screen["cols"].index("code")
    screen["cols"] = [screen["cols"][i] for i in keep] + extra
    for n, r in enumerate(screen["rows"]):
        x = rows.get(r[code_i])
        screen["rows"][n] = [r[i] for i in keep] + (list(x[:2]) if x else [None, None])
    if sa:
        screen["asOf"] = {**screen.get("asOf", {}), "sbl": max((v.get("asOf") or "" for v in sa.values() if isinstance(v, dict)), default=None)}
    return screen


# ──────────────────────────────────────────────────────────────────────
# 全市場選股（screen.json）：只用證交所 / 櫃買開放資料，不花 FinMind 額度
#   月營收：上市 t187ap05_L、上櫃 mopsfin_t187ap05_O（每月一次，全部公司一個檔案）
#   損益表：上市 t187ap06_L_*、上櫃 mopsfin_t187ap06_O_*（最新一季累計；一般業 / 金融 / 證券 / 金控 / 保險 / 異業）
#   本益比、股價淨值比、殖利率、成交量、法人：沿用 market.json
# 篩選條件在網頁端（assets/js/screen.js），這裡只整理資料。
# ──────────────────────────────────────────────────────────────────────
INCOME_KINDS = ["ci", "basi", "bd", "fh", "ins", "mim"]
SCREEN_COLS = ["code", "name", "market", "industry", "close", "chgPct", "volume", "pe", "pb", "yield", "roe",
               "revYm", "revYoY", "revMoM", "revCumYoY", "epsPeriod", "eps", "gm", "om", "foreign", "trust"]


def _code(r: dict) -> str:
    return str(pick(r, "公司代號", "SecuritiesCompanyCode", "CompanyCode", "Code") or "").strip()


def parse_revenue(rows: list[dict]) -> dict[str, dict]:
    """月營收彙總表 → {代號: {ym, yoy, mom, cumYoy}}。資料年月 11509 → 2026-09"""
    out = {}
    for r in rows or []:
        code, ym = _code(r), str(pick(r, "資料年月", "YearMonth") or "").strip()
        if not code or not re.fullmatch(r"\d{4,5}", ym):
            continue
        out[code] = {"ym": f"{int(ym[:-2]) + 1911}-{ym[-2:]}",
                     "yoy": to_num(pick(r, "營業收入-去年同月增減(%)")),
                     "mom": to_num(pick(r, "營業收入-上月比較增減(%)")),
                     "cumYoy": to_num(pick(r, "累計營業收入-前期比較增減(%)"))}
    return out


def parse_income(rows: list[dict]) -> dict[str, dict]:
    """綜合損益表（最新一季累計）→ {代號: {period, eps, gm, om}}。金融業沒有毛利 → None"""
    out = {}
    for r in rows or []:
        code = _code(r)
        y, q = str(pick(r, "年度", "Year") or "").strip(), str(pick(r, "季別", "Season", "Quarter") or "").strip()
        eps = to_num(pick(r, "基本每股盈餘（元）", "基本每股盈餘(元)", "基本每股盈餘"))
        if not code or eps is None or not y.isdigit() or not q.isdigit():
            continue
        rev = to_num(pick(r, "營業收入", "收益合計", "淨收益"))
        gp = to_num(pick(r, "營業毛利（毛損）淨額", "營業毛利（毛損）"))
        op = to_num(pick(r, "營業利益（損失）"))
        pct = lambda v: round(v / rev * 100, 2) if v is not None and rev else None
        out[code] = {"period": f"{int(y) + 1911}Q{q}", "eps": eps, "gm": pct(gp), "om": pct(op)}
    return out


def _fetch_parts(tx, report: SourceReport, name: str, urls: list[str], parser) -> dict[str, dict]:
    """多個端點合併成一個資料源；部分失敗只記在備註。解析出 0 筆時把欄位名稱寫進備註（方便發現改版）"""
    merged, failed, keys = {}, [], None
    def fetch_all():
        nonlocal keys
        for url in urls:
            try:
                rows = tx.get_json(url)
            except Exception as e:
                failed.append(f"{url.rsplit('/', 1)[-1]}: {str(e)[:60]}")
                continue
            got = parser(rows)
            if not got and rows and isinstance(rows, list) and isinstance(rows[0], dict):
                keys = list(rows[0])[:8]
            merged.update(got)
        return merged
    report.run(name, fetch_all)
    notes = [f"失敗 {len(failed)}/{len(urls)}：" + "；".join(failed[:3])] if failed else []
    if keys and not merged:
        notes.append(f"欄位不符：{keys}")
    if notes:
        report.items[name]["note"] = "；".join(notes)
    return merged


def previous_screen(path: Path) -> tuple[dict[str, dict], dict[str, dict]]:
    """
    上一份 screen.json 的月營收與財報。新一季財報公布期間（例如 11 月中前），開放資料只剩「已公布」的公司，
    沒公布的沿用上一季，避免 EPS 一夕之間變成 N/A。
    """
    try:
        sc = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}, {}
    rev, inc = {}, {}
    for r in sc.get("rows", []):
        x = dict(zip(sc.get("cols", []), r))
        if x.get("revYm"):
            rev[x["code"]] = {"ym": x["revYm"], "yoy": x.get("revYoY"), "mom": x.get("revMoM"), "cumYoy": x.get("revCumYoY")}
        if x.get("epsPeriod"):
            inc[x["code"]] = {"period": x["epsPeriod"], "eps": x.get("eps"), "gm": x.get("gm"), "om": x.get("om")}
    return rev, inc


def build_screen(tx, report: SourceReport, market_rows: dict, stock_list: list[list[str]], asof: dict,
                 prev_path: Path | None = None) -> dict:
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {
            "twse_revenue": ([f"{TWSE_OPENAPI}/opendata/t187ap05_L"], parse_revenue),
            "tpex_revenue": ([f"{TPEX_OPENAPI}/mopsfin_t187ap05_O"], parse_revenue),
            "twse_income": ([f"{TWSE_OPENAPI}/opendata/t187ap06_L_{k}" for k in INCOME_KINDS], parse_income),
            "tpex_income": ([f"{TPEX_OPENAPI}/mopsfin_t187ap06_O_{k}" for k in INCOME_KINDS], parse_income),
        }
        futs = {k: pool.submit(_fetch_parts, tx, report, k, urls, fn) for k, (urls, fn) in jobs.items()}
        rev = futs["twse_revenue"].result() | futs["tpex_revenue"].result()
        inc = futs["twse_income"].result() | futs["tpex_income"].result()
    old_rev, old_inc = previous_screen(prev_path) if prev_path else ({}, {})
    rev = old_rev | rev                     # 新資料優先；新一期還沒公布的公司沿用上一期
    inc = old_inc | inc
    col = {c: i for i, c in enumerate(MARKET_COLS)}
    rows = []
    for code, name, market, industry in stock_list:
        m = market_rows.get(code)
        # 個股才列入：4 碼、非 ETF（00 開頭）、今天有成交資料
        if m is None or market not in ("twse", "tpex") or not re.fullmatch(r"[1-9]\d{3}", code):
            continue
        g = lambda k: m[col[k]]
        close, chg, pe, pb = g("close"), g("change"), g("pe"), g("pb")
        prev_close = close - chg if close is not None and chg is not None else None
        lots = lambda v: round(v / 1000) if v is not None else None
        r, i = rev.get(code, {}), inc.get(code, {})
        rows.append([
            code, name, market, industry, close,
            round(chg / prev_close * 100, 2) if prev_close else None,
            lots(g("volume")), pe, pb, g("yield"),
            round(pb / pe * 100, 2) if pe and pb else None,          # ROE 推估 = 股價淨值比 ÷ 本益比
            r.get("ym"), r.get("yoy"), r.get("mom"), r.get("cumYoy"),
            i.get("period"), i.get("eps"), i.get("gm"), i.get("om"),
            lots(g("foreign")), lots(g("trust")),
        ])
    periods = sorted({x[15] for x in rows if x[15]})
    months = sorted({x[11] for x in rows if x[11]})
    span = lambda v: None if not v else v[-1] if len(v) == 1 else f"{v[0]}～{v[-1]}"
    return {"asOf": {**asof, "revenue": span(months), "income": span(periods)},
            "cols": SCREEN_COLS, "rows": rows}


# ──────────────────────────────────────────────────────────────────────
# 開休市狀態：給網頁顯示「今日休市，顯示 X 日收盤；下次開盤 Y 日」
#   排定休市：證交所 holidaySchedule（國定假日、補假、春節結算日）
#   臨時休市：颱風等當天才宣布 → 收盤後證交所與加權指數都還停在前一天 → 判定今天沒開盤
# 實際「現在是否休市」由網頁依瀏覽當下的時間計算（見 assets/js/market.js），這裡只提供日期資料
# ──────────────────────────────────────────────────────────────────────
HOLIDAY_AHEAD = 120          # 往後看幾天的休市日（春節連假、接下來的事件要用）


def parse_holidays(rows: list[dict]) -> list[dict]:
    """
    證交所休市日 → [{date, name}]。
    清單中也有「國曆新年開始交易日」「農曆春節前最後交易日」這類「有開盤」的日子，必須排除。
    """
    out = []
    for r in rows or []:
        d = roc_to_iso(pick(r, "Date", "日期"))
        name = str(pick(r, "Name", "名稱") or "").strip()
        text = name + str(pick(r, "Description", "說明") or "")
        if not d or not name or "開始交易" in text or "最後交易" in text:
            continue
        out.append({"date": d, "name": name})
    return sorted(out, key=lambda x: x["date"])


def fetch_holidays(tx, today: dt.date, prev: list[dict]) -> list[dict]:
    """
    今年 + 明年（120 天內會跨年時）的休市日。
    年份要分開查：證交所在年底前就把預設年度換成明年，今年剩下的休市日會整個消失
    （2026-12-24 時 OpenAPI 只剩 2027 年，12/25 行憲紀念日不見了）。
    某一年網站取不到 → OpenAPI → 上一份；全部沒有 → 空清單（SourceReport 記為失敗）。明年的表通常 12 月才公布，之前沒有是正常的。
    """
    years = sorted({today.year, (today + dt.timedelta(days=HOLIDAY_AHEAD)).year})
    got: dict[int, list[dict]] = {}

    def add(rows: list[dict]) -> None:
        for y in years:
            part = [h for h in rows if h["date"].startswith(f"{y}-")]
            if part:
                got.setdefault(y, part)

    for y in years:
        d = _safe(lambda y=y: tx.get_json(TWSE_HOLIDAYS, {"response": "json", "date": f"{y}0101"}, kind="twse_www"))
        rows = d.get("data") if isinstance(d, dict) else None
        add(parse_holidays([dict(zip(("Date", "Name", "Description"), r)) for r in rows or [] if isinstance(r, list)]))
    if len(got) < len(years):
        rows = _safe(lambda: tx.get_json(f"{TWSE_OPENAPI}/holidaySchedule/holidaySchedule"))
        add(parse_holidays([r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []))
        add(prev)
    return [h for y in years for h in got.get(y, [])]


def detect_closures(today: dt.date, now: dt.datetime, last_trading_day: str | None,
                    taiex_day: str | None, holidays: list[dict]) -> list[str]:
    """
    臨時休市（颱風等）不在排定休市表裡，只能從資料推斷：
    證交所收盤資料與加權指數「都」停在 X 日 → X 日之後到今天的平日、非排定休市日就是沒開盤。
    今天要等 15:00 後才判斷（證交所 OpenAPI 收盤資料偶爾 14 點多才更新，避免誤判）。
    """
    if not last_trading_day or not taiex_day:
        return []
    off = {h["date"] for h in holidays}
    d = dt.date.fromisoformat(max(last_trading_day, taiex_day)) + dt.timedelta(days=1)
    out = []
    while d <= today and len(out) < 10:
        if d.weekday() < 5 and d.isoformat() not in off and (d < today or now.time() >= dt.time(15, 0)):
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def market_block(tx, report: SourceReport, today: dt.date, now: dt.datetime,
                 last_trading_day: str | None, macro: list[dict], prev: dict | None = None) -> dict:
    """prev：上一份 meta 的 market 區塊；休市表這次抓失敗時沿用"""
    hol = report.run("twse_holidays", lambda: fetch_holidays(tx, today, (prev or {}).get("holidays") or []))
    lo, hi = (today - dt.timedelta(days=14)).isoformat(), (today + dt.timedelta(days=HOLIDAY_AHEAD)).isoformat()
    taiex = next((m for m in macro if m["key"] == "taiex"), None)
    return {"lastTradingDay": last_trading_day,
            "holidays": [h for h in hol or [] if lo <= h["date"] <= hi],
            "holidaysOk": bool(hol),               # 休市表抓失敗時，網頁不把推斷出的休市標成「臨時」
            "closures": detect_closures(today, now, last_trading_day,
                                        ((taiex or {}).get("time") or "")[:10] or None, hol or [])}


FULL_CUTOFFS = (dt.time(19, 30), dt.time(16, 15))   # 收盤後兩次完整更新：法人（16:15 後）、融資券與較晚的資料（19:30 後）


def decide_mode(now: dt.datetime, prev: dict) -> str:
    """
    smart 模式：依「現在時間」與「上次完整更新時間」決定這次做什麼，跟是哪個排程觸發的無關。
    外部排程或 GitHub 排程延遲、重複觸發都不會浪費 FinMind 額度。
      交易日 16:15 / 19:30 之後，且上次完整更新早於該時間 → full
      上次完整更新超過 3 天（漏跑）→ full
      21:00–08:30 → macro；其他 → auto
    """
    day, t = now.date(), now.time()
    mk = prev.get("market") or {}
    off = {h["date"] for h in mk.get("holidays", [])} | set(mk.get("closures", []))
    trading = day.weekday() < 5 and day.isoformat() not in off
    full_at = dt.datetime.fromisoformat(prev["fullAt"]) if prev.get("fullAt") else None
    if full_at is None or now - full_at > dt.timedelta(days=3):
        return "full"
    if trading:
        cutoff = next((c for c in FULL_CUTOFFS if t >= c), None)
        if cutoff and full_at < dt.datetime.combine(day, cutoff, tzinfo=TPE):
            return "full"
    return "macro" if t >= dt.time(21, 0) or t < dt.time(8, 30) else "auto"


def clock(today: dt.date) -> dt.datetime:
    """現在時間；測試指定 --today 時固定為該日 22:00（讓結果可重現）"""
    return now_tpe() if today == now_tpe().date() else dt.datetime.combine(today, dt.time(22, 0), tzinfo=TPE)


# ──────────────────────────────────────────────────────────────────────
# 增量更新：從已部署的網站取回上一份資料，只重抓需要的部分（見 main 的 --mode）
# ──────────────────────────────────────────────────────────────────────
RESTORE_WAITS = (0, 3, 10, 30)       # 取回上一份資料：每個檔案最多試 4 次（秒）。GitHub Pages 偶爾回 503（2026-12 一個月 15 次）


class SiteMissing(Exception):
    """網站上沒有 meta.json（HTTP 404）：還沒部署過，可以從頭抓"""


def _get_site(base_url: str, rel: str, stamp: int, waits: tuple | None = None) -> bytes:
    """從已部署的網站下載一個檔案；503 / 連線中斷 / 內容被截斷時退避重試，404 直接拋出"""
    last: Exception | None = None
    for w in waits or RESTORE_WAITS:
        if w:
            time.sleep(w)
        try:
            # ?cb= 讓 GitHub Pages 的 CDN 快取（約 10 分鐘）失效，確保拿到同一版的檔案
            req = urllib.request.Request(f"{base_url.rstrip('/')}/data/{rel}?cb={stamp}",
                                         headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                raw = resp.read()
            json.loads(raw)                                  # 確認是完整的 JSON，不是被截斷的檔案
            return raw
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise SiteMissing(rel) from None
            last = e
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError, ValueError) as e:
            last = e
    raise RuntimeError(f"{rel}：{last}")


def _valid_meta(meta: Any) -> bool:
    return isinstance(meta, dict) and meta.get("schema") == 1 and isinstance(meta.get("bytes"), dict)


def restore_previous(base_url: str | None, out: Path, fallback: Path | None = None,
                     waits: tuple | None = None) -> tuple[dict | None, str]:
    """
    取回上一份完整資料到 out → (meta, 來源)。來源：
      web      已部署的網站（每個檔案最多重試 4 次）
      cache    網站取不到時，改用上次成功執行存的 GitHub Actions 快取（--fallback-dir）
      missing  網站上沒有資料（從沒部署過）→ 呼叫端可以從頭抓
      stale    網站資料已超過 STALE_FRESH 沒更新、而且取不完整 → 呼叫端可以從頭抓（避免永遠卡住不更新）
      failed   兩個來源都取不到 → 呼叫端不要從頭抓（會清掉逐週 / 逐日累積的歷史、多花約 560 次 FinMind）
    清單上的某個檔案 404（不存在）不算失敗：略過那個檔案（個股資料下次會補抓），其他照常取回。
    """
    reason = "未提供網址"
    site_meta = None
    if base_url:
        stamp = int(time.time())
        try:
            meta = json.loads(_get_site(base_url, "meta.json", stamp, waits))
            if not _valid_meta(meta):
                raise RuntimeError("meta.json 格式不符")
            site_meta = meta
            for rel in sorted(set(meta["bytes"]) | {"datasets.json"}):
                try:
                    raw = _get_site(base_url, rel, stamp, waits)
                except SiteMissing:
                    log(f"網站上沒有 {rel}（清單有列）→ 略過")
                    meta["bytes"].pop(rel, None)
                    continue
                (out / rel).parent.mkdir(parents=True, exist_ok=True)
                (out / rel).write_bytes(raw)
            return meta, "web"
        except SiteMissing as e:
            reason = f"網站上沒有 {e}"
            if str(e) == "meta.json" and not (fallback and (fallback / "meta.json").exists()):
                log(f"{reason}（還沒部署過）→ 從頭抓取")
                return None, "missing"
        except Exception as e:
            reason = str(e)[:160]
        log(f"無法取回網站上的上一份資料（{reason}）")
        for f in out.iterdir():                              # 清掉下載到一半的檔案
            shutil.rmtree(f) if f.is_dir() else f.unlink()
    if fallback and (fallback / "meta.json").exists():
        try:
            meta = json.loads((fallback / "meta.json").read_text("utf-8"))
            if not _valid_meta(meta):
                raise RuntimeError("meta.json 格式不符")
            for rel in set(meta["bytes"]) | {"datasets.json"}:
                src = fallback / rel
                raw = src.read_bytes()
                json.loads(raw)
                (out / rel).parent.mkdir(parents=True, exist_ok=True)
                (out / rel).write_bytes(raw)
            log(f"改用 Actions 快取裡的上一份資料（{meta.get('macroAt') or meta.get('generatedAt')}）")
            return meta, "cache"
        except Exception as e:
            log(f"快取也無法使用（{str(e)[:120]}）")
            for f in out.iterdir():
                shutil.rmtree(f) if f.is_dir() else f.unlink()
    last = _last_update(site_meta) if site_meta else None
    if last and now_tpe() - last > STALE_FRESH:
        log(f"網站資料停在 {last:%m/%d %H:%M}（超過 {STALE_FRESH.days} 天）→ 允許從頭抓")
        return None, "stale"
    return None, "failed"


STALE_FRESH = dt.timedelta(days=1)


def gh_output(**kv: str) -> None:
    """寫 GitHub Actions 步驟輸出（本機執行時忽略）"""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


SKIP_RECENT = dt.timedelta(minutes=10)          # 重複觸發：10 分鐘內剛更新過就不再跑
WEEKEND_FROM = dt.time(6, 30)                   # 週六這個時間後美股（週五）已收盤、資料都已定案
WEEKEND_NEWS = dt.time(9, 0)                    # 重大訊息每天清晨公布前一天的清單 → 週末每天這個時間後仍更新一次，否則會漏掉


def _last_update(meta: dict) -> dt.datetime | None:
    ts = [dt.datetime.fromisoformat(t) for t in (meta.get("generatedAt"), meta.get("macroAt")) if t]
    return max(ts) if ts else None


def plan_mode(mode: str, now: dt.datetime, meta: dict | None) -> tuple[str, str]:
    """
    排程（smart）在安裝套件前先決定要做什麼 → (模式, 原因)。模式多了 skip：這次什麼都不做、也不部署。
      - 10 分鐘內剛更新過（多個外部排程同時觸發、或重複的排程）→ skip
      - 週末：週六 06:30 到週一 08:00 台股、美股都休市；週六 06:30 後已更新過一次 → skip，
        但週六、週日 09:00 後各再更新一次（收前一天的重大訊息）
    手動指定模式或 push 一律照做。取不到上一份資料時交給抓取步驟（它會改用快取或不部署）。
    """
    if mode != "smart":
        return mode, "指定模式"
    if not meta:
        return "smart", "取不到網站上的 meta.json，交給抓取步驟處理"
    decided = decide_mode(now, meta)
    last = _last_update(meta)
    if decided != "full" and last and now - last < SKIP_RECENT:
        return "skip", f"{last:%H:%M} 剛更新過（10 分鐘內），這次不重複執行"
    wd = now.weekday()
    sat = (now - dt.timedelta(days=(wd - 5) % 7)).date()            # 這個週末的週六
    weekend_start = dt.datetime.combine(sat, WEEKEND_FROM, tzinfo=TPE)
    weekend_end = dt.datetime.combine(sat + dt.timedelta(days=2), dt.time(8, 0), tzinfo=TPE)
    if weekend_start <= now < weekend_end and decided != "full" and last and last >= weekend_start:
        news_at = dt.datetime.combine(now.date(), WEEKEND_NEWS, tzinfo=TPE)
        if wd < 5 or now < news_at or last >= news_at:
            return "skip", f"週末休市，{last:%m/%d %H:%M} 已更新過美股週五收盤"
    return decided, f"smart → {decided}（上次完整更新 {meta.get('fullAt')}）"


# ──────────────────────────────────────────────────────────────────────
# 輸出
# ──────────────────────────────────────────────────────────────────────
def write_json(path: Path, obj: Any) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    path.write_text(data, "utf-8")
    return len(data.encode("utf-8"))


def assert_no_secret(out_dir: Path, secret: str | None) -> None:
    """
    安全網：輸出完成後掃描所有檔案，確認 token 沒有被意外寫進任何 JSON。
    若發現，刪除整個輸出並以錯誤結束 → 部署步驟不會執行，token 不會上線。
    """
    if not secret:
        return
    for f in out_dir.rglob("*"):
        if f.is_file() and secret in f.read_text("utf-8", errors="ignore"):
            shutil.rmtree(out_dir)
            raise SystemExit("FATAL: FinMind token found in output — aborted, nothing published.")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="_site/data", help="輸出目錄")
    ap.add_argument("--watchlist", default=str(REPO_ROOT / "config" / "watchlist.csv"),
                    help="追蹤清單 CSV（Yahoo 自選股匯出）或 JSON")
    ap.add_argument("--us-watchlist", default=str(REPO_ROOT / "config" / "us_watchlist.csv"), help="美股追蹤清單 CSV")
    ap.add_argument("--fixtures", help="離線模式：從此資料夾讀 fixture，不連網")
    ap.add_argument("--today", help="覆寫今天日期 YYYY-MM-DD（測試用）")
    ap.add_argument("--mode", choices=["full", "auto", "macro", "smart"], default="full", help=(
        "full：個股資料全部重抓（收盤後）｜auto：個股只抓新加入的，其餘沿用網站上的版本，行情與總經照常更新｜"
        "macro：只更新總經｜smart：依時間與上次完整更新自動選擇（排程用）。"
        "auto / macro / smart 需要 --base-url，取不到網站資料時自動改成 full"))
    ap.add_argument("--base-url", help="已部署網站的網址，例如 https://<帳號>.github.io/<repo>/。"
                                       "full 模式也建議提供：額度用完時，沒抓到的個股沿用網站上的版本")
    ap.add_argument("--fallback-dir", help="網站取不到時改用的上一份資料（GitHub Actions 快取）")
    ap.add_argument("--allow-fresh", action="store_true",
                    help="網站與快取都取不到時仍然從頭抓（會清掉累積的歷史）；預設改為不部署")
    ap.add_argument("--plan", action="store_true",
                    help="只決定這次要做什麼（smart 模式可能是 skip），寫到 GitHub Actions 步驟輸出後結束")
    args = ap.parse_args(argv)
    mode = args.mode

    if args.plan:
        meta = None
        if args.base_url:
            try:
                meta = json.loads(_get_site(args.base_url, "meta.json", int(time.time())))
            except Exception as e:
                log(f"plan：取不到 meta.json（{str(e)[:100]}）")
        now = clock(dt.date.fromisoformat(args.today)) if args.today else now_tpe()
        try:
            planned, why = plan_mode(mode, now, meta)
        except Exception as e:  # 判斷失敗就照原本的方式跑，不要讓整次執行失敗
            planned, why = mode, f"判斷失敗（{str(e)[:80]}），照原模式執行"
        log(f"plan: {planned}（{why}）")
        if planned == "skip":
            print(f"::notice title=略過這次更新::{why}")
        gh_output(mode=planned, reason=why)
        return 0

    token = os.environ.get("FINMIND_TOKEN", "").strip() or None
    tx = FixtureTransport(Path(args.fixtures)) if args.fixtures else HttpTransport(token)
    today = dt.date.fromisoformat(args.today) if args.today else now_tpe().date()
    out = Path(args.out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    watchlist = load_watchlist(Path(args.watchlist))
    us_watchlist = us_data.load_us_watchlist(Path(args.us_watchlist))
    spec = load_spec()
    fallback = Path(args.fallback_dir) if args.fallback_dir else None
    prev, src = restore_previous(args.base_url, out, fallback) if (args.base_url or fallback) else (None, "missing")
    if prev is None:
        if src == "failed" and not args.allow_fresh:
            # 從頭抓會清掉千張大戶、注意股、期貨未平倉等累積的歷史，還會多花約 560 次 FinMind →
            # 這次不部署，線上版本照舊，等下一次排程再試
            log("網站與快取都取不到上一份資料 → 這次不更新、不部署（保留線上版本）")
            print("::warning title=這次沒有更新::網站與快取都取不到上一份資料，保留線上版本，下一次排程會再試")
            gh_output(skip="true")
            return 0
        shutil.rmtree(out)                                   # 清掉可能下載到一半的檔案
        out.mkdir(parents=True)
        mode = "full"
    elif mode == "smart":
        mode = decide_mode(clock(today), prev)
        log(f"smart → {mode}（上次完整更新 {prev.get('fullAt')}）")
    if mode == "macro":
        return run_macro_only(tx, out, prev, today, token, watchlist, spec, us_watchlist)

    report = SourceReport()
    log(f"start: mode={mode} today={today} watchlist={len(watchlist)} "
        f"token={'yes' if token else 'no (anonymous quota)'}")

    # 1) 全市場行情、本益比、三大法人（免 token）
    mk = fetch_market(tx, report, out, today)
    market_rows, twse_q, tpex_q = mk["rows"], mk["twse"], mk["tpex"]
    last_day = max((d for d in (mk["asOf"]["twse"], mk["asOf"]["tpex"]) if d), default=None)   # 最近交易日
    sizes = {"market.json": mk["size"]}

    # 2) FinMind：股票清單 → 總經 → 追蹤清單（402 額度用完時停止 FinMind，但照樣輸出其他資料）
    info_rows: list[dict] = []
    quota_hit = False
    try:
        info_rows = report.run("finmind_info", lambda: finmind(tx, "TaiwanStockInfo")) or []
    except QuotaExceeded:
        quota_hit = True
    if not info_rows:            # FinMind 失敗或額度用完：沿用上一份清單的產業別與興櫃股票
        info_rows = [{"stock_id": c, "stock_name": n, "type": m, "industry_category": ind}
                     for c, n, m, ind in (_read_json(out / "stocks.json") or {}).get("rows") or []]
    stock_list = build_stock_list(info_rows, twse_q, tpex_q)
    sizes["stocks.json"] = write_json(out / "stocks.json", {
        "asOf": today.isoformat(), "cols": ["code", "name", "market", "industry"], "rows": stock_list})

    try:
        macro = fetch_macro(tx, report, today, use_finmind=not quota_hit)
    except QuotaExceeded:
        quota_hit, macro = True, []
    macro = sort_macro(keep_prev_cards(macro + fetch_credit(tx, report, out)
                                       + fetch_derivs(tx, report, out, use_finmind=not quota_hit), out))
    sizes.update(write_macro(out, macro, fetch_bench(tx, report, read_bench(out), today, use_finmind=not quota_hit)))
    sizes.update(update_alerts(tx, report, out, today))         # 注意 / 處置股
    sizes.update(update_news(tx, report, out, today, watchlist))   # 重大訊息
    sizes.update(update_events(tx, report, out, today))         # 除權息預告、股東會日期

    # 追蹤清單盤中報價（Yahoo）：上市用 .TW、上櫃用 .TWO
    market_of = {r[0]: r[2] for r in stock_list}
    def quote(code: str) -> dict | None:
        suffix = ".TWO" if market_of.get(code) == "tpex" else ".TW"
        return yahoo(tx, code + suffix, "5d")
    with ThreadPoolExecutor(max_workers=4) as pool:
        qres = dict(zip(watchlist, pool.map(lambda c: _safe(lambda: quote(c)), watchlist)))
    quotes = {c: {k: q[k] for k in ("value", "prev", "change", "changePct", "time")} for c, q in qres.items() if q}
    report.items["yahoo_quotes"] = {"ok": bool(quotes), "rows": len(quotes), "ms": 0}
    sizes["quotes.json"] = write_json(out / "quotes.json", {"rows": quotes})

    # 個股：full 全部重抓；auto 只抓網站上還沒有的（新加入清單、或上次額度用完沒抓到的）
    stock_dir = out / "stock"
    todo = watchlist if mode == "full" else [c for c in watchlist if not (stock_dir / f"{c}.json").exists()]
    fetched = 0
    if todo and not quota_hit:
        fetched, quota_hit = fetch_details(tx, todo, spec, today, out)
    if not quota_hit:   # 慢速資料遇到額度用完不算「完整更新失敗」（下次會接著補），所以不改 quota_hit
        refresh_slow(tx, watchlist, spec, today, out, SLOW_BUDGET.get(mode, 0), report)
    files = stock_files(out, watchlist)
    sizes.update(files)
    detail_ok = len(files)
    report.items["finmind_watchlist"] = {
        "ok": detail_ok == len(watchlist), "rows": detail_ok, "ms": 0,
        "note": "；".join(x for x in (
            f"本次更新 {fetched} 檔，沿用上一份 {detail_ok - fetched} 檔" if mode != "full" or detail_ok > fetched else "",
            f"缺 {len(watchlist) - detail_ok} 檔" if detail_ok < len(watchlist) else "",
            "FinMind 額度用完 (HTTP 402)，下次執行會補抓" if quota_hit else "") if x)}

    # 減資 / 變更面額 / 分割：完整更新時重抓；其他時候只在有「7 天內沒查過的異常跳動」時補查
    if not quota_hit:
        try:
            sizes.update(refresh_actions(tx, report, out, watchlist, today, force=mode == "full"))
        except QuotaExceeded:
            quota_hit = True
    if (out / "actions.json").exists():
        sizes.setdefault("actions.json", (out / "actions.json").stat().st_size)

    # 全市場選股資料（證交所 / 櫃買開放資料，免 FinMind）
    screen = build_screen(tx, report, market_rows, stock_list,
                          {k: mk["asOf"][k] for k in ("twse", "tpex", "inst")}, out / "screen.json")
    # 集保股權分散（千張大戶）：每週一次，免 FinMind；併入選股表
    sizes.update(update_holders(tx, report, out, today, watchlist))
    # 借券賣出餘額：追蹤清單逐日累積、全市場最新一天併入選股表
    sizes.update(update_sbl(tx, report, out, today, watchlist))
    sizes.update(update_companies(tx, report, out, today, force=mode == "full"))
    sizes["screen.json"] = write_json(out / "screen.json",
                                      add_company_cols(add_sbl_cols(add_holder_cols(screen, out), out), out))

    # 美股：股價每次更新，SEC 財報只在 full 時重抓
    sizes.update(us_data.fetch_us(tx, report, out, us_watchlist, mode == "full", write_json,
                                  now_tpe().isoformat(timespec="seconds")))

    # 美股選股（S&P 500）：財報與股價每天更新一次（full）；其餘時間沿用網站上的上一份
    us_sc = out / "us" / "screen.json"
    if mode == "full" or not us_sc.exists():
        sc = us_screen.build_us_screen(tx, report, today, us_watchlist, have_prev=us_sc.exists())
        if sc and sc["rows"]:
            sizes["us/screen.json"] = write_json(us_sc, sc)
    if us_sc.exists():
        sizes.setdefault("us/screen.json", us_sc.stat().st_size)

    # 3) 共用規格 + meta
    shutil.copy(REPO_ROOT / "assets" / "datasets.json", out / "datasets.json")
    meta = {
        "schema": 1,
        "generatedAt": now_tpe().isoformat(timespec="seconds"),
        "today": today.isoformat(),
        "tokenUsed": bool(token),          # 只記錄「有沒有用 token」，不記錄 token 本身
        "demo": bool(args.fixtures),       # 離線假資料 → 網頁顯示「示範資料」橫幅
        "watchlist": watchlist,
        "usWatchlist": us_watchlist,
        "mode": mode,
        "finmindRequests": tx.finmind_requests,
        "sources": report.items,
        "bytes": sizes,
    }
    meta["market"] = market_block(tx, report, today, clock(today), last_day, macro, (prev or {}).get("market"))
    meta["macroAt"] = meta["generatedAt"]
    meta["usAt"] = meta["generatedAt"]           # 美股檔案的快取版本（夜間只更新美股與總經時，generatedAt 不變）
    # 上次完整更新時間（smart 模式據此判斷）；額度用完沒抓齊不算完成，下次會再做一次
    meta["fullAt"] = meta["generatedAt"] if mode == "full" and not quota_hit else (prev or {}).get("fullAt")
    write_json(out / "meta.json", meta)
    assert_no_secret(out, token)

    ok = sum(1 for s in report.items.values() if s["ok"])
    log(f"done: {ok}/{len(report.items)} sources ok, FinMind requests={tx.finmind_requests}, "
        f"output={sum(sizes.values()) / 1024:.0f} KB")
    # 只要有「全市場行情」或「追蹤清單」任一可用，就視為成功並部署；兩者全失敗才回傳錯誤碼
    return 0 if (market_rows or detail_ok) else 1


def run_macro_only(tx, out: Path, prev: dict, today: dt.date, token: str | None,
                   watchlist: list[str], spec: dict, us_watchlist: list[str] | None = None) -> int:
    """
    夜間輕量模式：沿用上一份完整資料，只更新 macro.json 與開休市狀態（約 2–4 次 FinMind 請求）。
    順便補抓清單上還沒有資料的個股（上次額度用完時沒抓到的）。
    """
    report = SourceReport()
    quota_hit = False
    try:
        macro = fetch_macro(tx, report, today, use_finmind=True)
    except QuotaExceeded:
        quota_hit = True
        macro = [i for i in json.loads((out / "macro.json").read_text("utf-8"))["items"]
                 if i.get("key") not in ("keep", "margin", *DERIV_KEYS)]       # 額度用完：保留舊總經
    macro = sort_macro(keep_prev_cards(macro + fetch_credit(tx, report, out)
                                       + fetch_derivs(tx, report, out, use_finmind=not quota_hit), out))
    missing = [c for c in watchlist if not (out / "stock" / f"{c}.json").exists()]
    fetched, quota = fetch_details(tx, missing, spec, today, out) if missing else (0, False)
    slow = 0
    if not quota:
        slow, quota = refresh_slow(tx, watchlist, spec, today, out, SLOW_BUDGET["macro"], report)
    act_sizes: dict[str, int] = {}
    if not quota:
        try:
            act_sizes = refresh_actions(tx, report, out, watchlist, today, force=False)
        except QuotaExceeded:
            quota = True
    sizes = {k: v for k, v in prev["bytes"].items() if not k.startswith(("stock/", "us/stock/"))}
    sizes.update(act_sizes)
    held = (_read_json(out / "holders.json") or {}).get("asOf")
    sizes.update(update_holders(tx, report, out, today, watchlist))   # 週五晚上的夜間更新可能剛好抓到新一週
    new_holders = (_read_json(out / "holders.json") or {}).get("asOf") != held
    lent = (_read_json(out / "sbl.json") or {}).get("asOf")
    sizes.update(update_sbl(tx, report, out, today, watchlist))         # 借券資料晚上 20:30 / 22:30 才更新
    new_sbl = (_read_json(out / "sbl.json") or {}).get("asOf") != lent
    sizes.update(update_alerts(tx, report, out, today))
    sizes.update(update_news(tx, report, out, today, watchlist))        # 重大訊息每天清晨公布前一天的清單
    sizes.update(update_events(tx, report, out, today))
    if (new_holders or new_sbl) and (out / "screen.json").exists():
        sizes["screen.json"] = write_json(out / "screen.json", add_company_cols(
            add_sbl_cols(add_holder_cols(_read_json(out / "screen.json"), out), out), out))
    files = stock_files(out, watchlist)
    sizes.update(files)
    # 美股收盤在台北凌晨（冬令 05:00、夏令 04:00）→ 夜間也更新美股股價
    us_watchlist = us_watchlist or []
    sizes.update(us_data.fetch_us(tx, report, out, us_watchlist, False, write_json,
                                  now_tpe().isoformat(timespec="seconds")))
    report.items["finmind_watchlist"] = {   # 取代上一份的狀態（否則會一直顯示上次的「缺 N 檔」）
        "ok": len(files) == len(watchlist), "rows": len(files), "ms": 0,
        "note": "；".join(x for x in (
            f"補抓 {fetched} 檔" if fetched else "",
            f"缺 {len(watchlist) - len(files)} 檔" if len(files) < len(watchlist) else "",
            "FinMind 額度用完 (HTTP 402)，下次執行會補抓" if quota else "") if x)}
    sizes.update(write_macro(out, macro, fetch_bench(tx, report, read_bench(out), today, use_finmind=not quota)))
    asof = (_read_json(out / "market.json") or {}).get("asOf") or {}
    last_day = max((d for d in (asof.get("twse"), asof.get("tpex")) if d), default=None)
    market = market_block(tx, report, today, clock(today), last_day, macro,
                          prev.get("market"))
    now = now_tpe().isoformat(timespec="seconds")
    meta = {**prev,
            "macroAt": now,
            # generatedAt 不變（個股資料仍是上一份）；有補抓個股或更新股利 / 現金流時才更新，讓瀏覽器重新讀取
            "generatedAt": now if fetched or slow or new_holders else prev["generatedAt"],
            "watchlist": watchlist,
            "usWatchlist": us_watchlist,
            "usAt": now,
            "mode": "macro",
            "sources": {**prev.get("sources", {}), **report.items},
            "macroFinmindRequests": tx.finmind_requests,
            "bytes": sizes,
            "market": market}
    write_json(out / "meta.json", meta)
    assert_no_secret(out, token)
    ok = sum(1 for s in report.items.values() if s["ok"])
    log(f"macro done: {ok}/{len(report.items)} macro sources ok, FinMind requests={tx.finmind_requests}")
    return 0


def _safe(fn: Callable[[], Any]) -> Any:
    """執行 fn，失敗回傳 None（同一批裡某一檔失敗，不影響其他檔）"""
    try:
        return fn()
    except Exception:
        return None


if __name__ == "__main__":
    sys.exit(main())
