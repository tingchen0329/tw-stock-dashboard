/**
 * 產生「分析指令 v3（精簡版）」— 把網頁上的真實數據整理成可直接貼到任何 AI（Claude、ChatGPT、Gemini、Copilot）的提示詞
 *
 * 設計：
 *  - 數據一行一個主題、以「｜」分隔，日期只在與資料日不同時才標（v2 每行都重複來源與日期，約長一倍）
 *  - 指令只留會改變輸出的要求：結論先行、價位表附依據、引用數字、N/A 不推測
 *  - 參考價位是客觀計算值（前高前低、均線、河流圖價格帶），買賣區間由 AI 依這些數字判斷並說明依據
 */

import * as F from './format.js';
import { completeness } from './analytics.js';
import { marketLabel } from './search.js';
import { deadlinesOmitted } from './events.js';

const pct = (v, dp = 1) => F.pct(v, dp, true);
const join = (parts) => parts.filter(Boolean).join('｜');
/** '2026-09-30' → '26Q3' */
const quarter = (d) => (d ? `${d.slice(2, 4)}Q${Math.ceil(Number(d.slice(5, 7)) / 3)}` : 'N/A');
/** 與資料日相同就不重複標日期 */
const dateIf = (d, dataDay) => (d && String(d).slice(0, 10) !== dataDay ? `（${F.when(d)}）` : '');

/** 集保千張大戶（每週）；週變化需要兩週以上的累積資料 */
function holderLine(hs) {
  if (!hs) return '千張大戶 N/A';
  const wk = F.isNum(hs.p1000Chg) ? `，週 ${F.signed(hs.p1000Chg)} 百分點` : '';
  const ppl = F.isNum(hs.holdersChgPct) ? `，股東人數週 ${pct(hs.holdersChgPct, 2)}` : '';
  const retail = F.isNum(hs.p10) ? `；10 張以下散戶 ${F.pct(hs.p10)}${F.isNum(hs.p10Chg) ? `（週 ${F.signed(hs.p10Chg)} 百分點）` : ''}` : '';
  return `千張大戶持股 ${F.pct(hs.p1000)}（集保 ${F.when(hs.date)}${wk}${ppl}）${retail}${hs.signal ? `；${hs.signal.text}` : ''}`;
}

/** 借券賣出餘額（張） */
function sblLine(sb) {
  if (!sb) return '借券賣出餘額 N/A';
  const parts = [F.isNum(sb.chg1) && `日 ${F.signed(sb.chg1, 0)}`, F.isNum(sb.chg5) && `5日 ${F.signed(sb.chg5, 0)}`, F.isNum(sb.chg20) && `20日 ${F.signed(sb.chg20, 0)}`].filter(Boolean);
  return `借券賣出餘額 ${F.num(sb.bal, 0)}（${F.when(sb.date)}${parts.length ? `，${parts.join('、')}` : ''}${F.isNum(sb.days) ? `；約 ${F.num(sb.days, 1)} 天成交量` : ''}）`;
}

/** 注意 / 處置（證交所、櫃買公告） */
function alertLine(al) {
  if (!al || al.level === 'past') return null;
  const d = al.active || al.upcoming;
  return `【注意 / 處置】${join([
    d && `${al.active ? '處置中' : '即將處置'} ${F.when(d.start)}～${F.when(d.end)}${d.level ? `（${d.level}）` : ''}${d.match ? `，${d.match}` : ''}`,
    al.watch && `注意次數接近處置標準（${al.watch.text}）`,
    al.notices.length && `近 30 天被公布注意 ${al.notices.length} 次`,
  ])}`;
}

const cut = (t, n) => (t.length > n ? `${t.slice(0, n)}…` : t);

/** 接下來的事件（公司公告的日期 + 法定期限） */
function eventsLine(s) {
  const list = (s.upcoming || []).slice(0, 8);
  const omit = deadlinesOmitted(s.info) ? '；營收、財報期限未列（金融保險業規定不同）' : '';
  if (!list.length) return `【接下來的事件】目前沒有已公告的事件${omit}`;
  return `【接下來的事件】${join(list.map((e) => `${F.dayLabel(e.date)}${e.deadline ? '前' : ''} ${e.label}${e.note && !e.deadline ? `：${cut(e.note, 50)}` : ''}`))}${omit}`;
}

