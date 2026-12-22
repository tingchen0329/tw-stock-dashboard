/**
 * 重大訊息與事件時間表（台股，純計算、不碰 DOM，可在 Node 測試）
 *
 * 資料：
 *   news.json / news_all.json  重大訊息（fetch_data.update_news 逐日累積近 30 天）
 *   events.json                除權息預告、股東會日期（fetch_data.update_events）
 *   alerts.json                處置起訖
 *   FinMind 股利政策表          已公告但還不在預告表上的除息日、現金股利發放日
 * 月營收、財報期限是法定最後期限（不是公司預告的日期），遇休市日順延到下一個開盤日。
 * 規定不同的公司（金融保險業、有保險子公司的公司）不列期限，不猜。
 */
import { isNum, daysBefore } from './format.js';
import { closedReason, nextOpen } from './market.js';

/** 事件最多往後看幾天（年報期限最遠約 3 個月） */
export const EVENT_HORIZON = 120;
/** 月營收可延到 15 日的非金融業（子公司是產險 / 壽險）：三商、和泰車（證交所 2026 年起） */
const INSURANCE_PARENTS = new Set(['2905', '2207']);

const isFinancial = (info) => /金融|保險|證券|銀行/.test(info?.industry || '') || INSURANCE_PARENTS.has(info?.code);
const isEtf = (code) => String(code).startsWith('00');
const pad = (n) => String(n).padStart(2, '0');
const roll = (d, market) => (closedReason(d, market) ? nextOpen(d, market) ?? d : d);
const num = (v) => { const n = v === null || v === undefined || v === '' ? NaN : Number(v); return Number.isFinite(n) ? n : null; };
/** 兩個日期相差幾天 */
export const daysUntil = (from, to) => Math.round((Date.parse(`${to}T00:00:00Z`) - Date.parse(`${from}T00:00:00Z`)) / 864e5);

/**
 * 個股近 30 天的重大訊息
 * @returns {{items: object[], asOf: string|null, since: string|null, full: boolean, days: number}|null} null = 資料還沒載入
 *   full：累積的資料是否已涵蓋整整 30 天（本站開始收錄後才逐日累積）
 */
export function newsFor(news, code, today) {
  if (!news?.cols) return null;
  const from = daysBefore(today, news.days || 30);
  const items = (news.rows?.[code] || [])
    .map((r) => Object.fromEntries(news.cols.map((c, i) => [c, r[i] ?? null])))
    .filter((x) => x.date >= from);
  const asOf = Object.values(news.asOf || {}).filter(Boolean).sort().pop() ?? null;
  return { items, asOf, since: news.since ?? null, full: !!news.since && news.since <= from, days: news.days || 30 };
}

/** 下一個還沒公布的月營收法定期限（次月 10 日） */
export function nextRevenueDue(latest, today, market = {}) {
  if (!latest || !isNum(latest.y) || !isNum(latest.m)) return null;
  const have = latest.y * 12 + latest.m;                          // 已公布到哪個月
  const [ty, tm] = today.split('-').map(Number);
  for (let k = ty * 12 + tm - 1; k <= ty * 12 + tm + 1; k++) {     // k = 營收月份（12 月 = 年 × 12 + 12）
    if (k <= have) continue;
    const m = ((k - 1) % 12) + 1;
    const y = (k - m) / 12;
    const due = roll(m === 12 ? `${y + 1}-01-10` : `${y}-${pad(m + 1)}-10`, market);
    if (due >= today) return { date: due, y, m };
  }
  return null;
}

/** 下一份還沒公布的財報法定期限（Q1 5/15、Q2 8/14、Q3 11/14、年報 3/31；第一上市 KY 公司 Q2 為 8/31） */
export function nextReportDue(latestQuarter, today, { ky = false, market = {} } = {}) {
  if (!latestQuarter) return null;
  const y = Number(today.slice(0, 4));
  const list = [y - 1, y].flatMap((yy) => [
    { end: `${yy}-03-31`, date: `${yy}-05-15`, label: `${yy} 年第 1 季財報` },
    { end: `${yy}-06-30`, date: ky ? `${yy}-08-31` : `${yy}-08-14`, label: `${yy} 年第 2 季財報` },
    { end: `${yy}-09-30`, date: `${yy}-11-14`, label: `${yy} 年第 3 季財報` },
    { end: `${yy}-12-31`, date: `${yy + 1}-03-31`, label: `${yy} 年年報` },
  ]);
  for (const q of list) {
    const date = roll(q.date, market);
    if (q.end > latestQuarter && date >= today) return { ...q, date };
  }
  return null;
}

