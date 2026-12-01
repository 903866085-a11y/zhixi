'use strict';
/* 知隙 MVP 前端：四步流程（建单 → 分析 → 评审 → 预览导出），全部数据来自本地后端 API。 */
const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.prototype.slice.call(document.querySelectorAll(s));

const S = {
  order: null, papers: [], batches: [], gaps: [], dropped: [], stats: {},
  selectedId: null, step: 1, preview: null, quick: false, appendix: false,
  eta: null, pollTimer: null, busy: false, rejecting: null, settings: null, history: []
};

const PLACEHOLDER_THEME = '未命名分析（请填写主题）';
const STATE_TEXT = { draft: '未开始', running: '分析中', paused: '已暂停', failed: '失败', done: '完成' };
const BATCH_TEXT = { pending: '等待', running: '进行中', done: '完成', failed: '失败', skipped: '已跳过' };
const STAGE_TEXT = { cards: '摘要卡', gaps: '缺口综合', topics: '选题生成' };

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

async function api(path, opts) {
  let r;
  try { r = await fetch(path, opts || {}); }
  catch (e) { throw new Error('无法连接本地服务，请确认后端已启动'); }
  let data = null;
  try { data = await r.json(); } catch (e) { /* 非 JSON */ }
  if (!r.ok || !data || data.ok === false) {
    const err = new Error((data && data.message) || ('请求失败（HTTP ' + r.status + '）'));
    err.code = data && data.code; err.status = r.status;
    throw err;
  }
  return data;
}

let toastTimer = null;
function toast(msg, bad) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast' + (bad ? ' bad' : '');
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 3600);
}

function setStep(n) {
  S.step = n;
  $$('.screen').forEach((el) => { el.hidden = true; });
  const map = { 1: '#screen-setup', 2: '#screen-analysis', 3: '#screen-review', 4: '#screen-preview' };
  $(map[n]).hidden = false;
  $$('#steps button').forEach((b) => b.classList.toggle('on', +b.dataset.step === n));
  window.scrollTo(0, 0);
}

function updateOrderBadge() {
  const el = $('#order-badge');
  if (!S.order) { el.hidden = true; el.textContent = ''; return; }
  el.hidden = false;
  el.textContent = '单 #' + S.order.id + ' · ' + orderStateText(S.order);
}

function orderStateText(o) {
  if (!o) return '';
  return o.completed_at ? '已完成' : (STATE_TEXT[o.state] || o.state);
}

function resetOrderState() {
  clearTimeout(S.pollTimer);
  S.order = null; S.papers = []; S.batches = []; S.gaps = []; S.dropped = []; S.stats = {};
  S.preview = null; S.selectedId = null; S.quick = false; S.eta = null;
  $('#batch-body').innerHTML = '<tr><td colspan="5" class="muted">暂无批次</td></tr>';
  $('#file-body').innerHTML = '<tr><td colspan="5" class="muted">暂无文件</td></tr>';
  $('#preview-body').innerHTML = ''; $('#queue').innerHTML = ''; $('#detail').innerHTML = '';
  $('#review-warn').textContent = '';
  renderPapers();
  updateOrderBadge();
}

function themeValue() { return $('#theme').value.trim(); }

function themeIsValid() {
  try { validateThemeLocal(themeValue()); return true; } catch (e) { return false; }
}

function validateThemeLocal(t, allowPlaceholder) {
  if (!t) throw new Error('请填写研究主题');
  if (!allowPlaceholder && t.indexOf('未命名分析') === 0) throw new Error('请填写具体研究主题');
  if (t.length > 500) throw new Error('研究主题不能超过 500 字（当前 ' + t.length + ' 字）');
  if (!/[0-9A-Za-z一-鿿]/.test(t)) throw new Error('研究主题不能只有符号或空格，请填写具体主题');
}

function themeHint() {
  const t = themeValue();
  const el = $('#theme-hint');
  let cls = '', msg = '';
  try {
    validateThemeLocal(t);
    if (t.length < 4) { cls = 'warn'; msg = '主题偏短，建议写清研究对象与问题。'; }
    else if (/影响|关系|研究|分析|探讨|问题/.test(t) && !/以|基于|——|：|特定|中国|省|市|年|行业|群体/.test(t)) {
      cls = 'warn'; msg = '主题偏宽，建议限定人群 / 地区 / 时间，例如「人工智能对制造业就业的影响（中国，2015—2025）」。';
    } else { cls = 'good'; msg = '主题看起来比较聚焦。'; }
  } catch (e) { cls = 'bad'; msg = e.message; }
  el.className = 'hint ' + cls;
  el.textContent = msg;
  updateStartButton();
}

let themeSaveTimer = null;
function scheduleThemeSave() {
  clearTimeout(themeSaveTimer);
  themeSaveTimer = setTimeout(async () => {
    if (!S.order || S.order.state !== 'draft') return;
    const t = themeValue();
    try { validateThemeLocal(t); } catch (e) { return; }
    try {
      const d = await api('/api/orders/' + S.order.id, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ theme: t })
      });
      S.order = d.order;
      renderPapers();
    } catch (e) { /* 失焦保存失败不打断输入 */ }
  }, 700);
}

async function ensureOrder(allowPlaceholder) {
  let t = themeValue();
  if (!t && S.order && S.order.state === 'draft' && S.order.theme && S.order.theme.indexOf('未命名分析') !== 0) {
    t = S.order.theme;
  }
  if (!t && allowPlaceholder) t = PLACEHOLDER_THEME;
  validateThemeLocal(t, allowPlaceholder);
  if (S.order && S.order.state === 'draft') {
    if (S.order.theme !== t) {
      const d = await api('/api/orders/' + S.order.id, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ theme: t })
      });
      S.order = d.order;
    }
    updateOrderBadge();
    return S.order;
  }
  if (S.order) throw new Error('当前分析单已进入分析阶段；如需更换主题或文献，请先「新建分析」');
  const d = await api('/api/orders', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ theme: t })
  });
  S.order = d.order;
  S.papers = [];
  renderPapers();
  updateOrderBadge();
  return S.order;
}