/** 重大訊息主旨（公開資訊觀測站），最多 8 則 */
function newsLine(n) {
  if (!n) return '【重大訊息】N/A';
  const range = `${n.full ? `近 ${n.days} 天` : `${F.when(n.since)} 起收錄`}，更新到 ${F.when(n.asOf)}`;
  if (!n.items.length) return `【重大訊息，${range}】無`;
  const more = n.items.length > 8 ? `（共 ${n.items.length} 則，列最新 8 則）` : '';
  return `【重大訊息主旨，${range}】${more}\n${n.items.slice(0, 8).map((x) => `　${F.when(x.date)} ${cut(x.subject, 70)}`).join('\n')}`;
}

function macroLine(macro) {
  if (!macro.length) return 'N/A';
  return join(macro.map((m) => {
    if (m.key === 'fed') return `Fed ${F.pct(m.value, 2)}`;
    if (m.key === 'keep') return `全市場擔保維持率 ${F.pct(m.value, 2)}（${F.signed(m.change, 2)} 個百分點${F.isNum(m.calls) ? `，低於 130% ${F.num(m.calls, 0)} 戶` : ''}）`;
    if (m.key === 'margin') return `上市融資餘額 ${F.num(m.value, 0)} 億（${pct(m.changePct, 2)}${F.isNum(m.ratio) ? `，占市值 ${F.pct(m.ratio, 2)}` : ''}）`;
    if (m.key === 'fut_oi') return `外資臺股期貨淨未平倉 ${F.signed(m.value, 0)} 口（日 ${F.signed(m.change, 0)}）`;
    if (m.key === 'pcr') return `臺指選擇權 P/C 未平倉比 ${F.pct(m.value, 2)}（${F.signed(m.change, 2)} 個百分點）`;
    const val = m.key === 'us10y' ? F.pct(m.value, 2) : F.num(m.value, m.key === 'usdtwd' ? 3 : m.value > 1000 ? 0 : 2);
    const when = m.key === 'txf_night' ? `，${F.when(m.time)}` : '';
    return `${m.label} ${val}（${pct(m.changePct, 2)}${when}）`;
  }));
}

function techLines(t) {
  if (!t) return ['【技術】N/A（股價資料不足）'];
  const cross = (x) => (x ? (x === 'golden' ? ' 黃金交叉' : ' 死亡交叉') : '');
  const lv = t.levels;
  return [
    `【技術】${join([
      `MA5 ${F.price(t.ma[5])}、MA20 ${F.price(t.ma[20])}、MA60 ${F.price(t.ma[60])}、MA240 ${F.price(t.ma[240])}，${t.alignment}`,
      `K ${F.num(t.k, 1)} D ${F.num(t.d, 1)}${cross(t.kdCross)}`,
      `RSI14 ${F.num(t.rsi, 1)}`,
      `MACD 柱 ${F.signed(t.osc)}${cross(t.macdCross)}`,
      `量比 ${F.num(t.volRatio, 2)}`,
    ])}`,
    `【高/低點】20日 ${F.price(lv.high20)} / ${F.price(lv.low20)}｜60日 ${F.price(lv.high60)} / ${F.price(lv.low60)}｜52週 ${F.price(lv.high250)} / ${F.price(lv.low250)}`,
  ];
}

const instructions = (aspects, index, events = false) => `請用繁體中文輸出，先結論後理由，每個判斷都引用上方數字：
1. 結論：評級（偏多／中性偏多／中性／中性偏空／偏空）、操作週期、一句理由
2. 價位表（Markdown 表格，欄位：項目｜價位｜依據）：買進區間、加碼點、賣出區間、支撐 1、支撐 2、壓力 1、壓力 2、破線停損價、合理價（本益比 × EPS）
3. ${aspects}，各 2–3 句
4. 三大優勢、三大風險；壓力測試：${index}回檔 10% 時可能價位
5. 操作前要再確認的 3 個數字${events ? `
6. 接下來的事件：只談上方列出的事件與重大訊息，依日期說明可能影響與觀察重點；沒有列出的不要自行補充` : ''}
規則：只用上方數據，N/A 照寫不推測；推估值標「推估」；不用 emoji；結尾註明「非投資建議」。`;

