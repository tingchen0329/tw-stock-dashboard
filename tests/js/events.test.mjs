import test from 'node:test';
import assert from 'node:assert/strict';
import { newsFor, nextRevenueDue, nextReportDue, upcomingEvents, deadlinesOmitted, daysUntil } from '../../assets/js/events.js';
import { summarize } from '../../assets/js/analytics.js';
import { buildPrompt } from '../../assets/js/prompt.js';

const NEWS = {
  asOf: { twse: '2026-12-21', tpex: '2026-12-20' }, since: '2026-12-01', days: 30,
  cols: ['date', 'time', 'subject', 'clause', 'kind', 'eventDate', 'detail'],
  rows: { 2330: [
    ['2026-12-21', '14:00', '公告取得設備', '第20款', null, null, '內容'],
    ['2026-12-20', '16:45', '受邀參加法人說明會', '第12款', 'conf', '2026-12-23', null],
    ['2026-11-01', '16:45', '超過 30 天但法說會還沒到', '第12款', 'conf', '2027-01-15', null],
    ['2026-12-18', '15:00', '115年度財務報告董事會召開日期', '第31款', 'board', '2027-02-10', null],
  ] },
};
const EVENTS = {
  exdiv: { twse: { asOf: '2026-12-22', rows: { 2330: [['2026-12-28', '息', 5], ['2027-01-04', '息', null]] } } },
  agm: { twse: { asOf: '2026-12-22', rows: { 2330: [['2026-12-30', '臨時會', true]] } } },
};
const T = '2026-12-22';
const tsmc = { code: '2330', name: '台積電', market: 'twse', industry: '半導體業' };

test('重大訊息：只列近 30 天、標示收錄起始日；沒載入回傳 null', () => {
  const n = newsFor(NEWS, '2330', T);
  assert.equal(n.items.length, 3);
  assert.equal(n.asOf, '2026-12-21');
  assert.equal(n.full, false);                                  // 12/01 才開始收錄，還沒滿 30 天
  assert.equal(newsFor(NEWS, '2330', '2026-12-31').full, true);
  assert.deepEqual(newsFor(NEWS, '9999', T).items, []);
  assert.equal(newsFor(null, '2330', T), null);
});

test('月營收期限：下一個還沒公布的月份、跨年、遇假日順延', () => {
  assert.deepEqual(nextRevenueDue({ y: 2026, m: 11 }, T), { date: '2027-01-11', y: 2026, m: 12 });   // 1/10 是週日
  assert.deepEqual(nextRevenueDue({ y: 2026, m: 10 }, '2026-12-05'), { date: '2026-12-10', y: 2026, m: 11 });
  assert.deepEqual(nextRevenueDue({ y: 2026, m: 11 }, '2026-12-05'), { date: '2027-01-11', y: 2026, m: 12 });
  assert.deepEqual(nextRevenueDue({ y: 2026, m: 10 }, T), { date: '2027-01-11', y: 2026, m: 12 });   // 11 月期限已過（資料還沒更新）
  assert.deepEqual(nextRevenueDue({ y: 2026, m: 12 }, '2027-01-20'), { date: '2027-02-10', y: 2027, m: 1 });
  const market = { holidays: [{ date: '2027-02-10', name: '春節' }] };
  assert.equal(nextRevenueDue({ y: 2026, m: 12 }, '2027-01-20', market).date, '2027-02-11');
  assert.equal(nextRevenueDue(null, T), null);
});

test('財報期限：年報 3/31、KY 公司第 2 季 8/31、已公布的跳過', () => {
  assert.equal(nextReportDue('2026-09-30', T).date, '2027-03-31');
  assert.equal(nextReportDue('2026-09-30', T).label, '2026 年年報');
  assert.equal(nextReportDue('2026-03-31', '2026-08-01').date, '2026-08-14');
  assert.equal(nextReportDue('2026-03-31', '2026-08-01', { ky: true }).date, '2026-08-31');
  assert.equal(nextReportDue('2026-06-30', '2026-08-10').date, '2026-11-16');                       // 11/14 是週六
  assert.equal(nextReportDue(null, T), null);
});

