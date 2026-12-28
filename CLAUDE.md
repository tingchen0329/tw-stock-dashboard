# 台股研究台 (tw-stock-dashboard)

個人台股研究儀表板。GitHub Actions 定時抓資料 → 靜態 JSON → GitHub Pages 網頁。

## 常用指令
```bash
python -m unittest discover -s tests/py        # Python 測試（資料管線）
node --test "tests/js/*.test.mjs"              # JS 測試（搜尋、指標、匯出）
python tests/e2e/test_dashboard.py             # 瀏覽器端對端測試（需 playwright）
pip install -r tests/requirements.txt          # TA-Lib（指標對照）、Hypothesis（性質測試）；沒裝則這些測試跳過
./scripts/preview.sh                           # 本機預覽（合成資料）→ http://localhost:8000
./scripts/preview.sh --live                    # 本機預覽（真實資料，需 FINMIND_TOKEN）
node scripts/summarize.mjs 2330 --prompt       # 終端機版個股摘要 / 分析指令
./scripts/lint.sh                              # 沒用到的程式碼、常見錯誤（ruff、vulture、ESLint；CI 也會跑）
./tests/stress/flaky.sh                        # 找不穩定的測試（換日期、時區、高負載，約 5 分鐘）
python tests/stress/fault_inject.py --mode auto # 逐一弄壞每個資料來源：不可當機、不可弄丟資料（約 5 分鐘）
KRONOS_DIR=/path/to/Kronos python -m unittest tests.py.test_kronos_eval   # Kronos 實際推論測試（需 torch，隨機權重）
```