/* ---------------- ① 建单 ---------------- */

function paperMeta(p) {
  const mb = ((p.size || 0) / 1048576).toFixed(1) + 'MB';
  if (p.status === 'ok') return (p.lang || '') + ' · ' + (p.year || '年份未知') + ' · ' + mb;
  return mb;
}

function renderPapers() {
  const el = $('#paper-list');
  const ok = S.papers.filter((p) => p.status === 'ok').length;
  if (!S.papers.length) {
    el.innerHTML = '<div class="list-item muted">尚未导入文献</div>';
  } else {
    el.innerHTML = S.papers.map((p) => {
      let badge, err = '';
      if (p.status === 'ok') {
        badge = '<span class="badge green">已解析 ' + (p.pages || 0) + ' 页</span>';
        if ((p.ocr_pages || []).length) badge += '<span class="badge amber">OCR ' + p.ocr_pages.length + ' 页</span>';
      } else if (p.status === 'dup') {
        badge = '<span class="badge amber">已存在</span>';
        const target = S.papers.filter((x) => x.id === p.dup_of)[0];
        const label = target ? ('《' + esc(target.filename) + '》') : ('文献 #' + (p.dup_of || '?'));
        err = '<div class="paper-err">与本单' + label + '标题高度相似，已跳过；如需重新分析请点「新建分析」。</div>';
      } else {
        badge = '<span class="badge red">解析失败</span>';
        err = '<div class="paper-err">' + (p.fail_code ? '<span class="mono">' + esc(p.fail_code) + '</span> · ' : '')
          + esc(p.fail_reason || '未知原因') + '</div>';
      }
      const size = paperMeta(p);
      return '<div class="list-item"><span class="name" title="' + esc(p.filename) + '">' + esc(p.filename) + '</span>'
        + '<span class="meta">' + esc(size) + '</span>' + badge
        + '<button class="icon-btn" data-del="' + p.id + '">删除</button>' + err + '</div>';
    }).join('');
    el.querySelectorAll('[data-del]').forEach((b) => { b.onclick = () => deletePaper(+b.dataset.del); });
  }
  const msg = $('#setup-msg');
  if (S.papers.length) {
    const failed = S.papers.filter((p) => p.status === 'failed').length;
    const dup = S.papers.filter((p) => p.status === 'dup').length;
    msg.textContent = '共 ' + S.papers.length + ' 篇，解析成功 ' + ok + ' 篇'
      + (failed ? '，失败 ' + failed + ' 篇' : '') + (dup ? '，重复 ' + dup + ' 篇' : '')
      + (ok < 10 ? '（建议 ≥10 篇）' : '');
    if (!themeIsValid()) msg.textContent += '；请填写研究主题后开始分析';
  } else {
    msg.textContent = '至少需要 1 篇解析成功的文献才能开始分析';
  }
  updateStartButton();
}

function updateStartButton() {
  const ok = S.papers.filter((p) => p.status === 'ok').length;
  const themeOk = themeIsValid();
  const btn = $('#btn-start');
  btn.disabled = ok === 0 || S.busy || !themeOk;
  btn.title = ok === 0 ? '至少需要 1 篇解析成功的文献'
    : (!themeOk ? '请先填写研究主题' : '');
}

async function deletePaper(pid) {
  if (!S.order) return;
  if (!window.confirm('从本单移除该文献？')) return;
  try {
    await api('/api/orders/' + S.order.id + '/papers/' + pid, { method: 'DELETE' });
    S.papers = S.papers.filter((p) => p.id !== pid);
    renderPapers();
  } catch (e) { toast(e.message, true); }
}

async function addFiles(files) {
  files = Array.prototype.slice.call(files || []);
  if (!files.length) return;
  try { await ensureOrder(true); } catch (e) { toast(e.message, true); $('#theme').focus(); return; }
  const msg = $('#setup-msg');
  for (let i = 0; i < files.length; i++) {
    const f = files[i];
    if (f.size > 50 * 1024 * 1024) { toast('《' + f.name + '》超过 50MB，已跳过', true); continue; }
    if (!/\.pdf$/i.test(f.name) && f.type !== 'application/pdf') {
      toast('《' + f.name + '》不是 PDF，已跳过', true); continue;
    }
    if (S.papers.length >= 200) { toast('单次最多 200 篇，请分单分析', true); break; }
    msg.textContent = '正在上传并解析 ' + (i + 1) + '/' + files.length + '：《' + f.name + '》';
    try {
      const d = await api('/api/orders/' + S.order.id + '/papers?filename=' + encodeURIComponent(f.name), {
        method: 'POST', headers: { 'Content-Type': 'application/pdf', 'X-Filename': encodeURIComponent(f.name) }, body: f
      });
      if (d.paper) {
        S.papers = S.papers.filter((p) => p.id !== d.paper.id);
        S.papers.push(d.paper);
      }
      if (d.duplicate) toast(d.message || '本单已存在（相同内容），已跳过');
      (d.warnings || []).forEach((w) => toast(w));
      renderPapers();
    } catch (e) {
      toast('《' + f.name + '》上传失败：' + e.message, true);
    }
  }
  msg.textContent = '';
  renderPapers();
}

async function startAnalysis() {
  if (S.busy) return;
  S.busy = true;
  $('#btn-start').disabled = true;
  try {
    const o = await ensureOrder();
    const d = await api('/api/orders/' + o.id + '/analyze', { method: 'POST' });
    S.order = d.order;
    updateOrderBadge();
    (d.warnings || []).forEach((w) => toast(w));
    renderAnalysis();
    setStep(2);
    poll();
  } catch (e) {
    toast(e.message, true);
  } finally {
    S.busy = false;
    renderPapers();
  }
}

