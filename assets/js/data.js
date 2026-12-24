/**
 * 資料載入
 *
 * 兩條路徑，輸出格式相同（{cols, rows} 資料表），analytics.js 不用分辨來源：
 *
 *  A. 追蹤清單內的股票 → 讀 data/stock/<代號>.json
 *     由 GitHub Actions 用 FinMind token 預先抓好（token 存在 GitHub Secrets，網頁看不到）
 *
 *  B. 追蹤清單外的股票 → 瀏覽器直接呼叫 FinMind「不帶 token」
 *     FinMind 免 token 額度：每個 IP 每小時 300 次；一檔約 8 次 → 每小時可查約 35 檔
 *     第一波（股價、本益比、月營收、法人）先回來就先畫；第二波（融資券、持股、財報）背景補齊
 *
 * 全市場行情（market.json）兩條路徑都會用到，確保任何股票都有當日價格、本益比、法人。
 */

import { fetchJSON, HttpError } from './net.js';
import { todayTPE, daysBefore } from './format.js';

const DATA = './data/';
const FINMIND = 'https://api.finmindtrade.com/api/v4/data';
const DAY = 24 * 3600 * 1000;

let version = '';          // 以 meta.generatedAt 當版本號：資料更新時網址改變 → 瀏覽器自動抓新的
const v = (path, ver = version) => `${DATA}${path}${ver ? `?v=${encodeURIComponent(ver)}` : ''}`;
let macroVersion = '';      // macro.json、macro_hist.json：夜間也會更新 → 用 meta.macroAt
let usVersion = '';         // us/ 底下的檔案：美股收盤在台北凌晨 → 用 meta.usAt

/**
 * 首次載入：meta 先抓（不走瀏覽器快取），其餘 5 個檔案平行抓。
 * 任何一個檔案失敗都不會讓整頁掛掉，只是對應區塊顯示「無資料」。
 */
export async function loadBootstrap() {
  let meta;
  try {
    meta = await fetchJSON(DATA + 'meta.json', { cache: 'no-cache', timeout: 8000 });
    version = meta.generatedAt || '';
    macroVersion = meta.macroAt || version;
    usVersion = meta.usAt || version;
  } catch {
    return { meta: null };          // 還沒部署過資料（或本機直接開檔案）→ 顯示設定說明
  }
  const opt = { ttl: 10 * 60 * 1000, persist: true, timeout: 15000 };
  const settle = (p) => p.then((x) => x, () => null);
  const [stocks, market, macro, quotes, spec, overview, actions, alerts] = await Promise.all([
    settle(fetchJSON(v('stocks.json'), opt)),
    settle(fetchJSON(v('market.json'), opt)),
    settle(fetchJSON(v('macro.json', macroVersion), opt)),
    settle(fetchJSON(v('quotes.json'), opt)),
    settle(fetchJSON(v('datasets.json'), { ...opt, ttl: DAY })),
    settle(fetchJSON(v('overview.json'), opt)),
    settle(fetchJSON(v('actions.json'), opt)),          // 減資 / 變更面額 / 分割（還原股價用，約數 KB）
    settle(fetchJSON(v('alerts.json'), opt)),           // 注意 / 處置股（約數 KB）
  ]);
  return { meta, stocks, market, macro, quotes, spec: stripComments(spec), overview, actions, alerts };
}

const OPT = { ttl: 10 * 60 * 1000, persist: true, timeout: 20000 };
/** 美股總覽（us/overview.json）與個股（us/stock/<代號>.json） */
export const loadUsOverview = () => fetchJSON(v('us/overview.json', usVersion), OPT);
export const loadUsScreen = () => fetchJSON(v('us/screen.json', usVersion), { ttl: 10 * 60 * 1000, persist: true, timeout: 20000 });
export const loadUsStock = (sym, signal) => fetchJSON(v(`us/stock/${encodeURIComponent(sym)}.json`, usVersion), { ...OPT, signal });
/** AI 報告代理網址（assets/ai.json，Deploy AI proxy 自動填入）；沒有就回傳 null */
export const loadAiConfig = () => fetchJSON('./assets/ai.json', { ttl: DAY, timeout: 8000 }).then((c) => c?.url || null, () => null);

/** 總經歷史（約一年日線，點總經卡片才下載）；版本跟著 macro.json */
export const loadMacroHist = () => fetchJSON(v('macro_hist.json', macroVersion), { ttl: 10 * 60 * 1000, persist: true, timeout: 15000 });

