// 指標計算正確性 + 舊版 bug 的回歸測試
import { test } from 'node:test';
import assert from 'node:assert/strict';
import * as A from '../../assets/js/analytics.js';

const close = (n, f) => Array.from({ length: n }, (_, i) => f(i));
const near = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) < eps, `${a} ≈ ${b}`);
const table = (cols, rowsArr) => ({ cols, rows: rowsArr });

test('SMA', () => {
  assert.deepEqual(A.sma([1, 2, 3, 4, 5], 3), [null, null, 2, 3, 4]);
});

test('EMA 以前 n 筆平均為起點', () => {
  const e = A.ema([1, 2, 3, 4], 3);
  assert.deepEqual(e.slice(0, 2), [null, null]);
  near(e[2], 2);
  near(e[3], 4 * 0.5 + 2 * 0.5);
});

test('RSI：一路上漲 = 100、一路下跌 = 0', () => {
  assert.equal(A.rsi(close(30, (i) => 100 + i)).at(-1), 100);
  near(A.rsi(close(30, (i) => 100 - i)).at(-1), 0);
});

test('KD：收在 9 日最高點時 K 往 100 靠近、平盤時維持 50', () => {
  const up = close(40, (i) => 10 + i);
  const { K } = A.kd(up, up, up);
  assert.ok(K.at(-1) > 95);
  const flat = close(20, () => 10);
  assert.equal(A.kd(flat, flat, flat).K.at(-1), 50);
});

test('MACD：常數序列 DIF = 0', () => {
  const m = A.macd(close(60, () => 50));
  near(m.dif.at(-1), 0);
  near(m.osc.at(-1), 0);
});

test('月營收：月份用 revenue_year/revenue_month，不是 date（舊版 bug：月份晚一個月）', () => {
  const t = table(['revenue_year', 'revenue_month', 'revenue'], [
    [2025, 9, 100], [2025, 10, 110], [2026, 8, 150], [2026, 9, 120],
  ]);
  const r = A.revenueStats(t);
  assert.equal(r.latest.period, '2026-09');        // FinMind date 會是 2026-10-01
  near(r.latest.yoy, 20);                          // 120 / 100 − 1
  near(r.latest.mom, -20);                         // 120 / 150 − 1
});

test('月營收：年增率是正常的百分比（舊版把年份 2026 當去年營收，算出 +20272710561%）', () => {
  const t = table(['revenue_year', 'revenue_month', 'revenue'], [[2025, 4, 1033275118], [2026, 4, 1023839000]]);
  const r = A.revenueStats(t);
  assert.ok(Math.abs(r.latest.yoy) < 100);
});

test('三大法人：外資自營商算外資；連續買超天數', () => {
  const rowsArr = [];
  ['2026-10-15', '2026-10-16', '2026-10-17'].forEach((d, k) => {
    rowsArr.push([d, 'Foreign_Investor', 2000, 1000], [d, 'Foreign_Dealer_Self', 500, 0],
      [d, 'Investment_Trust', 0, 300], [d, 'Dealer_self', 100, 0], [d, 'Dealer_Hedging', 0, 50 * (k + 1)]);
  });
  const s = A.instStats(table(['date', 'name', 'buy', 'sell'], rowsArr));
  assert.equal(s.latest.foreign, 1500);
  assert.equal(s.latest.trust, -300);
  assert.equal(s.latest.dealer, 100 - 150);
  assert.equal(s.foreignStreak, 3);
  assert.equal(s.sum5.foreign, 4500);
});

test('融資融券：券資比', () => {
  const s = A.marginStats(table(['date', 'MarginPurchaseTodayBalance', 'ShortSaleTodayBalance'], [['2026-10-17', 10000, 500]]));
  near(s.shortRatio, 5);
});