/* ---------------- ② 分析 ---------------- */

function poll() {
  clearTimeout(S.pollTimer);
  const run = async () => {
    if (!S.order) return;
    try {
      const d = await api('/api/orders/' + S.order.id + '/progress');
      S.order = d.order;
      S.batches = d.batches || [];
      S.papers = d.papers || S.papers;
      S.eta = d.eta_s;
      updateOrderBadge();
      renderAnalysis();
      if (d.order.state === 'running') S.pollTimer = setTimeout(run, 1500);
    } catch (e) {
      S.pollTimer = setTimeout(run, 3000);
    }
  };
  run();
}

function renderAnalysis() {
  const o = S.order;
  if (!o) return;
  $('#ana-theme').textContent = '《' + o.theme + '》';
  const badge = $('#ana-state');
  badge.textContent = STATE_TEXT[o.state] || o.state;
  badge.className = 'badge ' + (o.state === 'done' ? 'green' : o.state === 'failed' ? 'red' : o.state === 'paused' ? 'amber' : 'blue');
  $('#bar').style.width = Math.round((o.progress || 0) * 100) + '%';
  $('#ana-msg').textContent = o.message || (o.state === 'running' ? '正在分析，可离开本页，稍后回来查看进度。' : '');
  $('#ana-eta').textContent = (o.state === 'running' && S.eta) ? ('预计剩余约 ' + S.eta + ' 秒（按已完成批均速外推，可能有 ±30% 偏差）') : '';
  $('#ana-warn').textContent = '';
  $('#ana-warn').className = 'warn';

  const body = $('#batch-body');
  if (!S.batches.length) {
    body.innerHTML = '<tr><td colspan="5" class="muted">暂无批次</td></tr>';
  } else {
    body.innerHTML = S.batches.map((b) => {
      const partial = b.error_code === 'partial';
      const cls = b.status === 'done' ? (partial ? 'amber' : 'green') : b.status === 'failed' ? 'red' : b.status === 'skipped' ? 'amber' : '';
      const dur = b.duration_ms ? (b.duration_ms / 1000).toFixed(1) + 's' : '—';
      const statusText = partial ? '部分成功' : (BATCH_TEXT[b.status] || b.status);
      const errText = partial ? b.error_msg : [b.error_code, b.error_msg].filter(Boolean).join('：');
      return '<tr><td>' + STAGE_TEXT[b.stage] + '</td><td class="mono">#' + (b.stage === 'cards' ? 'C' : b.stage === 'gaps' ? 'G' : 'T') + b.idx
        + '</td><td><span class="badge ' + cls + '">' + statusText + '</span></td><td class="mono">' + dur
        + '</td><td class="mono">' + esc(errText) + '</td></tr>';
    }).join('');
  }

  const failed = S.batches.filter((b) => b.status === 'failed')[0];
  const paused = $('#paused');
  paused.hidden = o.state !== 'paused';
  $('#btn-retry').hidden = !failed;
  $('#btn-skip').hidden = !failed;
  $('#btn-resume').hidden = !(o.state === 'paused' && !failed);
  if (failed) {
    $('#paused-msg').textContent = '第 ' + failed.idx + ' 批（' + STAGE_TEXT[failed.stage] + '）失败：'
      + (failed.error_msg || failed.error_code) + '。已完成的批不会重跑。';
    $('#btn-retry').dataset.bid = failed.id;
    $('#btn-skip').dataset.bid = failed.id;
  } else {
    $('#paused-msg').textContent = '分析已暂停：' + (o.message || '');
  }
  const done = o.state === 'done';
  const gaps = (o.stats && o.stats.gap_total) || 0;
  $('#btn-gaps').hidden = !done || gaps === 0;
  $('#btn-quick').hidden = !done;
  $('#btn-quick').textContent = gaps === 0 ? '导出证据不足说明' : '快捷预览（未经评审）';
  renderFileDetail();
}

function renderFileDetail() {
  const body = $('#file-body');
  if (!body) return;
  const onlyFail = $('#chk-file-fail').checked;
  let rows = S.papers.slice();
  const failed = (p) => p.status === 'failed' || p.status === 'dup' || p.card_status === 'failed';
  if (onlyFail) rows = rows.filter(failed);
  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="5" class="muted">' + (S.papers.length ? '没有失败文件' : '暂无文件') + '</td></tr>';
    return;
  }
  body.innerHTML = rows.map((p) => {
    let parse, card, errs = [];
    if (p.status === 'ok') {
      parse = '<span class="badge green">成功</span> <span class="mono">' + (p.pages || 0) + ' 页</span>';
      if ((p.ocr_pages || []).length) parse += ' <span class="badge amber">OCR ' + p.ocr_pages.length + ' 页</span>';
    } else if (p.status === 'dup') {
      parse = '<span class="badge amber">重复</span>';
      const target = S.papers.filter((x) => x.id === p.dup_of)[0];
      errs.push('与本单' + (target ? ('《' + target.filename + '》') : ('文献 #' + (p.dup_of || '?'))) + '标题高度相似，已跳过');
    } else if (p.status === 'failed') {
      parse = '<span class="badge red">失败</span>';
      if (p.fail_code) errs.push('解析错误码 ' + p.fail_code);
      if (p.fail_reason) errs.push(p.fail_reason);
    } else {
      parse = '<span class="badge">待解析</span>';
    }
    if (p.status !== 'ok') {
      card = '<span class="muted">—</span>';
    } else if (p.card_status === 'ok') {
      card = '<span class="badge green">已生成</span>';
    } else if (p.card_status === 'failed') {
      card = '<span class="badge red">失败</span>';
      errs.push(p.card_error || '摘要卡生成失败');
    } else if (p.card_status === 'skipped') {
      card = '<span class="badge amber">已跳过</span>';
      errs.push(p.card_error || '该批已跳过');
    } else if (p.card_status === 'running') {
      card = '<span class="badge blue">处理中</span>';
    } else {
      card = '<span class="badge">待分析</span>';
    }
    const batch = p.card_batch ? '第 ' + p.card_batch + ' 批' : '—';
    const err = errs.length ? '<span class="mono">' + esc(errs.join('；')) + '</span>' : '<span class="muted">—</span>';
    return '<tr><td class="wrap">' + esc(p.filename) + '</td><td>' + parse + '</td><td>' + card
      + '</td><td class="mono">' + batch + '</td><td class="wrap">' + err + '</td></tr>';
  }).join('');
}