const EXDIV = { 息: '除息', 權: '除權', 權息: '除權息' };
const money = (v) => `${Number(v.toFixed(4))} 元`;

/**
 * 事件時間表（今天起 EVENT_HORIZON 天內，依日期排序）
 * @returns {{date, days, key, label, note, deadline?: boolean, source}[]}
 */
export function upcomingEvents({ info, news = null, events = null, alert = null, dividend = null, revenue = null, latestQuarter = null, market = {}, today }) {
  const { code } = info;
  const out = [];
  const add = (date, key, label, note, source, extra = {}) => {
    if (!date || date < today || daysUntil(today, date) > EVENT_HORIZON) return;
    const same = out.find((x) => x.date === date && x.key === key);
    if (!same) out.push({ date, days: daysUntil(today, date), key, label, note: note || null, source, ...extra });
  };
  const listed = (kind) => Object.values(events?.[kind] || {}).flatMap((m) => m?.rows?.[code] || []);

  // 公司公告的日期：法人說明會、提報財報的董事會
  const cols = news?.cols || [];
  const at = (r, c) => r[cols.indexOf(c)] ?? null;
  for (const r of news?.rows?.[code] || []) {
    const kind = at(r, 'kind');
    if (kind === 'conf') add(at(r, 'eventDate'), 'conf', '法人說明會', at(r, 'subject'), '重大訊息');
    if (kind === 'board') add(at(r, 'eventDate'), 'board', '董事會（提報財報）', at(r, 'subject'), '重大訊息');
  }
  // 除權息：官方預告表優先，沒有才用 FinMind 股利政策表
  for (const [date, kind, cash] of listed('exdiv')) {
    add(date, 'exdiv', EXDIV[kind] ?? `除${kind}`, isNum(cash) ? `現金股利 ${money(cash)}` : kind === '權' ? null : '金額尚未公告', '除權息預告表');
  }
  const ix = Object.fromEntries((dividend?.cols || []).map((c, i) => [c, i]));
  for (const r of dividend?.rows || []) {
    const cash = (num(r[ix.CashEarningsDistribution]) || 0) + (num(r[ix.CashStatutorySurplus]) || 0);
    if (!(cash > 0)) continue;
    add(r[ix.CashExDividendTradingDate], 'exdiv', '除息', `現金股利 ${money(cash)}`, 'FinMind 股利政策');
    add(r[ix.CashDividendPaymentDate], 'pay', '現金股利發放', money(cash), 'FinMind 股利政策');
  }
  for (const [date, kind, elect] of listed('agm')) add(date, 'agm', `股東${kind}`.replace('股東股東', '股東'), elect ? '改選董監事' : null, '股東會日期彙總表');
  // 處置
  if (alert?.upcoming) add(alert.upcoming.start, 'disposal', '開始處置', alert.upcoming.match, '注意 / 處置公告');
  const d = alert?.active || alert?.upcoming;
  if (d) add(d.end, 'disposalEnd', '處置最後一天', null, '注意 / 處置公告');
  // 法定期限（ETF 沒有營收、財報；金融保險業期限不同 → 不列）
  if (!isEtf(code) && !isFinancial(info)) {
    const rv = nextRevenueDue(revenue, today, market);
    if (rv) add(rv.date, 'revenue', `${rv.m} 月營收公布期限`, '法定最後期限，多數公司會提早公布', '法定期限', { deadline: true });
    const board = out.some((x) => x.key === 'board');              // 公司已公告董事會日期 → 不必再列期限
    const rp = board ? null : nextReportDue(latestQuarter, today, { ky: /-KY/i.test(info.name || ''), market });
    if (rp) add(rp.date, 'report', `${rp.label}公布期限`, '法定最後期限，多數公司會提早公布', '法定期限', { deadline: true });
  }
  return out.sort((a, b) => (a.date === b.date ? 0 : a.date < b.date ? -1 : 1));
}

/** 這家公司的營收 / 財報期限規定不同，時間表沒有列出（畫面上要說明，避免誤會成沒有） */
export const deadlinesOmitted = (info) => !isEtf(info.code) && isFinancial(info);