/** 股利政策與填息（台股） */
function dividendLine(d) {
  if (!d) return '【股利】N/A';
  const pol = d.policy.slice(-5);
  const e = d.last;
  return `【股利】${join([
    `連續 ${d.streak} 年配發現金股利`,
    pol.length && `近 ${pol.length} 年現金股利（${pol[0].year} 起）：${pol.map((r) => F.num(r.cash)).join(', ')} 元`,
    pol.some((r) => F.isNum(r.payout)) && `配發率 ${pol.map((r) => F.pct(r.payout, 0)).join(', ')}`,
  ])}\n　${join([
    e && `最近除息 ${e.date}（${F.num(e.dividend)} 元）${e.filled ? `，${e.fillDays} 個交易日填息` : e.inData ? '，尚未填息' : ''}`,
    F.isNum(d.avgFillDays) && `近 5 次平均填息 ${F.num(d.avgFillDays, 0)} 個交易日`,
    F.isNum(d.fillRate) && `填息率 ${F.pct(d.fillRate, 0)}`,
  ]) || 'N/A'}`;
}

/** 同業比較（兩個版本共用） */
function peerLine(p) {
  if (!p) return '【同業】N/A';
  const r = (x, w) => (x?.rank ? `第 ${x.rank} ${w}/${x.of}（中位數 ${F.num(x.median, 1)}）` : 'N/A');
  return `【同業：${p.industry}，${p.n} 檔】${join([`本益比 ${r(p.ranks.pe, '低')}`, `營收年增 ${r(p.ranks.revYoY, '高')}`, `ROE ${r(p.ranks.roe, '高')}`, `殖利率 ${r(p.ranks.yield, '高')}`])}`;
}

/** 美股內部人交易（SEC Form 4） */
function insiderLine(x) {
  if (!x) return '【內部人】N/A';
  const a = (o) => (o.n ? `${o.n} 筆 / ${o.people} 人 / ${F.num(o.shares, 0)} 股 / 約 US$${F.twd(o.value)}${o.plan ? `（${o.plan} 筆 10b5-1 預排）` : ''}` : '無');
  return `【內部人，近 6 個月 Form 4】公開市場買進 ${a(x.buy)}；賣出 ${a(x.sell)}`;
}

/** 相對大盤與風險（兩個版本共用） */
function riskLine(rk) {
  if (!rk) return '【相對大盤】N/A';
  const p = (x) => (x ? `${pct(x.stock)} vs ${pct(x.bench)}` : 'N/A');
  return `【相對大盤，比 ${rk.label}${rk.kind === 'tr' ? '（含息）' : '（價格指數）'}；個股報酬為還原股價】${join([
    `1月 ${p(rk.periods.m1)}`, `3月 ${p(rk.periods.m3)}`, `6月 ${p(rk.periods.m6)}`, `1年 ${p(rk.periods.y1)}`,
  ])}\n　${join([`Beta ${F.num(rk.beta, 2)}`, `年化波動 ${F.pct(rk.vol, 1)}（大盤 ${F.pct(rk.benchVol, 1)}）`, `近一年最大回撤 ${F.pct(rk.mdd, 1)}`])}`;
}