async function batchAction(kind) {
  const btn = kind === 'retry' ? $('#btn-retry') : $('#btn-skip');
  const bid = +btn.dataset.bid;
  if (!bid) return;
  try {
    const d = await api('/api/orders/' + S.order.id + '/batches/' + bid + '/' + kind, { method: 'POST' });
    S.order = d.order;
    S.batches = d.batches || [];
    toast(kind === 'retry' ? '已重新执行该批' : '已跳过该批，继续后续批次');
    renderAnalysis();
    poll();
  } catch (e) { toast(e.message, true); }
}

/* ---------------- ③ 评审 ---------------- */

function visibleGaps() {
  let arr = S.gaps.slice();
  const ft = $('#filter-type').value;
  if (ft) arr = arr.filter((g) => g.type === ft);
  const sort = $('#sort').value;
  if (sort === 'support') arr.sort((a, b) => ((b.support && b.support.count) || 0) - ((a.support && a.support.count) || 0));
  else if (sort === 'type') arr.sort((a, b) => String(a.type).localeCompare(String(b.type), 'zh'));
  if ($('#chk-top').checked) arr = arr.slice(0, 10);
  return arr;
}

function renderStats() {
  const st = S.stats || {};
  $('#stats').innerHTML = [
    ['采纳', st.adopted || 0], ['候选', st.candidate || 0], ['驳回', st.rejected || 0],
    ['剔除', st.dropped || 0], ['文献', st.papers_ok || 0]
  ].map((p) => '<span><b>' + p[1] + '</b>' + p[0] + '</span>').join('');
}

function renderQueue() {
  const arr = visibleGaps();
  $('#queue-count').textContent = '（' + arr.length + ' / ' + S.gaps.length + '）';
  $('#queue').innerHTML = arr.length ? arr.map((g) => {
    const confCls = g.confidence === '高' ? 'green' : g.confidence === '中' ? 'amber' : '';
    const statCls = g.status === 'adopted' ? 'green' : g.status === 'rejected' ? 'red' : '';
    const statTxt = g.status === 'adopted' ? '采纳' : g.status === 'rejected' ? '驳回' : '候选';
    return '<div class="gap-card ' + (g.status === 'rejected' ? 'rejected' : g.status === 'adopted' ? 'adopted' : '')
      + (S.selectedId === g.id ? ' sel' : '') + '" data-id="' + g.id + '">'
      + '<input type="checkbox" data-check="' + g.id + '"' + (g.status === 'adopted' ? ' checked' : '') + '>'
      + '<div style="flex:1"><div class="row" style="gap:6px"><span class="badge blue">' + esc(g.type) + '</span>'
      + '<span class="badge ' + confCls + '">置信度 ' + esc(g.confidence) + '</span>'
      + '<span class="badge ' + statCls + '">' + statTxt + '</span></div>'
      + '<div class="gap-desc">' + esc(g.description) + '</div>'
      + '<div class="gap-meta">支撑 ' + ((g.support && g.support.count) || 0) + ' 篇'
      + (g.support && g.support.years ? ' · ' + esc(g.support.years) : '') + '</div></div></div>';
  }).join('') : '<div class="detail-empty">没有符合条件的缺口</div>';
  $('#chk-all').checked = arr.length > 0 && arr.every((g) => g.status === 'adopted');
  $('#chk-all').disabled = arr.length === 0;
}

function renderPool() {
  const ok = S.papers.filter((p) => p.status === 'ok');
  const failed = S.papers.filter((p) => p.status === 'failed');
  const dup = S.papers.filter((p) => p.status === 'dup');
  const batches = S.batches;
  let html = '<div class="kv"><span class="k">解析成功</span><span>' + ok.length + ' 篇</span>'
    + '<span class="k">解析失败</span><span>' + failed.length + ' 篇</span>'
    + '<span class="k">重复跳过</span><span>' + dup.length + ' 篇</span></div>';
  if (failed.length) {
    html += '<div class="warn">' + failed.map((p) => '《' + esc(p.filename) + '》' + esc(p.fail_reason || '解析失败')).join('<br>') + '</div>';
  }
  const bad = batches.filter((b) => b.status === 'failed' || b.status === 'skipped');
  if (bad.length) {
    html += '<div class="warn">' + bad.map((b) => STAGE_TEXT[b.stage] + ' 第 ' + b.idx + ' 批：'
      + (b.status === 'skipped' ? '已跳过' : '失败（' + esc(b.error_code || '') + '）')).join('<br>') + '</div>';
  }
  html += '<h3 style="margin-top:16px">文献清单</h3>';
  html += ok.map((p) => '<div class="list-item"><span class="name" title="' + esc(p.title) + '">' + esc(p.title || p.filename)
    + '</span><span class="meta">' + esc(p.year || '') + ' · ' + esc(p.lang || '') + '</span></div>').join('');
  $('#pool').innerHTML = html;
}