/** 集保千張大戶（追蹤清單逐週累積，約 100 KB）：個股頁背景載入 */
export const loadHolders = () => fetchJSON(v('holders.json'), { ttl: 10 * 60 * 1000, persist: true, timeout: 15000 });
/** 借券賣出餘額（追蹤清單逐日累積）：個股頁背景載入 */
export const loadSbl = () => fetchJSON(v('sbl.json'), { ttl: 10 * 60 * 1000, persist: true, timeout: 15000 });
/** 重大訊息（近 30 天逐日累積）：追蹤清單一份（含說明開頭）；其他公司另一份（只有主旨），查清單外的個股才下載 */
export const loadNews = () => fetchJSON(v('news.json'), { ttl: 10 * 60 * 1000, persist: true, timeout: 15000 });
export const loadNewsAll = () => fetchJSON(v('news_all.json'), { ttl: 10 * 60 * 1000, persist: true, timeout: 15000 });
/** 公司事件（除權息預告、股東會日期，約數十 KB）：個股頁背景載入 */
export const loadEvents = () => fetchJSON(v('events.json'), { ttl: 10 * 60 * 1000, persist: true, timeout: 15000 });
/** 選股條件回測資料（約 100 KB）：打開台股選股頁才下載 */
export const loadBacktest = () => fetchJSON(v('backtest.json'), { ttl: 10 * 60 * 1000, persist: true, timeout: 20000 });

/** Kronos 回溯驗證成績單（約 20 KB）：打開 #kronos 才下載；版本用 meta.kronos.generatedAt */
export const loadKronos = (ver) => fetchJSON(v('kronos_eval.json', ver || version), { ttl: 10 * 60 * 1000, persist: true, timeout: 15000 });

/** 全市場選股資料（約 300 KB，壓縮後約 80 KB）：第一次打開選股頁才下載 */
export const loadScreen = () => fetchJSON(v('screen.json'), { ttl: 10 * 60 * 1000, persist: true, timeout: 20000 });

const stripComments = (o) => (o ? Object.fromEntries(Object.entries(o).filter(([k]) => !k.startsWith('_'))) : {});

/* ───────── FinMind 即時查詢（免 token）───────── */

/** 和 Python 版 keep_row 相同規則：財報只留需要的科目 */
function keepRow(row, spec) {
  const types = spec.keep_types;
  const origins = spec.keep_origin;
  if (!types && !origins) return true;
  const t = String(row.type ?? '');
  if (t.endsWith('_per')) return false;
  const o = String(row.origin_name ?? '');
  return (types || []).includes(t) || (origins || []).some((s) => o.includes(s));
}

/** FinMind 物件陣列 → {cols, rows}（與 Python to_table 相同） */
export function toTable(data, spec) {
  const cols = spec.fields;
  return { cols, rows: data.filter((r) => keepRow(r, spec)).map((r) => cols.map((c) => r[c] ?? null)) };
}

async function finmindTable(code, spec, signal) {
  const start = daysBefore(todayTPE(), spec.days);
  const qs = new URLSearchParams({ dataset: spec.dataset, data_id: code, start_date: start });
  const res = await fetchJSON(`${FINMIND}?${qs}`, { signal, ttl: 15 * 60 * 1000, persist: true, timeout: 20000 });
  if (res.status !== undefined && res.status !== 200) throw new Error(res.msg || `FinMind status ${res.status}`);
  return toTable(res.data || [], spec);
}

/** 台股 ETF 代號一律 00 開頭 */
export const isEtf = (code) => code.startsWith('00');

/**
 * 取得個股資料表：追蹤清單讀網站上的個股檔，其他股票（或檔案讀不到、逾時）即時查 FinMind
 * @param {string} code
 * @param {object} ctx  { meta, spec, signal, onUpdate(tables, {done, errors, source}) }
 */
export async function loadStock(code, { meta, spec, signal, onUpdate }) {
  // A. 追蹤清單：一個檔案搞定
  if (meta?.watchlist?.includes(code)) {
    try {
      const d = await fetchJSON(v(`stock/${code}.json`), { signal, ttl: 10 * 60 * 1000, persist: true });
      onUpdate(d.tables || {}, { done: true, errors: d.errors || {}, source: 'prefetched', fetchedAt: d.fetchedAt });
      return;
    } catch (e) {
      if (e.name === 'AbortError') throw e;
      // 檔案不存在（例如剛加入清單、尚未部署）或逾時 → 改走 B
    }
  }

  // B. 即時查詢 FinMind（免 token），分兩波
  const tables = {};
  const errors = {};
  const entries = Object.entries(spec).filter(([, s]) => !(s.skipEtf && isEtf(code)));   // ETF 沒有本益比、營收、財報
  for (const wave of [1, 2]) {
    const jobs = entries.filter(([, s]) => (s.wave ?? 1) === wave);
    await Promise.all(jobs.map(async ([key, s]) => {
      try {
        tables[key] = await finmindTable(code, s, signal);
      } catch (e) {
        if (e.name === 'AbortError') throw e;
        errors[key] = e instanceof HttpError && e.status === 402
          ? 'FinMind 免費額度已用完（每小時 300 次），請稍後再試或把這檔加入追蹤清單'
          : String(e.message || e);
      }
    }));
    if (signal?.aborted) throw new DOMException('Aborted', 'AbortError');
    onUpdate({ ...tables }, { done: wave === 2, errors: { ...errors }, source: 'live' });
  }
}
