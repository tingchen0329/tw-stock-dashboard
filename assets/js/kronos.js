/**
 * Kronos 回溯驗證成績單（#kronos）
 *
 * 資料：data/kronos_eval.json（.github/workflows/kronos-eval.yml 手動執行後，由 deploy.yml 的 attach 放上網站）
 * 第一階段只顯示「模型過去準不準」，網站其他地方不顯示任何 Kronos 預測。
 * 所有數字在 scripts/kronos_eval.py 算好，這裡只負責排版（外部資料一律經 h() 以 textContent 寫入）。
 */
import { h } from './render.js';
import { barChart, tableView } from './charts.js';
import * as F from './format.js';

const MARKETS = [['tw', '台股'], ['us', '美股']];
const KRONOS_URL = 'https://github.com/shiyu-coder/Kronos';   // 固定網址（不用資料裡的連結）
const RELEASE = '2025-08';     // Kronos 公開（arXiv 2508.02739）：之後的時間點對模型而言一定是沒看過的資料

const pct = (v, dp = 0) => (F.isNum(v) ? `${(v * 100).toFixed(dp)}%` : F.NA);
const spct = (v, dp = 1) => (F.isNum(v) ? `${v >= 0 ? '+' : ''}${(v * 100).toFixed(dp)}%` : F.NA);
const ic = (v) => (F.isNum(v) ? `${v >= 0 ? '+' : ''}${v.toFixed(3)}` : F.NA);
const icFull = (s) => (s && F.isNum(s.mean)
  ? `${ic(s.mean)}（t ${F.isNum(s.t) ? s.t.toFixed(1) : F.NA}，${Math.round((s.pos ?? 0) * s.n)}/${s.n} 期為正）` : F.NA);
const ym = (d) => (d ? d.slice(0, 7).replace('-', '/') : '');
const md = (d) => (d ? `${d.slice(5, 7)}/${d.slice(8, 10)}` : '');

/**
 * @param {HTMLElement} host
 * @param {object|null} data  kronos_eval.json
 * @param {{market?: string, onMarket?: (m:string)=>void}} [o]
 * @returns {() => void} cleanup
 */