test('河流圖：資料太少回傳 null；區間判斷正確', () => {
  const dates = close(300, (i) => `2025-${String(1 + Math.floor(i / 28)).padStart(2, '0')}-${String(1 + (i % 28)).padStart(2, '0')}`);
  const px = close(300, (i) => 100 + i * 0.1);
  const ps = { dates, close: px, open: px, high: px, low: px, volume: px };
  assert.equal(A.peRiver({ ...ps, dates: dates.slice(0, 30), close: px.slice(0, 30) }, table(['date', 'PER'], dates.slice(0, 30).map((d) => [d, 15]))), null);
  const per = dates.map((d, i) => [d, 10 + (i / 299) * 10]);      // 本益比 10 → 20，最後一天最高
  const r = A.peRiver(ps, table(['date', 'PER'], per));
  assert.equal(r.zone, '極高');
  near(r.currentEPS, px.at(-1) / 20);
  assert.equal(r.bands.length, 5);
});

test('財報：近四季 EPS、ROE、負債比', () => {
  const inc = []; const bal = [];
  const qs = ['2024-12-31', '2025-03-31', '2025-06-30', '2025-09-30', '2025-12-31', '2026-03-31', '2026-06-30', '2026-09-30'];
  qs.forEach((d, i) => {
    inc.push([d, 'EPS', i < 4 ? 1 : 2, '基本每股盈餘'], [d, 'Revenue', 100, '營業收入合計'], [d, 'GrossProfit', 40, '營業毛利'],
      [d, 'OperatingIncome', 20, '營業利益'], [d, 'IncomeAfterTaxes', 10, '本期淨利'], [d, 'Revenue_per', 100, '營業收入合計']);
    bal.push([d, 'TotalAssets', 1000, '資產總計'], [d, 'Liabilities', 400, '負債總計'], [d, 'Equity', 500, '權益總計'],
      [d, 'CurrentAssets', 300, '流動資產合計'], [d, 'CurrentLiabilities', 150, '流動負債合計']);
  });
  const cols = ['date', 'type', 'value', 'origin_name'];
  const f = A.fundamentals(table(cols, inc), table(cols, bal));
  assert.equal(f.eps4, 8);
  assert.equal(f.epsPrev4, 4);
  near(f.eps4YoY, 100);
  near(f.margins.gross, 40);
  near(f.roe, 40 / 500 * 100);
  near(f.debtRatio, 40);
  near(f.currentRatio, 200);
});

test('EPS：大量配股後，之前各季換算成目前股數；沒有事件或倍數不符就不動', () => {
  const cols = ['date', 'type', 'value', 'origin_name'];
  const qs = ['2024-12-31', '2025-03-31', '2025-06-30', '2025-09-30', '2025-12-31', '2026-03-31', '2026-06-30', '2026-09-30'];
  // 緯穎 2026-09-02 除權（7800 → 2614.99，約 3 倍）；淨利單位：百萬
  const make = (ni, eps) => table(cols, qs.flatMap((d, i) => [[d, 'EPS', eps[i], 'x'], [d, 'IncomeAfterTaxes', ni[i], 'x'], [d, 'EquityAttributableToOwnersOfParent', ni[i], 'x']]));
  const ni = [7100, 9790, 12120, 15411, 13792, 14114, 14969, 23364];
  const inc = make(ni, [38.19, 52.7, 65.23, 82.92, 74.21, 75.95, 80.43, 41.46]);
  const ps = { dates: ['2026-09-01', '2026-09-02'], close: [7800, 2600] };
  const ev = A.adjustEvents(ps, { divResult: table(['date', 'before_price', 'after_price', 'stock_or_cache_dividend'], [['2026-06-22', 5130, 4985.6, '息'], ['2026-09-02', 7800, 2614.99, '權']]) });
  const f = A.fundamentals(inc, null, ev);
  near(f.eps4, 117.5, 0.5);
  near(f.eps4YoY, 49.2, 0.5);                                         // 淨利年增 49%；直接相加會變成 +13.8%
  assert.equal(f.epsSteps.length, 1);
  assert.equal(f.epsSteps[0].date, '2026-09-02');
  assert.equal(f.quarters[6].epsRaw, 80.43);
  // 沒給事件（回測、只有除息）→ 原值
  near(A.fundamentals(inc, null).eps4, 272.05);
  near(A.fundamentals(inc, null, ev.filter((e) => e.kind !== 'stock')).eps4, 272.05);
  // 推算股數因特別股息等原因跳動，和除權倍數差很多 → 不換算
  const small = A.adjustEvents(ps, { divResult: table(['date', 'before_price', 'after_price', 'stock_or_cache_dividend'], [['2026-09-02', 100, 95, '權息']]) });
  near(A.fundamentals(inc, null, small).eps4, 272.05);
  // 事件在季底之後、財報公布之前：那一季已用新股數申報，只換算更早的季度
  const late = A.adjustEvents(ps, { actions: [['2025-08-25', 100, 400, '變更面額']] });
  const split = A.fundamentals(make(Array(8).fill(400), [4, 4, 1, 1, 1, 1, 1, 1]), null, late);
  assert.deepEqual(split.quarters.map((q) => q.eps), Array(8).fill(1));
  // 減資：股數變少，之前的 EPS 放大
  const cut = A.adjustEvents(ps, { actions: [['2025-08-25', 200, 100, '減資']] });
  assert.deepEqual(A.fundamentals(make(Array(8).fill(400), [1, 1, 1, 2, 2, 2, 2, 2]), null, cut).quarters.map((q) => q.eps), Array(8).fill(2));
});