## 架構
- `scripts/fetch_data.py`：伺服器端抓資料（只用標準函式庫）。FinMind token 只從環境變數讀、只放 HTTP header。
- `assets/datasets.json`：FinMind 資料集規格，Python 與網頁共用 —— 改欄位要兩邊一起生效，只改這一個檔。
- `assets/js/`：`analytics.js`（純計算）、`market.js`（開休市，純計算）、`events.js`（重大訊息、事件時間表，純計算）、`search.js`、`charts.js`（SVG）、`render.js`（DOM）、`overview.js`（總覽表）、`screen.js`（選股）、`prompt.js`（分析指令）、`main.js`（狀態與事件）。
- `fetch_data.py --mode full|auto|macro --base-url`：先取回網站上的上一份資料（`restore_previous()`：每檔重試 `RESTORE_WAITS`、404 略過、失敗改用 `--fallback-dir`（Actions 快取 `.data-cache`））。full（16:30、19:30）個股全部重抓；auto（盤中、push）個股只抓缺的；macro（夜間）只更新總經。兩個來源都取不到 → 不部署（`gh_output(skip=true)`）；只有 `--allow-fresh`（手動 full）、網站沒部署過或超過 1 天沒更新才從頭抓 —— 從頭抓會清掉累積的歷史。
- `--mode smart`（排程用）：`decide_mode()` 依現在時間與 meta.fullAt 選 full / auto / macro；主要由 cron-job.org 呼叫 workflow_dispatch（docs/SCHEDULER.md），GitHub schedule 只留 2 個備援。deploy.yml 第一步 `--plan`（系統 python3、只抓 meta.json）由 `plan_mode()` 決定，10 分鐘內剛更新過或週末已更新過 → `skip`（週六、週日 09:00 後各再跑一次，收前一天的重大訊息），後面步驟與部署全部略過。
- `screen.json`：全市場選股資料（證交所 t187ap05_L / t187ap06_L_*、櫃買 mopsfin_t187ap05_O / mopsfin_t187ap06_O_*），條件在 `assets/js/screen.js`。不花 FinMind 額度。
- 美股：`scripts/us_data.py`（Yahoo 3 年日線 + SEC companyfacts，轉成與 FinMind 相同的表格格式）→ `us/stock/<代號>.json`；`config/us_watchlist.csv`。網頁路由 `#us`、`#us/NVDA`、`#us-screen`（版面與台股相同：`#banners` 放開休市提示、搜尋框在美股模式改搜 `state.usIndex`、`#us-watchlist` 取代 `#watchlist`），`analytics.usMarketRow()` 算本益比 / 股價淨值比；`per_table()` 產生每日 PER（只用公布 45 天以上的 EPS）。
- 美股選股：`scripts/us_screen.py`（S&P 500 清單 + SEC frames API + Yahoo）→ `us/screen.json`，只在 full 或檔案不存在時重建；條件在 `screen.js` 的 `US_PRESETS`。美股開休市在 `market.js` 的 `usMarketStatus()`（NYSE_HOLIDAYS 每年要補）。
- 相對大盤與風險：`macro.json` 的 `bench`（Yahoo ^TWII / ^GSPC 2 年日線）→ `analytics.riskStats()`（Beta、波動度、最大回撤、相對報酬）。美股現金流量表是年初至今累計，`us_data.quarterly_from_ytd()` 拆成單季算自由現金流。
- 總經：`macro.json`（精簡，每次載入）+ `macro_hist.json`（約一年日線，點總經卡片才讀，`write_macro()` 寫）。Yahoo 漲跌用交易所當地日期判斷昨收（美股收盤在台北隔天凌晨）。
- 全市場行情：`fetch_data.fetch_market()`，6 個來源各自失敗、各自沿用上一份（只拿到比上一份舊的備援時也沿用；`asOf` 分開記：`twse`、`twsePe`、`inst`、`tpex`、`tpexPe`、`tpexInst`）。上市股價 / 本益比先抓證交所網站（`STOCK_DAY_ALL` 回傳 CSV、`BWIBBU_d`），OpenAPI 晚一個交易日、只當備援。
- 休市日：`fetch_holidays()` 今年、明年分開查（證交所年底前就把預設年度換成明年）。
- 慢速資料集（`datasets.json` 的 `wave: 3`：股利、除權息、現金流量表）：網頁不即時查；`refresh_slow()` 每次執行只更新 `SLOW_BUDGET` 檔（最久沒更新優先、7 天內不重抓），避免超過 FinMind 每小時 600 次。
- 美股內部人：`us_data.fetch_insider()`（SEC submissions + Form 4 XML，依 accession 快取，只在 full 抓）→ us/stock 檔的 `insider`。
- 同業比較：`analytics.peerStats()` 用 screen.json（產業別）/ us/screen.json（GICS sector），個股頁背景載入。
- 還原股價：`analytics.adjustEvents()` + `adjustedSeries()`（台股 divResult + `actions.json`（減資 / 變更面額 / 分割，`refresh_actions()`：full 重抓，其他模式只補查 7 天內沒查過的異常跳動，`checked` 記錄；減資在 `CORP_PER_STOCK`：全市場查詢會 400，只逐檔查異常跳動的個股）、美股 Yahoo 配息）。報酬率 / 相對大盤 / 風險用還原；技術指標、K 線預設用原始價。大盤 bench 優先報酬指數（`fetch_data.tw_total_return()`：FinMind → 證交所 MFI94U；美股 ^SP500TR），`kind: "tr" | "price"`。
- 資料驗證：`assets/js/checks.js`（跨來源比對 + 異常值規則），個股頁即時算；`build_overview.mjs` 對清單逐檔算 → `checks.json`、`meta.checks`、`::warning::`。EPS 差 ≤ `EPS_SHARE_TOL`（8%）只提示；screen.json 的 `listed`（`update_companies()` → `companies.json`）之前與上市後前 5 日的跳動 / 開高低收改提示；`config/known_checks.json` 人工確認的項目 → `meta.knownChecks`，警告改提示。
- K 線：`assets/js/kline.js` 包 `assets/vendor/lightweight-charts/`（本地檔，CSP 不允許 CDN）。`attributionLogo` 必須關閉（會插行內 style 被 CSP 擋），改在圖下方顯示 NOTICE 文字與連結（授權要求，不可移除）。
- `scripts/build_overview.mjs`：fetch 之後執行，用 analytics.js 產生 `overview.json`（網頁首頁總覽表）與 `backtest.json`。
- 千張大戶：`fetch_data.update_holders()`（集保 OpenAPI 1-5，JSON 欄位中文且第一欄帶 BOM；距上次資料日 ≥ 7 天才抓）→ `holders.json`（追蹤清單逐週累積）、`holders_all.json`（全市場最新一週，`add_holder_cols()` 併入 screen.json）；`analytics.holderStats()`（p10 = 10 張以下散戶，`concentration()` 判斷籌碼集中 / 渙散）。
- 擔保維持率：`fetch_data.fetch_credit()`（證交所臺股儀表板 `BFIJ3U_TREND` / `MI_MARGN_TREND`，一次最多 60 天，與 macro_hist 合併）→ 總經 `keep`（`unit: '%'`，漲跌顯示「點」）、`margin`。`_merge_hist(old, new, extra)` 的 extra 是與日期對齊的附帶序列（keep 的 `calls`、margin 的 `ratio`），歷史視窗畫第二張圖；`lineChart` 的 `refs` 畫參考線（130% 追繳線）。
- 注意 / 處置：`fetch_data.update_alerts()`（證交所 `announcement/punish|notice|notetrans`、櫃買 `tpex_disposal_information|tpex_trading_warning_information|tpex_trading_warning_note`；民國日期、全形「～」）→ `alerts.json`（注意保留 30 天、失敗的市場沿用上一份）；`analytics.alertFor()`，示範資料用 alerts.asOf 當今天。
- 重大訊息：`fetch_data.update_news()`（證交所 `t187ap04_L`（欄位名稱「主旨 」有多餘空白）、櫃買 `mopsfin_t187ap04_O`；官方只給前一個發言日、沒有歷史 → 每次執行合併，保留 `NEWS_DAYS` 天與日期還沒到的事件）→ `news.json`（追蹤清單，含說明開頭）、`news_all.json`（其他公司，只有主旨）；`news_event()` 只從固定格式取法說會 / 財報董事會日期，找不到不猜。
- 公司事件：`fetch_data.update_events()`（每天一次；`TWT48U_ALL`、`tpex_exright_prepost`、`t187ap41_L`、`t187ap41_O`（櫃買這支沒有 `mopsfin_` 前綴））→ `events.json`；`events.js` 的 `upcomingEvents()` 合併重大訊息、除權息、股東會、處置、法定期限（金融保險業與 `INSURANCE_PARENTS` 不列期限）→ `s.upcoming`、`s.news`，個股頁背景載入，也寫進 `prompt.js`。
- EPS 換算：`analytics.restateEps()`（財報 EPS 是當時申報、沒有回溯調整 → 有除權 / 分割 / 減資事件、推算股數變動 > 4%、倍數與參考價相符三者都成立才換算；`quarters[].eps` 是換算後、`epsRaw` 是原值、`epsSteps` 記錄事件）。配發率用 `epsRaw`；回測呼叫 `fundamentals()` 不給 events（當時看到的就是未調整的數字）。
- 期交所：`fetch_data.fetch_derivs()`（OpenAPI 三大法人臺股期貨、`PutCallRatio`，`kind="json"` 只送 `Accept: application/json`，否則會拿到 CSV；失敗或還沒有最近一個交易日的資料時 FinMind `TaiwanFuturesInstitutionalInvestors`（TX）/ `pcr_from_finmind()`（`TaiwanOptionDaily` TXO 加總，排除 `_opt_expiry()` 當天到期的契約））→ 總經 `fut_oi`（`unit: '口'`，漲跌顯示差額）、`pcr`（`unit: '%'`）。總經卡片這次沒抓到 → `keep_prev_cards()` 沿用上一份（`stale: true`）。
- 借券賣出餘額：`fetch_data.update_sbl()`（證交所 `TWT93U` 走 twse_www 節流、櫃買 `www/zh-tw/margin/sbl?date=YYYY/MM/DD`；欄位 [8–13] 是借券賣出，[12] 當日餘額，股 → 張）→ `sbl.json`（`dates` + `bal` 序列 + `last` 最新一列，`sbl_pack()` / `sbl_rows_of()`；`days` 記錄查過的日子）、`sbl_all.json`（`add_sbl_cols()` 併入 screen.json）；`analytics.sblStats()`。
- 選股回測：`assets/js/backtest.js`（`buildPanel()` 只用當時已公布的資料：月營收次月 10 日、季報 5/15 8/14 11/14 3/31；`runBacktest()` 網頁即時重算，`maxN` + `rank` 限制持有檔數；`randomBaseline()` 同檔數隨機選股 500 次，固定種子 `rng()`；`splitHalves()` 前後兩段、`deflatedSharpe()` 依 screen.js 記在 localStorage 的試過組數校正）。條件預設值在 `assets/js/presets.js`。
- Kronos 驗證（第一階段，只有成績單）：`.github/workflows/kronos-eval.yml`（手動）→ `scripts/export_kline.mjs`（與網頁相同的還原 K 線）→ `scripts/kronos_eval.py`（restore / plan / predict / merge / attach / demo；只有 predict 需要 torch，其他只用標準函式庫）→ 快取 `kronos-eval-<run_id>` → deploy.yml 的 attach 放進 `kronos_eval.json` 並登記 `meta.bytes`、`meta.kronos`；網頁 `#kronos`（`assets/js/kronos.js`）。Kronos commit 與權重版本固定在 `KRONOS_COMMIT` / `MODELS`（改了要同步 workflow 的 ref）；合成 / 隨機權重結果只能 `--allow-test`。**網站不顯示 Kronos 預測**（第二階段才做，要先看成績單）。
- 教學影片：`assets/media/tutorial.mp4`（隨網站部署，README 的時間表連到它；README 上方的播放器是上傳到 GitHub 的同一支影片）、字幕在 `docs/media/`。畫面改版後影片會過時，要重做時用示範資料錄製。檔案要小於 10 MB（GitHub README 上傳影片的上限，two-pass 壓到約 9.6 MB）。
- `config/watchlist.csv`：追蹤清單（Yahoo 自選股 CSV，順序即顯示順序）。約 70 檔是 FinMind 免費額度上限（`test_repo_watchlist_is_valid` 會檢查）。
- 測試用清單是 `tests/fixtures/watchlist.json`（對應 fixtures 的合成資料），不是正式清單。

