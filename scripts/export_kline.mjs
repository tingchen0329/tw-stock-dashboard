#!/usr/bin/env node
/**
 * 匯出追蹤清單的還原日 K（Kronos 驗證的輸入）
 *
 * 用和網頁完全相同的 analytics.js（priceSeries → adjustEvents → adjustedSeries）：
 * 除權息、減資、分割已還原，模型不會把除權息缺口當成暴跌。
 *
 * 用法：node scripts/export_kline.mjs _site/data kline.json
 * 輸出：{ generatedAt, sourceAt, stocks: [{ code, name, market: 'tw'|'us', dates, open, high, low, close, volume }] }
 */
import { readFileSync, writeFileSync, existsSync } from 'node:fs';
import { resolve } from 'node:path';
import { priceSeries, adjustEvents, adjustedSeries } from '../assets/js/analytics.js';

const dir = resolve(process.argv[2] || '_site/data');
const outFile = resolve(process.argv[3] || 'kline.json');
const read = (name) => {
  const f = resolve(dir, name);
  return existsSync(f) ? JSON.parse(readFileSync(f, 'utf8')) : null;
};

const meta = read('meta.json');
if (!meta) {
  console.error(`找不到 ${dir}/meta.json`);
  process.exit(1);
}
const names = new Map((read('stocks.json')?.rows ?? []).map((r) => [r[0], r[1]]));
const actions = read('actions.json')?.rows ?? {};
const r4 = (v) => (Number.isFinite(v) ? Math.round(v * 1e4) / 1e4 : null);

function pack(code, market, detail, name) {
  const ps = priceSeries(detail?.tables?.price);
  if (ps.dates.length < 60) return null;
  const events = adjustEvents(ps, market === 'us'
    ? { divResult: detail?.tables?.divResult, dividends: detail?.dividends ?? null }
    : { divResult: detail?.tables?.divResult, actions: actions[code] ?? null });
  const a = adjustedSeries(ps, events);
  return {
    code, name: name ?? '', market, dates: a.dates,
    open: a.open.map(r4), high: a.high.map(r4), low: a.low.map(r4), close: a.close.map(r4), volume: a.volume.map((v) => (Number.isFinite(v) ? v : 0)),
    adjusted: a.applied,
  };
}

const stocks = [];
for (const code of meta.watchlist ?? []) {
  const s = pack(code, 'tw', read(`stock/${code}.json`), names.get(code));
  if (s) stocks.push(s);
}
for (const code of meta.usWatchlist ?? []) {
  const d = read(`us/stock/${code}.json`);
  const s = pack(code, 'us', d, d?.name);
  if (s) stocks.push(s);
}
writeFileSync(outFile, JSON.stringify({ generatedAt: new Date().toISOString(), sourceAt: meta.generatedAt, stocks }));
console.log(`kline: 台股 ${stocks.filter((s) => s.market === 'tw').length} 檔、美股 ${stocks.filter((s) => s.market === 'us').length} 檔 → ${outFile}`);