test('財報：type 改名時用中文科目名稱備援', () => {
  const cols = ['date', 'type', 'value', 'origin_name'];
  const f = A.fundamentals(table(cols, [['2026-06-30', 'BasicEPS_new', 3.2, '基本每股盈餘（元）']]), null);
  assert.equal(f.quarters[0].eps, 3.2);
});

test('價格優先序：盤中價較新時用盤中價，否則用官方收盤', () => {
  const info = { code: '2330', name: '台積電', market: 'twse' };
  const mkt = { close: 1000, change: 10 };
  const asOf = { twse: '2026-10-19' };
  const a = A.summarize({ info, mkt, quote: { value: 1010, change: 10, changePct: 1, time: '2026-10-20T10:12+08:00' }, asOf });
  assert.equal(a.price.price, 1010);
  assert.equal(a.price.kind, '盤中');
  const b = A.summarize({ info, mkt, quote: { value: 1000, time: '2026-10-19T13:30+08:00' }, asOf });
  assert.equal(b.price.kind, '收盤');
  near(b.price.changePct, (10 / 990) * 100);
});

test('本益比、上櫃法人各用自己的資料日期（和股價更新時間不同）；舊資料沒有這些日期時用行情日期', () => {
  const sum = (market, asOf) => A.summarize({ info: { code: '1', name: 'x', market }, mkt: { close: 50, change: 1, pe: 10, pb: 1, foreign: 5 }, asOf });
  assert.equal(sum('twse', { twse: '2026-12-24', twsePe: '2026-12-23' }).valuation.asOf, '2026-12-23');
  assert.equal(sum('tpex', { tpex: '2026-12-24', tpexPe: '2026-12-22' }).valuation.asOf, '2026-12-22');
  assert.equal(sum('tpex', { tpex: '2026-12-24', tpexInst: '2026-12-23' }).instToday.date, '2026-12-23');
  assert.equal(sum('twse', { twse: '2026-12-24' }).valuation.asOf, '2026-12-24');
});

test('漲跌為 0 不是缺資料（0 不可當成 falsy 而不顯示）', () => {
  const s = A.summarize({ info: { code: '1', name: 'x', market: 'twse' }, mkt: { close: 50, change: 0 }, asOf: {} });
  assert.equal(s.price.change, 0);
  assert.equal(s.price.changePct, 0);
});

test('完整度：沒有任何資料時為 0%，並列出缺項', () => {
  const s = A.summarize({ info: { code: '1', name: 'x', market: 'twse' }, mkt: null, asOf: {} });
  const c = A.completeness(s);
  assert.equal(c.pct, 0);
  assert.ok(c.missing.includes('近四季 EPS'));
});