/** 美股版：資料來自 Yahoo 日線與 SEC 財報（沒有月營收、法人籌碼、本益比歷史） */
function buildPromptUS(s, macro) {
  const { info, price: px, valuation: v, tech: t, fundamentals: f } = s;
  const dataDay = t?.date || null;
  const etf = !f;
  const r = t?.returns;
  const L = [];
  L.push(`你是美股分析師，依下列數據分析 ${info.code} ${info.name}（${info.industry || '交易所 N/A'}${etf ? '｜無 SEC 財報，可能為 ETF 或外國公司' : ''}）。`);
  L.push(`資料日：${dataDay ? `${dataDay} 美東收盤` : 'N/A'}｜財報至 ${f?.latestQuarter ? quarter(f.latestQuarter) : 'N/A'}（SEC，日曆季）｜單位：美元`);
  L.push('來源：Yahoo Finance、美國證管會 SEC EDGAR（財報、Form 4）；分析師預估、機構持股、選擇權、前瞻財測無資料');
  L.push('');
  L.push(`【總經】${macroLine(macro)}`);
  L.push(`【股價】${join([
    px ? `${F.price(px.price)}（${pct(px.changePct, 2)}）` : 'N/A',
    r && `報酬（含息）5日 ${pct(r.d5)}、20日 ${pct(r.d20)}、60日 ${pct(r.d60)}、YTD ${pct(r.ytd)}、1年 ${pct(r.y1)}`,
    t && `位階 1年 ${F.num(t.pct1y, 0)}%、3年 ${F.num(t.pct3y, 0)}%`,
  ])}`);
  L.push(`【估值】${join([`本益比（近四季）${F.num(v.pe)}`, `股價淨值比 ${F.num(v.pb)}`])}（推估：收盤 ÷ SEC 財報）`);
  L.push(f
    ? `【財報】${join([
      `近四季 EPS ${F.num(f.eps4)}（年增 ${pct(f.eps4YoY)}）`,
      `最新一季營收年增 ${pct(f.revYoY)}`,
      `單季 EPS ${quarter(f.quarters.slice(-8)[0]?.date)} 起：${f.quarters.slice(-8).map((q) => F.num(q.eps)).join(', ') || 'N/A'}`,
    ])}\n　${join([
      `毛利/營益/淨利率 ${F.pct(f.margins?.gross, 1)} / ${F.pct(f.margins?.op, 1)} / ${F.pct(f.margins?.net, 1)}（去年同期 ${F.pct(f.marginsLastYear?.gross, 1)} / ${F.pct(f.marginsLastYear?.op, 1)} / ${F.pct(f.marginsLastYear?.net, 1)}）`,
      `ROE ${F.pct(f.roe, 1)}`, `ROA ${F.pct(f.roa, 1)}`, `負債比 ${F.pct(f.debtRatio, 1)}`, `流動比 ${F.pct(f.currentRatio, 0)}`,
    ])}\n　${join([
      `近四季自由現金流 ${F.usd(f.fcf4)}`,
      F.isNum(f.fcf4) && F.isNum(f.ni4) && f.ni4 > 0 && `FCF ÷ 淨利 ${F.num(f.fcf4 / f.ni4, 2)} 倍`,
      `單季營收年增 ${quarter(f.quarters.slice(-4)[0]?.date)} 起：${f.quarters.slice(-4).map((q) => pct(q.revYoY)).join(', ')}`,
    ])}`
    : '【財報】不適用（無 SEC us-gaap 財報）');
  L.push(riskLine(s.risk));
  L.push(insiderLine(s.insider));
  L.push(peerLine(s.peers));
  L.push(...techLines(t));
  L.push('');
  L.push(instructions(etf ? '總經、股價、技術、估值' : '總經、股價、基本面、技術、估值', 'S&P 500 / 那斯達克'));
  return L.join('\n');
}