## 必守規則
- 來源抓失敗時沿用上一份的那一部分、日期照實標示，不可用空白蓋掉（`fault_inject.py` 會檢查）。
- 測試不可用固定秒數等待（`wait_for_timeout`）判斷結果，改等條件成立（`wait_until()`、`locator.wait_for()`）；不可依賴今天的日期。
- **FinMind token、Gemini / Claude 金鑰、Vercel 權杖絕不可出現在前端程式、網站輸出或 commit 中。** 只存在 GitHub Secrets 與本機環境變數。
- `replaceChildren()` 不可直接傳 null（會變成「null」文字），先 `.filter(Boolean)`；`h()` 會自動略過 null（ESLint 會檢查直接傳條件式的寫法）。
- 外部資料（股票名稱等）寫進 DOM 一律用 `textContent` / `render.js` 的 `h()`，不用 `innerHTML`。
- 不要在 fetch_data.py 重複定義模組層級的名稱（v7.3 的 `STOCK_CODE` 曾覆蓋搜尋清單的同名規則）。
- `index.html` 有 CSP（`script-src 'self'`）：不可加行內 `<script>` 或 `style="..."` 屬性。
- FinMind 月營收的月份用 `revenue_year` / `revenue_month`，不要用 `date`（date 是次月 1 日）。
- 缺資料顯示 N/A，不要用 0 或推估值填補。

## Skills
- `/finmind`：FinMind 官方 Agent Skill（`.claude/commands/finmind.md`），自然語言查 75+ 資料集。需 `FINMIND_TOKEN`。
- `weekly-maintenance`：每週維護流程（健檢、找 bug、不穩定的測試、清理、測試通過就合併上線）（`.claude/skills/weekly-maintenance/`）。
- `tw-stock-report`：用與網頁相同的計算產生分析報告（結論、價位表、六面向）（`.claude/skills/tw-stock-report/`）。