test('riskStats：相對大盤、Beta、波動度、最大回撤', async () => {
  const { riskStats } = await import('../../assets/js/analytics.js');
  const dates = Array.from({ length: 300 }, (_, i) => new Date(Date.UTC(2025, 0, 1) + i * 864e5).toISOString().slice(0, 10));
  const bench = { label: 'B', dates, close: dates.map((_, i) => 100 * 1.001 ** i * (1 + 0.01 * Math.sin(i))) };
  // 個股 = 大盤日報酬的 2 倍 → Beta 約 2
  const close = [100];
  for (let i = 1; i < 300; i++) close.push(close[i - 1] * (1 + 2 * (bench.close[i] / bench.close[i - 1] - 1)));
  const r = riskStats({ dates, close }, bench);
  assert.ok(Math.abs(r.beta - 2) < 0.01, `beta ${r.beta}`);
  assert.ok(Math.abs(r.vol / r.benchVol - 2) < 0.01);
  assert.ok(r.mdd <= 0);
  assert.equal(r.label, 'B');
  assert.ok(r.periods.y1 && Math.abs(r.periods.y1.excess - (r.periods.y1.stock - r.periods.y1.bench)) < 1e-9);
  // 對不上日期（少於 120 個共同交易日）→ null
  assert.equal(riskStats({ dates: dates.slice(0, 100), close: close.slice(0, 100) }, bench), null);
  assert.equal(riskStats({ dates, close }, null), null);
});

test('台股現金流量表：年初累計拆單季；缺上一期就略過', async () => {
  const { twCashflowRows } = await import('../../assets/js/analytics.js');
  const t = { cols: ['date', 'type', 'value', 'origin_name'], rows: [
    ['2025-03-31', 'CashFlowsFromOperatingActivities', 100, '營業活動之淨現金流入（流出）'],
    ['2025-03-31', 'PropertyAndPlantAndEquipment', -30, '取得不動產、廠房及設備'],
    ['2025-06-30', 'CashFlowsFromOperatingActivities', 250, '營業活動之淨現金流入（流出）'],
    ['2025-06-30', 'PropertyAndPlantAndEquipment', -50, '取得不動產、廠房及設備'],
    ['2025-12-31', 'CashFlowsFromOperatingActivities', 600, '營業活動之淨現金流入（流出）'],   // 缺 9 月 → 無法拆
  ] };
  const r = twCashflowRows(t);
  assert.deepEqual(r.map((x) => [x[0], x[1], x[2]]), [
    ['2025-03-31', 'OperatingCashFlow', 100], ['2025-03-31', 'Capex', 30],
    ['2025-06-30', 'OperatingCashFlow', 150], ['2025-06-30', 'Capex', 20]]);
});

test('股利與填息：民國年度、填息天數、尚未填息', async () => {
  const { dividendStats } = await import('../../assets/js/analytics.js');
  const ps = { dates: ['2025-07-01', '2025-07-02', '2025-07-03', '2025-07-04', '2026-07-01', '2026-07-02'], close: [100, 95, 97, 101, 110, 104] };
  const div = { cols: ['year', 'CashEarningsDistribution', 'StockEarningsDistribution'], rows: [['113年', 5, 0], ['114年第1季', 2, 0], ['114年第2季', 3, 0]] };
  const res = { cols: ['date', 'before_price', 'stock_and_cache_dividend', 'stock_or_cache_dividend'], rows: [['2025-07-02', 100, 5, '息'], ['2026-07-02', 108, 3, '息']] };
  const quarters = ['2024-03-31', '2024-06-30', '2024-09-30', '2024-12-31'].map((date) => ({ date, eps: 2.5 }));
  const d = dividendStats(div, res, ps, quarters);
  assert.deepEqual(d.policy.map((r) => [r.year, r.cash, r.times]), [[2024, 5, 1], [2025, 5, 2]]);
  assert.equal(d.policy[0].payout, 50);
  assert.equal(d.streak, 2);
  assert.equal(d.events[0].fillDays, 3);          // 07-02 起第 3 個交易日 07-04 收 101 ≥ 100
  assert.equal(d.events[1].filled, false);
  assert.ok(Math.abs(d.events[1].gap - (104 / 108 - 1) * 100) < 1e-9);
  assert.equal(d.fillRate, 50);
});