function renderDetail() {
  const el = $('#detail');
  const g = S.gaps.filter((x) => x.id === S.selectedId)[0];
  if (!g) { el.innerHTML = '<div class="detail-empty">点击左侧缺口查看证据与选题</div>'; return; }
  const confCls = g.confidence === '高' ? 'green' : g.confidence === '中' ? 'amber' : '';
  const stat = g.status === 'adopted' ? '<span class="badge green">已采纳</span>'
    : g.status === 'rejected' ? '<span class="badge red">已驳回</span>' : '<span class="badge">候选</span>';
  const ev = (g.evidence || []).map((e) => '<div class="ev"><div class="ev-head">《<b>' + esc(e.title) + '</b>》'
    + (e.year ? '（' + esc(e.year) + '）' : '') + ' <span class="mono">第 ' + e.page + ' 页</span>'
    + (e.need_check ? ' <span class="tag">' + (e.source === 'ocr' ? 'OCR 识别，需核对原文' : '位置需人工核对') + '</span>' : '') + '</div>'
    + '<div class="quote">“' + esc(e.quote) + '”</div>'
    + '<div class="ctx">前文：' + esc((e.before || '').slice(-90)) + '<br>后文：' + esc((e.after || '').slice(0, 90)) + '</div></div>').join('');
  const topics = (g.topics || []).length ? g.topics.map((t) => '<div class="topic"><h4>' + esc(t.title) + '</h4>'
    + '<div class="lbl">研究问题</div><div>' + esc(t.rq) + '</div>'
    + '<div class="lbl">创新点</div><div>' + esc(t.innovation) + '</div>'
    + '<div class="lbl">研究设计建议</div><div>' + esc(t.design) + '</div>'
    + '<details><summary>5C 论证</summary><div class="small">' + esc(t.c5) + '</div></details></div>').join('')
    : '<div class="muted small">该缺口暂无选题（选题批失败或被跳过）；可点“重新生成选题”。</div>';
  const adoptTxt = g.status === 'adopted' ? '取消采纳' : g.status === 'rejected' ? '恢复为候选' : '采纳';
  el.innerHTML = '<div class="detail-head"><span class="badge blue">' + esc(g.type) + '</span>'
    + '<span class="badge ' + confCls + '">置信度 ' + esc(g.confidence) + '</span>' + stat + '</div>'
    + '<div class="detail-desc">' + esc(g.description) + '</div>'
    + (g.status === 'rejected' ? '<div class="warn">驳回理由：' + esc(g.reject_reason) + '</div>' : '')
    + '<div class="kv"><span class="k">置信度理由</span><span>' + esc(g.conf_why) + '</span>'
    + '<span class="k">证据强度</span><span>' + esc((g.support && g.support.years) || '') + ' · ' + esc((g.support && g.support.langs) || '') + '</span></div>'
    + '<h3 style="margin-top:16px">证据（' + (g.evidence || []).length + ' 条，页码=PDF 阅读器页码）</h3>' + (ev || '<div class="muted small">无</div>')
    + '<h3 style="margin-top:18px">候选选题（' + (g.topics || []).length + '）</h3>' + topics
    + '<div class="detail-actions"><button id="d-adopt" class="primary">' + adoptTxt + '</button>'
    + '<button id="d-reject" class="ghost">' + (g.status === 'rejected' ? '修改驳回理由' : '驳回') + '</button>'
    + '<button id="d-regen" class="ghost">重新生成选题</button></div>';
  $('#d-adopt').onclick = () => {
    const target = g.status === 'candidate' ? 'adopted' : 'candidate';
    setGapStatus(g.id, target);
  };
  $('#d-reject').onclick = () => { S.rejecting = g.id; $('#reject-reason').value = g.reject_reason || ''; $('#modal-reject').hidden = false; $('#reject-reason').focus(); };
  $('#d-regen').onclick = async () => {
    $('#d-regen').disabled = true;
    try {
      const d = await api('/api/orders/' + S.order.id + '/gaps/' + g.id + '/topics', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ k: 2 })
      });
      const i = S.gaps.findIndex((x) => x.id === g.id);
      if (i >= 0) S.gaps[i] = d.gap;
      renderDetail();
      toast('已重新生成选题');
    } catch (e) { toast(e.message, true); }
    const btn = $('#d-regen'); if (btn) btn.disabled = false;
  };
}

async function setGapStatus(id, status, reason) {
  try {
    const d = await api('/api/orders/' + S.order.id + '/gaps/' + id + '/status', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ status: status, reason: reason })
    });
    const i = S.gaps.findIndex((x) => x.id === id);
    if (i >= 0) S.gaps[i] = d.gap;
    S.stats = d.stats;
    renderStats(); renderQueue(); renderDetail();
    return true;
  } catch (e) {
    toast(e.message, true);
    renderQueue();
    return false;
  }
}

async function toggleAllVisible() {
  const arr = visibleGaps();
  if (!arr.length) return;
  const target = arr.every((g) => g.status === 'adopted') ? 'candidate' : 'adopted';
  $('#chk-all').disabled = true;
  try {
    for (const g of arr) {
      if (g.status === target) continue;
      const d = await api('/api/orders/' + S.order.id + '/gaps/' + g.id + '/status', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ status: target })
      });
      const i = S.gaps.findIndex((x) => x.id === g.id);
      if (i >= 0) S.gaps[i] = d.gap;
      S.stats = d.stats;
    }
    renderStats(); renderQueue(); renderDetail();
  } catch (e) {
    toast(e.message, true);
    renderQueue();
  }
}

async function openReview() {
  if (!S.order) { toast('请先开始分析', true); return; }
  if (S.order.state !== 'done') { toast('分析尚未完成，暂不能进入评审', true); return; }
  try {
    if (!S.papers.length) {
      const o = await api('/api/orders/' + S.order.id);
      S.papers = o.papers || []; S.batches = o.batches || []; S.order = o.order;
    }
    const d = await api('/api/orders/' + S.order.id + '/gaps');
    S.gaps = d.gaps || [];
    S.stats = d.stats || {};
    S.dropped = d.dropped || [];
    S.order = d.order;
    renderPool(); renderStats(); renderQueue();
    if (!S.selectedId || !S.gaps.some((g) => g.id === S.selectedId)) S.selectedId = S.gaps.length ? S.gaps[0].id : null;
    renderDetail();
    const w = $('#review-warn');
    if (d.empty) {
      w.textContent = '未识别到有效缺口（证据不足）。可导出「证据不足说明」，或在分析页补充文献后新建分析。';
    } else if (d.insufficient) {
      w.textContent = '有效缺口少于 5 条，可能证据不足；建议补充文献后重跑。';
    } else { w.textContent = ''; }
    setStep(3);
  } catch (e) { toast(e.message, true); }
}