test('事件時間表：依日期排序，官方預告優先於 FinMind，有董事會日期就不列財報期限', () => {
  const dividend = { cols: ['CashEarningsDistribution', 'CashStatutorySurplus', 'CashExDividendTradingDate', 'CashDividendPaymentDate'],
    rows: [[4, 1, '2026-12-28', '2027-01-20'], [5, 0, '2026-09-17', '2026-10-08'], [0, 0, '2027-01-02', ''], [6, 0, '2027-03-18', '']] };
  const alert = { active: { start: '2026-12-18', end: '2026-12-25' } };
  const ev = upcomingEvents({ info: tsmc, news: NEWS, events: EVENTS, alert, dividend, revenue: { y: 2026, m: 11 }, latestQuarter: '2026-09-30', today: T });
  assert.deepEqual(ev.map((e) => [e.date, e.key]), [
    ['2026-12-23', 'conf'], ['2026-12-25', 'disposalEnd'], ['2026-12-28', 'exdiv'], ['2026-12-30', 'agm'], ['2027-01-04', 'exdiv'],
    ['2027-01-11', 'revenue'], ['2027-01-15', 'conf'], ['2027-01-20', 'pay'], ['2027-02-10', 'board'], ['2027-03-18', 'exdiv']]);
  const by = Object.fromEntries(ev.map((e) => [e.date, e]));
  assert.equal(by['2026-12-23'].days, 1);
  assert.equal(by['2026-12-28'].note, '現金股利 5 元');
  assert.equal(by['2026-12-28'].source, '除權息預告表');
  assert.equal(by['2027-01-04'].note, '金額尚未公告');
  assert.equal(by['2026-12-30'].label, '股東臨時會');
  assert.equal(by['2027-03-18'].source, 'FinMind 股利政策');
  assert.equal(by['2027-01-11'].deadline, true);
});

test('ETF 沒有期限；金融保險業與有保險子公司的公司不列期限並說明', () => {
  const base = { revenue: { y: 2026, m: 11 }, latestQuarter: '2026-09-30', today: T };
  assert.deepEqual(upcomingEvents({ info: { code: '0050', name: 'ETF' }, ...base }), []);
  for (const info of [{ code: '2881', industry: '金融保險業' }, { code: '2207', industry: '汽車工業' }]) {
    assert.deepEqual(upcomingEvents({ info, ...base }), []);
    assert.equal(deadlinesOmitted(info), true);
  }
  assert.equal(deadlinesOmitted({ code: '0055', industry: '金融' }), false);
  assert.equal(upcomingEvents({ info: tsmc, ...base }).length, 2);
  assert.equal(daysUntil('2026-12-22', '2027-01-11'), 20);
});

test('AI 分析指令：列出事件與重大訊息主旨；沒載入寫 N/A；美股不列', () => {
  const s = summarize({ info: tsmc, mkt: null, quote: null, tables: {}, news: NEWS, events: EVENTS, market: {}, today: T });
  const p = buildPrompt(s, { market: {} }, []);
  assert.match(p, /【接下來的事件】12\/23（三） 法人說明會：受邀參加法人說明會｜12\/28（一） 除息：現金股利 5 元/);
  assert.match(p, /【重大訊息主旨，12\/01 起收錄，更新到 12\/21】/);
  assert.match(p, /　12\/21 公告取得設備/);
  assert.match(p, /6\. 接下來的事件：只談上方列出的/);
  assert.doesNotMatch(p, /借券、千張大戶、董監持股無資料/);        // 已經有借券、千張大戶資料
  const none = buildPrompt(summarize({ info: tsmc, mkt: null, quote: null, tables: {}, today: T }), { market: {} }, []);
  assert.match(none, /【重大訊息】N\/A/);
  const us = summarize({ info: { code: 'NVDA', name: 'NVIDIA', market: 'us' }, mkt: null, quote: null, tables: {}, news: NEWS, today: T });
  assert.equal(us.news, null);
  assert.equal(us.upcoming, null);
  assert.doesNotMatch(buildPrompt(us, {}, []), /接下來的事件/);
});