test('同業排名與內部人彙總', async () => {
  const { peerStats, insiderStats } = await import('../../assets/js/analytics.js');
  const sc = { cols: ['code', 'industry', 'pe', 'revYoY', 'roe', 'yield'], rows: [
    ['A', 'X', 10, 5, 10, 3], ['B', 'X', 20, 15, 8, 2], ['C', 'X', -5, 30, 1, 0], ['D', 'Y', 8, 1, 1, 1]] };
  const p = peerStats(sc, 'B');
  assert.equal(p.n, 3);
  assert.deepEqual(p.ranks.pe, { rank: 2, of: 2, median: 15 });          // 負本益比不列入
  assert.equal(p.ranks.revYoY.rank, 2);
  assert.equal(peerStats(sc, 'D'), null);                                  // 同產業只有自己
  const x = insiderStats({ filings: {
    a: { filed: '2026-10-01', tx: [{ date: '2026-10-01', owner: 'P1', code: 'P', shares: 10, price: 5 }] },
    b: { filed: '2026-09-01', tx: [{ date: '2026-09-01', owner: 'P2', code: 'S', shares: 4, price: 10, plan: true }, { date: '2026-09-01', owner: 'P2', code: 'F', shares: 1, price: 10 }] },
    c: { filed: '2025-01-01', tx: [{ date: '2025-01-01', owner: 'P3', code: 'S', shares: 999, price: 10 }] },
  } });
  assert.deepEqual([x.buy.value, x.sell.value, x.sell.plan, x.net], [50, 40, 1, 10]);     // 6 個月外的不算
  assert.equal(x.recent[0].date, '2026-10-01');
});

test('集保：散戶（10 張以下）週變化與籌碼集中度', async () => {
  const { holderStats, concentration } = await import('../../assets/js/analytics.js');
  const cols = ['date', 'p1000', 'p400', 'n1000', 'holders', 'p10'];
  const hs = holderStats({ cols, rows: { 2330: [['2026-11-13', 80, 88, 10, 1000, 12.0], ['2026-11-20', 80.4, 88.2, 11, 990, 11.8]] } }, '2330');
  assert.ok(Math.abs(hs.p10Chg - -0.2) < 1e-9);
  assert.equal(hs.signal.key, 'concentrate');
  assert.deepEqual(hs.series.p10, [12.0, 11.8]);
  // 只有一週資料（剛加入追蹤）→ 有持股比例，但沒有週變化、沒有訊號
  const first = holderStats({ cols, rows: { 2330: [['2026-11-20', 80.4, 88.2, 11, 990, 11.8]] } }, '2330');
  assert.equal(first.p10, 11.8);
  assert.equal(first.p10Chg, null);
  assert.equal(first.signal, null);
  assert.equal(concentration(-0.3, 0.2).key, 'disperse');
  assert.equal(concentration(0.03, -0.03).key, 'flat');                 // 變化太小視為持平
  assert.equal(concentration(0.3, 0.2).key, 'flat');                    // 同向不判定
});

test('借券賣出餘額：由共用日期、餘額序列、最新一列算出 1 / 5 / 20 日變化', async () => {
  const { sblStats } = await import('../../assets/js/analytics.js');
  const cols = ['date', 'bal', 'prev', 'sell', 'ret', 'short'];
  const dates = Array.from({ length: 25 }, (_, i) => `2026-11-${String(i + 1).padStart(2, '0')}`);
  const bal = dates.map((_, i) => 1000 + i * 10);
  const sbl = { cols, dates, bal: { 2330: bal }, last: { 2330: [dates[24], bal[24], bal[23], 5, 3, 9] } };
  const s = sblStats(sbl, '2330');
  assert.deepEqual([s.date, s.bal, s.chg1, s.chg5, s.chg20], ['2026-11-25', 1240, 10, 50, 200]);
  assert.deepEqual([s.sell, s.ret, s.short, s.n], [5, 3, 9, 25]);
  assert.deepEqual(s.series, { dates, bal });
  assert.equal(sblStats(sbl, '9999'), null);
  // 某幾天沒有資料（null）：跳過
  const gap = { ...sbl, bal: { 2330: bal.map((x, i) => (i === 10 ? null : x)) } };
  assert.equal(sblStats(gap, '2330').n, 24);
});