/* ---------------- ④ 预览导出 ---------------- */

async function buildPreview(quick) {
  if (!S.order) return;
  S.quick = !!quick;
  S.appendix = $('#chk-appendix').checked;
  try {
    const q = '?all=' + (S.quick ? 1 : 0) + '&appendix=' + (S.appendix ? 1 : 0);
    const d = await api('/api/orders/' + S.order.id + '/preview' + q);
    S.preview = d.report;
    renderPreview();
    setStep(4);
  } catch (e) { toast(e.message, true); }
}

function renderPreview() {
  const r = S.preview;
  if (!r) return;
  $('#pv-title').textContent = r.unreviewed ? '选题建议书 · 预览（全部候选，未经评审）' : '选题建议书 · 预览';
  $('#pv-warn').textContent = r.unreviewed ? '本版为快捷预览：包含全部候选缺口，未经人工逐条评审。' : '';
  let html = '<h1>选题建议书</h1><div class="meta">研究主题：' + esc(r.theme) + ' ｜ 生成时间：' + esc(r.generated_at)
    + ' ｜ 文献 ' + r.paper_count + ' 篇 ｜ 选题 ' + r.topics.length + ' 个</div>';
  r.warnings.forEach((w) => { html += '<div class="banner">' + esc(w) + '</div>'; });
  if (!r.topics.length) {
    html += '<section><h2>证据不足说明</h2><p class="muted">未识别到有效缺口（证据不足），本文件列出被剔除缺口的原因与建议。</p>';
    if (r.dropped.length) {
      html += '<ul class="basis">' + r.dropped.map((d) => '<li>【' + esc(d.type) + '】' + esc(d.description)
        + ' —— ' + esc(d.reason) + '</li>').join('') + '</ul>';
    }
    html += '<p class="muted small">建议：补充更相关的文献、换用可复制文本的 PDF，或调整研究主题后重跑。</p></section>';
  }
  r.topics.forEach((t) => {
    html += '<section><h2>选题 ' + t.no + '：' + esc(t.title) + '</h2>'
      + '<div class="field"><b>研究问题</b>' + esc(t.rq) + '</div>'
      + '<div class="field"><b>立项依据</b>' + esc(t.gap.description) + '（置信度：' + esc(t.gap.confidence) + '）</div>'
      + '<ul class="basis">' + t.basis.map((e) => '<li>《' + esc(e.title) + '》' + (e.year ? '（' + esc(e.year) + '）' : '')
        + ' 第 ' + e.page + ' 页：“' + esc(e.quote) + '”' + (e.need_check ? ' <span class="tag">' + (e.source === 'ocr' ? 'OCR 识别，需核对原文' : '位置需人工核对') + '</span>' : '') + '</li>').join('') + '</ul>'
      + '<div class="field"><b>创新点</b>' + esc(t.innovation) + '</div>'
      + '<div class="field"><b>研究设计建议</b>' + esc(t.design) + '</div>'
      + '<div class="field muted small">文献支撑：' + t.support + ' 篇</div></section>';
  });
  if (r.appendix) {
    const a = r.appendix_data;
    if (a.unadopted.length) {
      html += '<section class="appendix"><h2>附录 A：未采用缺口</h2><ul class="basis">' + a.unadopted.map((u) =>
        '<li>【' + esc(u.type) + '｜置信度 ' + esc(u.confidence) + '】' + esc(u.description) + '</li>').join('') + '</ul></section>';
    }
    if (a.rejected.length) {
      html += '<section class="appendix"><h2>附录 B：驳回记录</h2><ul class="basis">' + a.rejected.map((u) =>
        '<li>【' + esc(u.type) + '】' + esc(u.description) + ' —— 驳回理由：' + esc(u.reason) + '</li>').join('') + '</ul></section>';
    }
    if (a.no_topic.length) {
      html += '<section class="appendix"><h2>附录 C：未生成选题的缺口</h2><ul class="basis">' + a.no_topic.map((u) =>
        '<li>【' + esc(u.type) + '】' + esc(u.description) + '（选题批失败或被跳过）</li>').join('') + '</ul></section>';
    }
  }
  $('#preview-body').innerHTML = html;
}

function exportFile(fmt) {
  if (!S.order) return;
  const url = '/api/orders/' + S.order.id + '/export?format=' + fmt
    + '&all=' + (S.quick ? 1 : 0) + '&appendix=' + (S.appendix ? 1 : 0);
  const a = document.createElement('a');
  a.href = url;
  document.body.appendChild(a);
  a.click();
  a.remove();
}

/* ---------------- 设置 ---------------- */

function updateModeBadge(llm) {
  if (llm) S.settings = llm;
  const b = $('#mode-badge');
  const c = S.settings;
  if (!c) return;
  b.textContent = (c.mode === 'mock' ? '离线 Mock' : '真实模型') + ' · ' + (c.model || '');
  b.className = 'badge ' + (c.mode === 'mock' ? 'amber' : 'green');
  b.title = c.mode === 'mock' ? '当前为离线确定性 Mock，不调用外部 API' : '调用 ' + (c.base_url || '');
}