export function renderKronos(host, data, { market = 'tw', onMarket = null } = {}) {
  if (!data?.results || !Object.keys(data.results).length) {
    host.replaceChildren(h('section', { class: 'overview kronos' },
      h('div', { class: 'overview-head' }, h('h2', {}, 'Kronos 模型回溯驗證')),
      h('p', { class: 'note' }, '還沒有驗證結果。到 GitHub 的 Actions → 「Kronos 驗證」→ Run workflow 執行一次（約 30–60 分鐘），完成後網站會自動更新。')));
    return () => {};
  }
  const models = Object.keys(data.results);
  const avail = MARKETS.filter(([m]) => models.some((k) => data.results[k][m]));
  const mk = avail.some(([m]) => m === market) ? market : avail[0][0];
  const ms = models.filter((k) => data.results[k][mk]);
  const R = Object.fromEntries(ms.map((k) => [k, data.results[k][mk]]));
  const V = Object.fromEntries(ms.map((k) => [k, data.verdict?.[k]?.[mk]]));
  const s = data.setup ?? {};
  const anchors = data.anchors?.[mk] ?? [];
  const first = R[ms[0]];
  const label = (k) => `Kronos-${k}`;
  const charts = [];

  const tabs = avail.length > 1 ? h('div', { class: 'seg', role: 'group', 'aria-label': '市場' }, avail.map(([m, t]) =>
    h('button', { type: 'button', 'aria-pressed': String(m === mk), on: { click: () => onMarket?.(m) } }, t))) : null;

  const test = data.synthetic || data.randomWeights
    ? h('p', { class: 'banner warn' }, data.synthetic
      ? '示範資料：這是用隨機漫步產生的合成結果（用來檢查頁面與計算），不是 Kronos 的真正成績。'
      : '測試結果：模型用的是隨機權重，不是 Kronos 的真正成績。')
    : null;
  const missing = data.missing?.length
    ? h('p', { class: 'banner warn' }, `有 ${data.missing.length} 個工作沒有完成（${[...new Set(data.missing.map((x) => label(x.model)))].join('、')}），`
      + '以下成績只用已完成的時間點計算。')
    : null;

  // ── 判讀 ──
  const cards = ms.map((k) => {
    const v = V[k];
    const info = data.models?.[k] ?? {};
    const strong = data.best === k && (v?.phase2 || v?.checks?.some((c) => c.ok));
    return h('div', { class: `panel kr-card${strong ? ' best' : ''}` },
      h('h3', {}, label(k), h('span', { class: 'muted' }, `（${info.params ?? ''} 參數）`),
        data.best === k && ms.length > 1 && (v?.phase2 || v?.checks?.some((c) => c.ok)) ? h('span', { class: 'badge' }, '表現較好') : null),
      v ? h('p', { class: `kr-verdict ${v.phase2 ? 'ok' : 'no'}` }, v.text) : null,
      v ? h('ul', { class: 'kr-checks' }, v.checks.map((c) =>
        h('li', { class: c.ok ? 'ok' : 'no' }, h('span', { class: 'kr-mark', 'aria-label': c.ok ? '通過' : '未通過' }, c.ok ? '✓' : '✗'), c.text))) : null);
  });

  // ── 指標對照表 ──
  const rows = [
    ['20 日方向命中率', (r) => pct(r.hit20), `一律看漲 ${pct(first.upShare20)}／20 日動能 ${pct(first.momHit20)}`],
    ['5 日方向命中率', (r) => pct(r.hit5), `一律看漲 ${pct(first.upShare5)}`],
    ['排序能力 RankIC（20 日）', (r) => icFull(r.ic), `20 日動能 ${icFull(first.momIc)}`],
    ['排序能力 RankIC（5 日）', (r) => icFull(r.ic5), ''],
    ['預測前 20% − 後 20% 的實際報酬差（每期平均）', (r) => spct(r.spread?.mean), `20 日動能 ${spct(first.momSpread?.mean)}`],
    [`實際落在 ${s.paths ?? ''} 條模擬路徑範圍內`, (r) => pct(r.cover), `理想約 ${pct(first.ideal)}`],
    ['實際低於／高於所有路徑', (r) => `${pct(r.below)}／${pct(r.above)}`, `理想各約 ${pct(first.idealTail)}`],
    ['未來 20 日波動度預測誤差（日波動）', (r) => pct(r.volMae, 2), `過去 60 日波動 ${pct(first.hvolMae, 2)}`],
    ['波動度排序 RankIC', (r) => ic(r.volIc?.mean), `過去 60 日波動 ${ic(first.hvolIc?.mean)}`],
    ['平均預測 20 日報酬／實際', (r) => `${spct(r.predMean)}／${spct(r.realMean)}`, ''],
  ];
  const table = h('div', { class: 'ov-wrap' }, h('table', { class: 'ov bt-stats kr-table' },
    h('thead', {}, h('tr', {}, ['指標', ...ms.map(label), '基準'].map((c) => h('th', { scope: 'col' }, c)))),
    h('tbody', {}, rows.map(([name, fn, base]) => h('tr', {},
      h('th', { scope: 'row' }, name), ...ms.map((k) => h('td', {}, fn(R[k]))), h('td', { class: 'muted' }, base))))));

  // ── 逐期 RankIC（表現較好的模型）──
  const pick = ms.includes(data.best) ? data.best : ms[0];
  const per = [...(R[pick].perAnchor ?? [])].sort((a, b) => (a.date < b.date ? -1 : 1));
  const chartBox = h('div');
  const hasIc = per.some((p) => F.isNum(p.ic));
  if (hasIc) {
    const ch = barChart(chartBox);
    ch.update({
      labels: per.map((p) => md(p.date)), values: per.map((p) => p.ic),
      colorFor: (v) => (v >= 0 ? 'var(--s1)' : 'var(--muted)'), fmt: ic, axisFmt: (v) => v.toFixed(1),
      tipRows: (i) => [{ value: ic(per[i].ic), label: `${label(pick)} RankIC` }, { value: ic(per[i].momIc), label: '20 日動能' },
        { value: pct(per[i].hit), label: '方向命中率' }, { value: String(per[i].n), label: '檔數' }],
      ariaLabel: `${label(pick)} 各時間點的排序能力 RankIC`, height: 180,
    });
    charts.push(ch);
  }
  const perTable = tableView(['時間點', '檔數', ...ms.map((k) => `${label(k)} RankIC`), '20 日動能 RankIC',
    ...ms.map((k) => `${label(k)} 命中率`), '清單平均實際報酬'],
  [...new Set(ms.flatMap((k) => (R[k].perAnchor ?? []).map((p) => p.date)))].sort().reverse().map((d) => {
    const at = (k) => (R[k].perAnchor ?? []).find((p) => p.date === d) ?? {};
    const any = at(pick).date ? at(pick) : at(ms.find((k) => at(k).date));
    return [d, String(any.n ?? ''), ...ms.map((k) => ic(at(k).ic)), ic(any.momIc), ...ms.map((k) => pct(at(k).hit)), spct(any.real)];
  }), { label: '各時間點明細（表格）' });

  const early = anchors.filter((d) => d.slice(0, 7) <= RELEASE).length;
  const info = data.models?.[pick] ?? {};
  host.replaceChildren(h('section', { class: 'overview kronos' },
    h('div', { class: 'overview-head' },
      h('h2', {}, 'Kronos 模型回溯驗證', h('span', { class: 'badge' }, '實驗性')),
      h('p', { class: 'note' }, `成績單產生於 ${F.when(data.generatedAt)}${data.dataAt ? `；使用 ${F.when(data.dataAt)} 的網站資料` : ''}`)),
    test, missing, tabs,
    h('p', { class: 'kr-intro' },
      h('a', { href: KRONOS_URL, target: '_blank', rel: 'noopener noreferrer' }, 'Kronos'),
      '是開源的 K 線預測模型（MIT 授權）。這裡只檢查它在你的追蹤清單上「過去準不準」，網站其他地方不會顯示它的預測。'),
    h('p', { class: 'note' },
      `驗證方式：${anchors.length} 個時間點（${ym(anchors[anchors.length - 1])}～${ym(anchors[0])}，每 ${s.step ?? 21} 個交易日一個），`
      + `每個時間點只給模型那天以前的 ${s.lookback ?? 400} 日還原 K 線，模擬未來 ${s.horizon ?? 20} 個交易日 × ${s.paths ?? 8} 條路徑`
      + `${mk === 'tw' ? '（每日漲跌限制 ±10%）' : ''}，再和實際走勢比較。共 ${first.n.toLocaleString()} 筆預測、${first.stocks} 檔。`
      + (mk === 'us' ? `美股只有 ${first.stocks} 檔，排序類指標（RankIC、前後 20%）的參考性很低。` : '')),
    h('div', { class: 'kr-cards' }, ...cards),
    table,
    per.length ? h('section', { class: 'panel kr-per' },
      h('h3', {}, `各時間點的排序能力（${label(pick)}）`),
      h('p', { class: 'note' }, '每根長條是一個時間點：把清單依模型預測的 20 日報酬排名，與實際報酬排名的相關係數。長期大多為正才算穩定有效。'),
      hasIc ? chartBox : h('p', { class: 'note' }, '檔數太少（每個時間點至少要 5 檔），無法計算排序能力。'), perTable) : null,
    h('details', { class: 'bt-caveats', open: true }, h('summary', {}, '這些指標怎麼看'),
      h('ul', {},
        h('li', {}, h('b', {}, '方向命中率：'), '預測 20 日後漲或跌、與實際相同的比例。股市長期偏多，「一律看漲」本身就常有 5 成以上，所以要明顯贏過它才算有用。'),
        h('li', {}, h('b', {}, '排序能力 RankIC：'), '每個時間點把清單依預測報酬排名，和實際報酬排名的相關係數（−1～+1）。量化選股實務上平均 0.03～0.05 就算有用；t 值 ≥ 2 才算統計上顯著。'),
        h('li', {}, h('b', {}, '前 20% − 後 20%：'), '每期預測最好的 20% 與最差的 20%，實際 20 日報酬的差距（未扣交易成本）。'),
        h('li', {}, h('b', {}, '模擬路徑範圍：'), `每檔 ${s.paths ?? 8} 條模擬路徑中最低～最高的 20 日報酬。如果模型對不確定性估得剛好，實際結果約有 ${pct(first.ideal)} 會落在範圍內、低於與高於各約 ${pct(first.idealTail)}；`
          + '落在範圍內太少代表模型太有自信，常常低於所有路徑代表預測偏樂觀。'),
        h('li', {}, h('b', {}, '波動度：'), '模擬路徑的每日報酬標準差，與實際未來 20 日比較；基準是直接拿過去 60 日的波動當預測。'),
        h('li', {}, h('b', {}, '判讀門檻（刻意保守）：'), '方向命中率比基準高 3 個百分點以上；RankIC 平均 ≥ 0.03、t 值 ≥ 2 且高於 20 日動能；範圍涵蓋率與理想值差 10 個百分點以內；波動度誤差小於過去 60 日波動且排序不輸。'
          + '排序有效 → 第二階段可做成選股的參考欄位；波動與範圍都有效 → 可在個股頁畫「未來 20 日可能區間」。'),
      )),
    h('details', { class: 'bt-caveats', open: true }, h('summary', {}, '驗證的限制'),
      h('ul', {},
        h('li', {}, h('b', {}, '樣本少：'), `${anchors.length} 個時間點（約 ${anchors.length} 個月），結果容易被單一波行情左右。`),
        h('li', {}, h('b', {}, '倖存者偏差：'), '股票池是現在的追蹤清單，不含期間內下市或被移除的股票；但這對模型與基準的影響相同，比較兩者的差距仍有意義。'),
        h('li', {}, h('b', {}, '資料洩漏：'), `Kronos 於 2025 年 8 月公開，預測期間在那之後的時間點對模型而言是沒看過的資料。`
          + (early ? `這次有 ${early} 個時間點早於公開日，模型可能看過那段走勢，成績可能偏高。` : '這次所有時間點都在公開日之後。')),
        h('li', {}, h('b', {}, '版本固定：'), `Kronos 原始碼 ${String(data.kronos?.commit ?? '').slice(0, 7)}、${label(pick)} 權重 ${String(info.sha ?? info.revision ?? '最新版').slice(0, 7)}、`
          + `取樣溫度 ${s.temperature ?? 1}、top-p ${s.topP ?? 0.9}、固定亂數種子，重跑結果可重現。`),
        h('li', {}, '過去績效不代表未來，這不是買賣建議。')))));
  return () => charts.forEach((c) => c.destroy());
}