export function buildPrompt(s, meta, macro = []) {
  if (s.info.market === 'us') return buildPromptUS(s, macro);
  const { info, price: px, valuation: v, tech: t, river: rv, revenue: rev, inst, instToday, margin, holding, fundamentals: f } = s;
  const c = completeness(s);
  const dataDay = meta?.market?.lastTradingDay || t?.date || null;
  const na = String(info.code).startsWith('00') ? '不適用（ETF）' : 'N/A';   // ETF 沒有本益比、營收、財報
  const L = [];

  L.push(`你是台股分析師，依下列數據分析 ${info.code} ${info.name}（${marketLabel(info.market)}｜${info.industry || '產業 N/A'}）。`);
  L.push(`資料日：${dataDay ? `${F.dayLabel(dataDay)}收盤` : 'N/A'}｜完整度 ${c.pct}%${c.missing.length ? `｜缺：${c.missing.join('、')}` : ''}`);
  L.push('來源：證交所、櫃買中心、FinMind、Yahoo、期交所、集保結算所、公開資訊觀測站；景氣燈號、PMI、董監持股、新聞報導無資料');
  L.push('');

  L.push(`【總經】${macroLine(macro)}`);

  const r = t?.returns;
  L.push(`【股價】${join([
    px ? `${F.price(px.price)}（${pct(px.changePct, 2)}${px.kind === '盤中' ? `，盤中 ${F.when(px.asOf)}` : dateIf(px.asOf, dataDay)}）` : 'N/A',
    r && `報酬（含息）5日 ${pct(r.d5)}、20日 ${pct(r.d20)}、60日 ${pct(r.d60)}、YTD ${pct(r.ytd)}、1年 ${pct(r.y1)}`,
    t && `位階 1年 ${F.num(t.pct1y, 0)}%、3年 ${F.num(t.pct3y, 0)}%`,
  ])}`);
  L.push(`【估值】${join([`本益比 ${F.num(v.pe)}`, `股價淨值比 ${F.num(v.pb)}`, `殖利率 ${F.pct(v.yield)}`])}${dateIf(v.asOf, dataDay)}`);

  L.push(rev
    ? `【營收】${join([
      `${rev.latest.period} ${F.twd(rev.latest.revenue)}，年增 ${pct(rev.latest.yoy)}、月增 ${pct(rev.latest.mom)}`,
      `近3月平均年增 ${pct(rev.avgYoY3)}`, `今年累計 ${pct(rev.ytdYoY)}`, `近12月累計 ${pct(rev.ttmYoY)}`,
    ])}\n　近12月年增（${rev.items.slice(-12)[0]?.period ?? ''} 起）：${rev.items.slice(-12).map((x) => pct(x.yoy)).join(', ')}`
    : `【營收】${na}`);

  L.push(f
    ? `【獲利】${join([
      `近四季 EPS ${F.num(f.eps4)}（年增 ${pct(f.eps4YoY)}，至 ${quarter(f.latestQuarter)}）`,
      f.epsSteps?.length && `${f.epsSteps[f.epsSteps.length - 1].date} 配股 / 分割 / 減資，之前各季 EPS 已換算成目前股數`,
      `單季 EPS ${quarter(f.quarters.slice(-8)[0]?.date)} 起：${f.quarters.slice(-8).map((q) => F.num(q.eps)).join(', ') || 'N/A'}`,
    ])}\n　${join([
      `毛利/營益/淨利率 ${F.pct(f.margins?.gross, 1)} / ${F.pct(f.margins?.op, 1)} / ${F.pct(f.margins?.net, 1)}（去年同期 ${F.pct(f.marginsLastYear?.gross, 1)} / ${F.pct(f.marginsLastYear?.op, 1)} / ${F.pct(f.marginsLastYear?.net, 1)}）`,
      `ROE ${F.pct(f.roe, 1)}`, `ROA ${F.pct(f.roa, 1)}`, `負債比 ${F.pct(f.debtRatio, 1)}`, `流動比 ${F.pct(f.currentRatio, 0)}`,
    ])}${F.isNum(f.fcf4) ? `\n　近四季自由現金流 ${F.twd(f.fcf4)}元${F.isNum(f.ni4) && f.ni4 > 0 ? `，FCF ÷ 淨利 ${F.num(f.fcf4 / f.ni4, 2)} 倍` : ''}` : ''}`
    : `【獲利】${na}`);
  L.push(dividendLine(s.dividends));

  const lots = (o) => `外資 ${F.lots(o.foreign)}、投信 ${F.lots(o.trust)}、自營 ${F.lots(o.dealer)}`;
  L.push(`【籌碼，張】${join([
    instToday && `當日${dateIf(instToday.date, dataDay)} ${lots(instToday)}`,
    inst && `5日 ${lots(inst.sum5)}`,
    inst && `20日 ${lots(inst.sum20)}`,
    inst?.foreignStreak && `外資連${inst.foreignStreak > 0 ? '買' : '賣'} ${Math.abs(inst.foreignStreak)} 日`,
  ]) || 'N/A'}\n　${join([
    holding ? `外資持股 ${F.pct(holding.ratio)}（20日 ${F.signed(holding.chg20)}、60日 ${F.signed(holding.chg60)} 百分點）` : '外資持股 N/A',
    margin ? `融資 ${F.num(margin.margin, 0)}（20日 ${F.signed(margin.marginChg20, 0)}）、融券 ${F.num(margin.short, 0)}（20日 ${F.signed(margin.shortChg20, 0)}）、券資比 ${F.pct(margin.shortRatio)}` : '融資券 N/A',
    sblLine(s.sbl),
    holderLine(s.holders),
  ])}`);
  if (alertLine(s.alert)) L.push(alertLine(s.alert));
  L.push(eventsLine(s));
  L.push(newsLine(s.news));

  L.push(riskLine(s.risk));
  L.push(peerLine(s.peers));
  L.push(...techLines(t));

  L.push(rv
    ? `【本益比河流圖】${join([
      `目前 ${F.num(rv.currentPE)} 倍，3年 ${F.num(rv.percentile, 0)} 百分位（${rv.zone}）`,
      `隱含 EPS ${F.num(rv.currentEPS)}`,
      `10/25/50/75/90 分位 ${rv.mults.map((m) => F.num(m, 1)).join(' / ')} 倍`,
      `對應價 25/50/75 分位 ${F.price(rv.fair.low)} / ${F.price(rv.fair.mid)} / ${F.price(rv.fair.high)}`,
    ])}`
    : `【本益比河流圖】${na === 'N/A' ? 'N/A（虧損或資料不足，改用股價淨值比）' : na}`);
  L.push('');

  L.push(instructions('總經、股價、基本面、籌碼、技術、估值', '加權指數', true));
  return L.join('\n');
}