async function openSettings() {
  try {
    const d = await api('/api/settings');
    const c = d.llm;
    $('#set-base').value = c.base_url || '';
    $('#set-model').value = c.model || '';
    $('#set-key').value = '';
    $('#set-key').placeholder = c.has_key ? ('已保存 ' + c.api_key + '，留空表示不修改') : '未设置（真实模式必填）';
    $('#set-ocr').checked = !!(d.ocr && d.ocr.enabled);
    $('#set-result').textContent = '';
    $('#set-result').className = 'hint';
    $('#modal-settings').hidden = false;
  } catch (e) { toast(e.message, true); }
}

async function saveSettings() {
  $('#set-result').textContent = '';
  $('#set-result').className = 'hint';
  try {
    const d = await api('/api/settings', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ base_url: $('#set-base').value, api_key: $('#set-key').value,
        model: $('#set-model').value, ocr_enabled: $('#set-ocr').checked })
    });
    updateModeBadge(d.llm);
    toast('设置已保存');
    $('#set-key').value = '';
    $('#set-key').placeholder = d.llm.has_key ? ('已保存 ' + d.llm.api_key + '，留空表示不修改') : '未设置';
    if (d.ocr && d.ocr.enabled && !d.ocr.has_key) {
      $('#set-result').className = 'hint warn';
      $('#set-result').textContent = 'OCR 已开启，但尚未配置 API Key；扫描件暂时无法识别。';
    }
  } catch (e) { toast(e.message, true); }
}

async function testSettings() {
  const el = $('#set-result');
  el.className = 'hint';
  el.textContent = '正在自检…';
  try {
    const d = await api('/api/settings/test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ base_url: $('#set-base').value, api_key: $('#set-key').value, model: $('#set-model').value })
    });
    const r = d.result || {};
    el.className = 'hint ' + (r.ok ? 'good' : 'bad');
    el.textContent = r.message || '自检完成';
  } catch (e) {
    el.className = 'hint bad';
    el.textContent = e.message;
  }
}

/* ---------------- 绑定与初始化 ---------------- */

function restore(d) {
  S.order = d.order;
  S.papers = d.papers || [];
  S.batches = d.batches || [];
  S.eta = d.eta_s;
  const theme = d.order.theme || '';
  $('#theme').value = theme.indexOf('未命名分析') === 0 ? '' : theme;
  $('#theme').disabled = d.order.state !== 'draft';
  renderPapers();
  themeHint();
  updateOrderBadge();
  if (d.order.state === 'draft') { setStep(1); return; }
  renderAnalysis();
  setStep(2);
  if (d.order.state === 'running') poll();
}

function historyMeta(o) {
  const st = o.stats || {};
  const total = (st.papers_ok || 0) + (st.papers_failed || 0) + (st.papers_dup || 0);
  let s = '单 #' + o.id + ' · ' + orderStateText(o)
    + ' · ' + (o.created_at || '')
    + ' · 文献 ' + (st.papers_ok || 0) + '/' + total
    + ' · 缺口 ' + (st.gap_total || 0);
  if (o.ocr_pages) s += ' · OCR ' + o.ocr_pages + ' 页';
  if (o.cost_cny) s += ' · ¥' + Number(o.cost_cny).toFixed(2);
  return s;
}

async function loadHistory() {
  const el = $('#history-list');
  el.innerHTML = '<div class="muted small" style="padding:14px 2px">加载中…</div>';
  try {
    const d = await api('/api/orders?limit=50');
    S.history = d.orders || [];
    if (!S.history.length) {
      el.innerHTML = '<div class="muted small" style="padding:14px 2px">暂无历史记录</div>';
      return;
    }
    el.innerHTML = S.history.map((o) => {
      const cls = (o.completed_at || o.state === 'done') ? 'green' : o.state === 'failed' ? 'red' : o.state === 'paused' ? 'amber' : 'blue';
      return '<div class="history-item" data-oid="' + o.id + '">'
        + '<div class="h-main"><div class="h-theme">#' + o.id + ' · ' + esc(o.theme) + '</div>'
        + '<div class="h-meta">' + esc(historyMeta(o)) + '</div></div>'
        + '<span class="badge ' + cls + '">' + orderStateText(o) + '</span>'
        + '<button class="ghost" data-open="' + o.id + '">打开</button></div>';
    }).join('');
    el.querySelectorAll('[data-open]').forEach((b) => {
      b.onclick = (e) => { e.stopPropagation(); openHistoryOrder(+b.dataset.open); };
    });
    el.querySelectorAll('.history-item').forEach((row) => {
      row.onclick = () => openHistoryOrder(+row.dataset.oid);
    });
  } catch (e) {
    el.innerHTML = '<div class="muted small" style="padding:14px 2px">' + esc(e.message) + '</div>';
  }
}

async function openHistory() {
  $('#modal-history').hidden = false;
  await loadHistory();
}

async function openHistoryOrder(id) {
  try {
    const d = await api('/api/orders/' + id);
    $('#modal-history').hidden = true;
    resetOrderState();
    restore(d);
    if (d.order.state === 'done') await openReview();
    toast('已打开单 #' + id);
  } catch (e) { toast(e.message, true); }
}

async function newOrder() {
  if (!window.confirm('新建分析？当前单会保留在历史记录中，可随时打开。')) return;
  clearTimeout(S.pollTimer);
  try {
    const d = await api('/api/orders', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ theme: PLACEHOLDER_THEME })
    });
    resetOrderState();
    S.order = d.order;
    $('#theme').value = '';
    $('#theme').disabled = false;
    setStep(1);
    themeHint();
    updateOrderBadge();
    $('#theme').focus();
    toast('已新建分析单 #' + d.order.id + '，请填写主题并导入文献');
  } catch (e) { toast(e.message, true); }
}

async function completeOrder() {
  if (!S.order || S.order.state !== 'done') { toast('分析尚未完成，暂不能标记完成任务', true); return; }
  if (!window.confirm('完成任务？本单会保存到历史记录，并返回建单首页。')) return;
  try {
    await api('/api/orders/' + S.order.id + '/complete', { method: 'POST' });
    resetOrderState();
    $('#theme').value = '';
    $('#theme').disabled = false;
    setStep(1);
    themeHint();
    toast('任务已完成，已保存到历史记录');
  } catch (e) { toast(e.message, true); }
}

function bind() {
  $('#theme').addEventListener('input', () => { themeHint(); scheduleThemeSave(); });
  $$('.chips button').forEach((b) => {
    b.onclick = () => { $('#theme').value = b.dataset.theme; themeHint(); scheduleThemeSave(); };
  });
  $('#btn-pick').onclick = () => $('#file').click();
  $('#drop').onclick = () => $('#file').click();
  $('#file').onchange = (e) => {
    const fs = Array.from(e.target.files || []);
    e.target.value = '';
    if (!fs.length) { toast('没有读取到文件，请重试或改用拖拽上传', true); return; }
    addFiles(fs);
  };
  $('#drop').addEventListener('dragover', (e) => { e.preventDefault(); $('#drop').classList.add('over'); });
  $('#drop').addEventListener('dragleave', () => $('#drop').classList.remove('over'));
  $('#drop').addEventListener('drop', (e) => {
    e.preventDefault(); $('#drop').classList.remove('over');
    addFiles(e.dataTransfer.files);
  });
  $('#btn-clear').onclick = async () => {
    if (!S.order || !S.papers.length) { toast('没有可清空的文献'); return; }
    if (!window.confirm('清空全部 ' + S.papers.length + ' 篇文献？此操作不可撤销。')) return;
    try {
      await api('/api/orders/' + S.order.id + '/papers', { method: 'DELETE' });
      S.papers = [];
      renderPapers();
      toast('已清空全部文献');
    } catch (e) { toast(e.message, true); }
  };
  $('#btn-start').onclick = startAnalysis;
  $('#btn-resume').onclick = async () => {
    try {
      const d = await api('/api/orders/' + S.order.id + '/analyze', { method: 'POST' });
      S.order = d.order; renderAnalysis(); poll();
    } catch (e) { toast(e.message, true); }
  };
  $('#btn-retry').onclick = () => batchAction('retry');
  $('#btn-skip').onclick = () => batchAction('skip');
  $('#btn-gaps').onclick = openReview;
  $('#btn-quick').onclick = () => buildPreview(true);
  $('#btn-quick2').onclick = () => buildPreview(true);
  $('#filter-type').onchange = renderQueue;
  $('#sort').onchange = renderQueue;
  $('#chk-top').onchange = renderQueue;
  $('#chk-all').onchange = toggleAllVisible;
  $('#chk-file-fail').onchange = renderFileDetail;

  $('#queue').addEventListener('click', (e) => {
    const cb = e.target.closest('input[data-check]');
    if (cb) {
      e.stopPropagation();
      const id = +cb.dataset.check;
      setGapStatus(id, cb.checked ? 'adopted' : 'candidate');
      return;
    }
    const card = e.target.closest('.gap-card');
    if (card) { S.selectedId = +card.dataset.id; renderQueue(); renderDetail(); }
  });

  $('#btn-confirm').onclick = () => {
    const adopted = S.gaps.filter((g) => g.status === 'adopted').length;
    if (!adopted) { $('#modal-choice').hidden = false; return; }
    buildPreview(false);
  };
  $('#btn-choice-back').onclick = () => { $('#modal-choice').hidden = true; };
  $('#btn-choice-quick').onclick = () => { $('#modal-choice').hidden = true; buildPreview(true); };
  $('#btn-back').onclick = () => setStep(3);
  $('#chk-appendix').onchange = () => { if (S.preview) buildPreview(S.quick); };
  $('#btn-md').onclick = () => exportFile('md');
  $('#btn-docx').onclick = () => exportFile('docx');
  $('#btn-pdf').onclick = () => exportFile('pdf');
  $('#btn-complete').onclick = completeOrder;

  $('#btn-reject-cancel').onclick = () => { $('#modal-reject').hidden = true; };
  $('#btn-reject-ok').onclick = async () => {
    const reason = $('#reject-reason').value.trim();
    if (reason.length < 2) { toast('请填写驳回理由（至少 2 个字）', true); $('#reject-reason').focus(); return; }
    const id = S.rejecting;
    const ok = await setGapStatus(id, 'rejected', reason);
    if (ok) { $('#modal-reject').hidden = true; toast('已驳回，理由已记录'); }
  };

  $('#btn-settings').onclick = openSettings;
  $('#btn-set-cancel').onclick = () => { $('#modal-settings').hidden = true; };
  $('#btn-set-save').onclick = saveSettings;
  $('#btn-set-test').onclick = testSettings;

  $('#btn-history').onclick = openHistory;
  $('#btn-history-close').onclick = () => { $('#modal-history').hidden = true; };
  $('#btn-history-refresh').onclick = loadHistory;
  $('#btn-new').onclick = newOrder;

  $('#steps').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    const n = +b.dataset.step;
    if (n === 1) {
      if (S.order && S.order.state !== 'draft') { toast('分析已开始，不能返回建单；如需修改请「新建分析」', true); return; }
      setStep(1);
    } else if (n === 2) {
      if (!S.order || S.order.state === 'draft') { toast('请先开始分析', true); return; }
      renderAnalysis(); setStep(2); if (S.order.state === 'running') poll();
    } else if (n === 3) {
      openReview();
    } else if (n === 4) {
      if (S.preview) { renderPreview(); setStep(4); } else buildPreview(false);
    }
  });
}

async function init() {
  bind();
  themeHint();
  renderPapers();
  try { const s = await api('/api/settings'); updateModeBadge(s.llm); } catch (e) { /* 后端未启动 */ }
  try {
    const d = await api('/api/orders/latest');
    if (d.order) restore(d);
  } catch (e) { /* 首次使用 */ }
  setStep(1);
  if (S.order && S.order.state !== 'draft') setStep(2);
}

init();
