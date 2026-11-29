// 代码模式右侧的改动面板：这个对话改过的文件逐行增删、跑过的命令输出、全部撤销、提交。
// 数据全在核心（/api/sessions/{id}/changes），这里只画。进行中的一轮由 app.js 在每个工具结束时叫 schedulePanelRefresh。

const $ = (s, el = document) => el.querySelector(s);

let m = null; // { api, toast, esc, icon, confirmInline, session, isRunning, onData, onUndone, onClose }
let data = null;
let lastSessionId = null;
let tab = 'diff';
let timer = null;
let seq = 0;
const collapsed = new Set(); // 用户手动收起的文件
const termOpen = new Map(); // 终端命令展开/收起状态（key -> boolean）
const termFull = new Set(); // 超长终端输出用户手动点开「显示全部」
let termAutoScroll = false; // 仅在进行中命令实时输出或新命令到达时贴底，不在历史浏览时强行拽底
let procs = []; // 这个对话的后台程序（开发服务器）
let procTimer = null;
let procSeq = 0;
let wrapLines = true; // 默认开启自动换行，避免看代码改动/终端输出时反复横向拖动

const WRAP_KEY = 'vela-diff-wrap';
const TERM_HEAD_LINES = 15;
const TERM_TAIL_LINES = 40;
const TERM_COLLAPSE_AT = 60;
const ANSI_RE = /\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])/g;
const IC_EXPAND = '<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M15 4h5v5M9 20H4v-5M20 4l-6 6M4 20l6-6"/></svg>';
const IC_SHRINK = '<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 14h6v6M20 10h-6V4M14 10l6-6M10 14l-6 6"/></svg>';

function cleanTerm(s) {
  if (!s) return '';
  return String(s).replace(ANSI_RE, '').replace(/\r\n/g, '\n').replace(/[^\n]*\r/g, '');
}

async function copyText(text, btn) {
  let ok = false;
  if (window.vela?.copy) ok = await window.vela.copy(text);
  else if (navigator.clipboard?.writeText) ok = await navigator.clipboard.writeText(text).then(() => true, () => false);
  if (!ok) return m.toast('没复制上，选中内容按 Ctrl C 试试');
  if (!btn) return;
  const old = btn.innerHTML;
  const hasLabel = !!$('span', btn);
  btn.innerHTML = m.icon('check') + (hasLabel ? '<span>已复制</span>' : '');
  btn.classList.add('is-copied');
  clearTimeout(btn._cpTimer);
  btn._cpTimer = setTimeout(() => { btn.innerHTML = old; btn.classList.remove('is-copied'); }, 1200);
}

function syncWrap() {
  $('#changes').classList.toggle('pn-nowrap', !wrapLines);
  const b = $('#wrapToggle');
  if (!b) return;
  b.setAttribute('aria-pressed', String(wrapLines));
  b.title = wrapLines ? '已开启自动换行，点一下改回横向滚动' : '当前横向滚动，点一下开启自动换行';
  b.hidden = false;
}

function setWide(on) {
  const wide = !!on;
  $('#changes').classList.toggle('pn-wide', wide);
  const b = $('#wideToggle');
  if (!b) return;
  b.setAttribute('aria-pressed', String(wide));
  b.title = wide ? '恢复侧栏宽度' : '加宽改动面板';
  b.setAttribute('aria-label', wide ? '恢复侧栏宽度' : '加宽显示');
  b.innerHTML = wide ? IC_SHRINK : IC_EXPAND;
}

export function initPanel(deps) {
  m = deps;
  try { wrapLines = localStorage.getItem(WRAP_KEY) !== '0'; } catch { wrapLines = true; }
  syncWrap();
  setWide(false);
  $('#changes').addEventListener('click', onClick);
  $('#commitForm').addEventListener('submit', onCommit);
  $('#commitCancel').addEventListener('click', () => $('#commitDlg').close());
}

export function clearPanel() {
  data = null;
  lastSessionId = null;
  procs = [];
  running = null;
  collapsed.clear();
  termOpen.clear();
  termFull.clear();
  termAutoScroll = false;
  setWide(false);
  render();
}

export function schedulePanelRefresh(ms = 400) {
  clearTimeout(timer);
  timer = setTimeout(refreshPanel, ms);
}

export async function refreshPanel() {
  clearTimeout(timer);
  const s = m.session();
  if (!s || s.mode !== 'code') return clearPanel();
  if (s.id !== lastSessionId) {
    lastSessionId = s.id;
    collapsed.clear();
    termOpen.clear();
    termFull.clear();
    termAutoScroll = false;
  }
  const my = ++seq;
  try {
    const d = await m.api('GET', `/api/sessions/${s.id}/changes`);
    if (my !== seq || m.session()?.id !== s.id) return; // 切走了，这份已经过期
    data = d;
  } catch (e) { m.toast(e.message); }
  render();
  refreshProcs();
}

// 后台程序：看着「运行中」或者有程序在跑时每 3 秒刷一次（日志在长、程序可能自己退出）
export async function refreshProcs() {
  clearTimeout(procTimer);
  const s = m?.session();
  if (!s || s.mode !== 'code') { procs = []; paintProcCount(); return; }
  const my = ++procSeq;
  try {
    const list = await m.api('GET', `/api/sessions/${s.id}/processes?log=${tab === 'proc' ? 300 : 0}`);
    if (my !== procSeq || m.session()?.id !== s.id) return;
    procs = list;
  } catch { /* 核心忙或刚重启：下一轮再取 */ }
  paintProcCount();
  if (tab === 'proc') renderProcs($('#changesBody'));
  if (tab === 'proc' || procs.some((p) => p.running)) procTimer = setTimeout(refreshProcs, 3000);
}

function paintProcCount() {
  const live = procs.filter((p) => p.running);
  $('#procTabCount').textContent = live.length ? String(live.length) : '';
  m?.onProcs?.(live);
}

function renderProcs(body) {
  if (!procs.length) {
    body.innerHTML = '<div class="pn-empty">没有在后台运行的程序。让它「跑起来看看」时，开发服务器会出现在这里，可以在浏览器里打开。</div>';
    return;
  }
  const keepScroll = new Map([...body.querySelectorAll('[data-plog]')].map((el) => [el.dataset.plog, el.scrollHeight - el.scrollTop - el.clientHeight < 8]));
  body.innerHTML = procs.slice().reverse().map((p) => {
    const st = p.running ? '运行中' : p.stopped_by ? `已停止（${m.esc(p.stopped_by)}）` : `退出码 ${p.exit_code}`;
    const stCls = p.running ? 'pn-badge-add' : (!p.stopped_by && p.exit_code !== 0) ? 'pn-badge-del' : 'pn-badge-muted';
    const urls = p.running && p.urls.length ? `<div class="proc-urls">${p.urls.map((u) =>
      `<button class="btn btn-pri btn-sm" data-purl="${m.esc(u)}" title="${m.esc(u)}">${m.icon('globe')}<span>打开</span><span class="mono">${m.esc(u.replace(/^https?:\/\//, ''))}</span></button>`).join('')}</div>` : '';
    const logText = cleanTerm((p.log || []).join('\n')).trimEnd();
    return `<section class="proc-item">
      <div class="proc-head"><span class="${p.running ? 'dot-live' : 'dot-off'}"></span><span class="mono proc-cmd" title="${m.esc(p.command)}">${m.esc(p.command)}</span>
        <span class="pn-badge ${stCls}">${st}</span>${p.running ? `<button class="btn btn-sec btn-sm proc-stop" data-pstop="${m.esc(p.id)}">停止</button>` : ''}</div>
      ${urls}
      <pre class="term-out proc-log mono" data-plog="${m.esc(p.id)}">${m.esc(logText || '（还没有输出）')}</pre></section>`;
  }).join('');
  for (const el of body.querySelectorAll('[data-plog]')) if (keepScroll.get(el.dataset.plog) !== false) el.scrollTop = el.scrollHeight;
}

function termItems() {
  return [...(data?.terminal || []), ...(running ? [{ ...running, running: true }] : [])];
}

function isTermOpen(key, idx, total, item) {
  if (termOpen.has(key)) return termOpen.get(key);
  if (item.running) return true;
  if (total <= 3) return true;
  return idx >= total - 2; // 命令较多时默认展开最近两条，其余收起方便一览全貌
}

function render() {
  const busy = !!m?.isRunning?.();
  const n = data?.files.length || 0;
  const terms = termItems();
  $('#diffTabCount').textContent = n ? String(n) : '';
  $('#termTabCount').textContent = terms.length ? String(terms.length) : '';
  for (const b of document.querySelectorAll('#changes .pn-tab[data-tab]')) b.setAttribute('aria-pressed', String(b.dataset.tab === tab));
  syncWrap();
  const showDiffBar = tab === 'diff' && n > 0;
  const showTermBar = tab === 'term' && terms.length > 0;
  $('#changesBar').hidden = !showDiffBar && !showTermBar;
  if (showDiffBar) {
    const stat = (data.add || data.rem)
      ? `<span class="mono pn-sum-stat">${data.add ? `<span class="pn-add">+${data.add}</span>` : ''}${data.rem ? `<span class="pn-del">−${data.rem}</span>` : ''}</span>`
      : '';
    $('#diffSummary').innerHTML = `<span class="pn-sum-files">${n} 个文件</span>${stat}`;
    const allCollapsed = data.files.every((f) => collapsed.has(f.path));
    const tog = $('#toggleAllFiles');
    tog.hidden = n < 2;
    tog.textContent = allCollapsed ? '全部展开' : '全部收起';
  } else if (showTermBar) {
    const failed = terms.filter((t) => !t.running && !t.bg && t.code !== 0).length;
    const badges = [
      running ? '<span class="pn-badge pn-badge-add">运行中</span>' : '',
      failed ? `<span class="pn-badge pn-badge-del">${failed} 失败</span>` : '',
    ].join('');
    $('#diffSummary').innerHTML = `<span class="pn-sum-files">${terms.length} 条命令</span>${badges}`;
    const anyOpen = terms.some((t, i) => isTermOpen(t.running ? 'live' : String(i), i, terms.length, t));
    const tog = $('#toggleAllFiles');
    tog.hidden = terms.length < 1;
    tog.textContent = anyOpen ? '全部收起' : '全部展开';
  }
  $('#undoAllBtn').hidden = !showDiffBar;
  $('#undoAllBtn').disabled = busy || !data?.undoable;
  $('#undoAllBtn').title = busy ? '等这一轮做完' : (n && !data?.undoable ? '有一轮动的文件太多，没留副本，撤销不了' : '把本对话改动过的文件全部退回修改前');
  $('#commitBtn').hidden = !showDiffBar || !data?.git;
  $('#commitBtn').disabled = busy || !n;
  m?.onData?.(data);
  const body = $('#changesBody');
  if (tab === 'term') return renderTerm(body, terms);
  if (tab === 'proc') return renderProcs(body);
  if (!data) { body.innerHTML = ''; return; }
  const commit = data.last_commit ? `<div class="pn-note">上次提交 <span class="mono">${m.esc(data.last_commit.hash)}</span>，之后的改动在这里。</div>` : '';
  if (!n) {
    body.innerHTML = commit + `<div class="pn-empty">${data.last_commit ? '提交之后还没改过文件。' : '这个对话还没改过文件。改过的文件会在这里逐行列出。'}</div>`;
    return;
  }
  body.innerHTML = commit + data.files.map(fileHtml).join('');
}

const STATUS = { created: ['新建', 'pn-badge-add'], deleted: ['删除', 'pn-badge-del'] };

function fileHtml(f) {
  const open = !collapsed.has(f.path);
  const slash = Math.max(f.rel.lastIndexOf('/'), f.rel.lastIndexOf('\\'));
  const dir = slash >= 0 ? f.rel.slice(0, slash + 1) : '';
  const base = slash >= 0 ? f.rel.slice(slash + 1) : f.rel;
  const st = STATUS[f.status];
  const stat = (f.add || f.rem)
    ? `<span class="mono pn-count">${f.add ? `<span class="pn-add">+${f.add}</span>` : ''}${f.rem ? `<span class="pn-del">−${f.rem}</span>` : ''}</span>`
    : '';
  const head = `<button class="pn-file" data-file="${m.esc(f.path)}" aria-expanded="${open}">
      ${m.icon(open ? 'down' : 'right')}<span class="mono pn-name" title="${m.esc(f.path)}">${dir ? `<span class="pn-dir">${m.esc(dir)}</span>` : ''}<span class="pn-base">${m.esc(base)}</span></span>
      ${st ? `<span class="pn-badge ${st[1]}">${st[0]}</span>` : ''}
      ${stat}
    </button>`;
  // 只要其中一个文件的改动不要了：单个退回（之后被人改过的不动，同全部撤销）
  const busy = !!m?.isRunning?.();
  // 网页：「看效果」在应用里的浏览器窗格打开（删掉的没得看）
  const look = /\.html?$/i.test(f.path) && f.status !== 'deleted'
    ? `<button class="pn-undo1 pn-look" data-view="${m.esc(f.path)}" title="在应用里的浏览器打开">${m.icon('eye')}<span>看效果</span></button>` : '';
  const one = `<button class="pn-undo1 pn-undo-one" data-undo1="${m.esc(f.path)}" ${busy ? 'disabled' : ''} title="${f.status === 'created' ? '删掉这个新建的文件（挪进回收区）' : '把这个文件退回改之前'}">${m.icon('undo')}<span>撤销</span></button>`;
  const acts = `<div class="pn-file-acts">${look}${one}</div>`;
  const headRow = `<div class="pn-filehead">${head}${acts}</div>`;
  if (!open) return `<section class="pn-sec">${headRow}</section>`;
  if (f.note) return `<section class="pn-sec is-open">${headRow}<div class="pn-note">${m.esc(f.note)}</div></section>`;
  const hunks = f.hunks.map((h) => h.lines.map((l) => {
    const cls = l.t === '+' ? 'add' : l.t === '-' ? 'del' : '';
    const no = l.t === '-' ? l.o : l.n;
    return `<div class="ln ${cls}"><span class="no">${no ?? ''}</span><span class="sg">${l.t === ' ' ? '' : l.t === '-' ? '−' : '+'}</span><span class="tx">${m.esc(l.s)}</span></div>`;
  }).join('')).join('<div class="ln gap"><span class="no"></span><span class="sg"></span><span class="tx">⋯</span></div>');
  return `<section class="pn-sec is-open">${headRow}<div class="pn-diff mono">${hunks}</div></section>`;
}

// 提示符只写打开的那个文件夹名（子文件夹带上相对路径），完整路径在悬停提示里
function where(cwd) {
  const root = data?.folder || '';
  const name = root.split(/[\\/]/).filter(Boolean).pop() || cwd;
  if (!root || !cwd.startsWith(root)) return cwd;
  return name + cwd.slice(root.length);
}

function termCardHtml(t, idx, total) {
  const key = t.running ? 'live' : String(idx);
  const open = isTermOpen(key, idx, total, t);
  const failed = !t.running && !t.bg && t.code !== 0;
  const dotCls = t.running ? 'term-dot is-live' : t.bg ? 'term-dot is-bg' : failed ? 'term-dot is-fail' : 'term-dot is-ok';
  const badge = t.running ? '<span class="pn-badge pn-badge-add">运行中</span>'
    : t.bg ? `<span class="pn-badge pn-badge-muted">后台 ${m.esc(t.bg)}</span>`
    : t.code === 0 ? ''
    : t.code == null ? `<span class="pn-badge pn-badge-del">${m.esc(t.stopped || '已终止')}</span>`
    : `<span class="pn-badge pn-badge-del">退出码 ${t.code}</span>`;
  const rawCmd = String(t.cmd || '').trim();
  const cmdFirstLine = rawCmd.split('\n')[0];
  const cmdMulti = rawCmd.includes('\n') || rawCmd.length > 68;
  const elapsed = t.elapsed != null ? (t.running ? `${t.elapsed}s` : `${t.elapsed}s`) : '';
  const cleaned = cleanTerm(t.out || '').replace(/\n+$/, '');
  const lines = cleaned ? cleaned.split('\n') : [];
  const lineCount = lines.length;

  const head = `<div class="term-headrow">
    <button class="term-head" data-term="${key}" aria-expanded="${open}">
      ${m.icon(open ? 'down' : 'right')}
      <span class="${dotCls}" aria-hidden="true"></span>
      <span class="mono term-cmd-one" title="${m.esc(rawCmd)}">${m.esc(cmdFirstLine)}${rawCmd.includes('\n') ? ' ↵' : ''}</span>
      ${badge}
      <span class="mono term-meta">${elapsed}</span>
    </button>
    <div class="pn-file-acts">
      <button class="pn-undo1 term-copy" data-copy-cmd="${key}" title="复制命令">${m.icon('copy')}</button>
    </div>
  </div>`;

  if (!open) return `<section class="term-item${failed ? ' is-fail' : ''}">${head}</section>`;

  const loc = where(t.cwd || '');
  const cmdBlock = `<div class="term-cmdbar">
    <span class="mono term-cwd" title="${m.esc(t.cwd || '')}">${m.esc(loc)}</span>
    ${lineCount ? `<span class="mono term-lines">${lineCount} 行</span>` : ''}
    ${cleaned ? `<button class="pn-act-btn term-copy-out" data-copy-out="${key}" title="复制完整输出">${m.icon('copy')}<span>复制输出</span></button>` : ''}
  </div>${cmdMulti ? `<pre class="term-cmd-full mono"><span class="term-prompt">$ </span>${m.esc(rawCmd)}</pre>` : ''}`;

  let outBlock = '';
  if (!cleaned) {
    outBlock = `<div class="term-out-empty">${t.running ? '正在等待输出…' : '（命令没有输出）'}</div>`;
  } else if (!t.running && lineCount > TERM_COLLAPSE_AT && !termFull.has(key)) {
    const skipped = lineCount - TERM_HEAD_LINES - TERM_TAIL_LINES;
    const headPart = lines.slice(0, TERM_HEAD_LINES).join('\n');
    const tailPart = lines.slice(-TERM_TAIL_LINES).join('\n');
    outBlock = `<pre class="term-out mono">${m.esc(headPart)}</pre>`
      + `<button class="term-fold" data-term-full="${key}">已折叠中间 ${skipped} 行（共 ${lineCount} 行），点击展开全部</button>`
      + `<pre class="term-out mono">${m.esc(tailPart)}</pre>`;
  } else {
    outBlock = `<pre class="term-out mono">${m.esc(cleaned)}</pre>`;
  }

  return `<section class="term-item is-open${failed ? ' is-fail' : ''}">${head}<div class="term-body">${cmdBlock}${outBlock}</div></section>`;
}

function renderTerm(body, items = termItems()) {
  if (!items.length) { body.innerHTML = '<div class="pn-empty">这个对话还没运行过命令。</div>'; return; }
  const wasNearBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 60;
  const prevTop = body.scrollTop;
  body.innerHTML = items.map((t, i) => termCardHtml(t, i, items.length)).join('');
  if (termAutoScroll && wasNearBottom) body.scrollTop = body.scrollHeight;
  else body.scrollTop = prevTop;
  termAutoScroll = false;
}

// 进行中的一轮：命令一跑完就进终端，不等整轮结束
// 正在跑的那条命令（每秒随 tool_output 刷新），画在终端列表最后；跑完由 panelLiveTerm 接上正式那条
let running = null;
export function panelRunningTerm(term) {
  if (!term && !running) return;
  running = term;
  if (tab === 'term') { termAutoScroll = true; render(); }
}

export function panelLiveTerm(term) {
  if (!data) data = { files: [], add: 0, rem: 0, terminal: [] };
  data.terminal = [...(data.terminal || []), term];
  if (tab === 'term') { termAutoScroll = true; render(); }
  else $('#termTabCount').textContent = String(data.terminal.length);
}

// 回复下面「看改动」：面板本来就开着、显示的是整个对话的改动，光切过去等于没反应。
// 所以展开这一轮动过的文件、滚到第一个、闪一下；一个都不在面板里（提交过 / 又改回去了）就说出来
export async function focusFiles(paths) {
  tab = 'diff';
  const want = new Set(paths);
  for (const p of want) collapsed.delete(p);
  // 打开面板时已经发出一次刷新，它回来会整块重画、冲掉闪烁：这里再取一次，那次按序号作废，定位在最新数据上做
  await refreshPanel();
  let hit = false;
  const secs = [...document.querySelectorAll('#changesBody .pn-sec')].filter((sec) => want.has($('[data-file]', sec)?.dataset.file));
  for (const sec of secs) {
    hit = true;
    sec.classList.remove('pn-flash');
    void sec.offsetWidth; // 连点两次也要重新闪
    sec.classList.add('pn-flash');
  }
  if (secs[0]) secs[0].scrollIntoView({ block: 'start', behavior: 'smooth' });
  if (!hit) m.toast(data?.last_commit ? '这一轮的改动已经提交了，面板里只列提交之后的' : '这一轮改的文件现在和改之前一样了，面板里没有它们');
}

export function showTab(t) {
  const changed = t !== tab;
  tab = t;
  if (changed) {
    $('#changesBody').scrollTop = 0;
    if (t === 'term' && running) termAutoScroll = true;
  }
  render();
  if (t === 'proc') refreshProcs();
}

async function onClick(e) {
  const tb = e.target.closest('.pn-tab[data-tab]');
  if (tb) return showTab(tb.dataset.tab);
  const u1 = e.target.closest('[data-undo1]');
  if (u1) return undoOne(u1.dataset.undo1);
  const vw = e.target.closest('[data-view]');
  if (vw) return m.viewFile(vw.dataset.view);
  const fb = e.target.closest('[data-file]');
  if (fb) {
    const p = fb.dataset.file;
    if (collapsed.has(p)) collapsed.delete(p); else collapsed.add(p);
    return render();
  }
  const tm = e.target.closest('[data-term]');
  if (tm) {
    const k = tm.dataset.term;
    const terms = termItems();
    const idx = k === 'live' ? terms.length - 1 : Number(k);
    const item = terms[idx];
    if (!item) return;
    termOpen.set(k, !isTermOpen(k, idx, terms.length, item));
    return render();
  }
  const tf = e.target.closest('[data-term-full]');
  if (tf) {
    termFull.add(tf.dataset.termFull);
    return render();
  }
  const cc = e.target.closest('[data-copy-cmd]');
  if (cc) {
    const k = cc.dataset.copyCmd;
    const terms = termItems();
    const item = k === 'live' ? terms[terms.length - 1] : terms[Number(k)];
    if (item) copyText(String(item.cmd || ''), cc);
    return;
  }
  const co = e.target.closest('[data-copy-out]');
  if (co) {
    const k = co.dataset.copyOut;
    const terms = termItems();
    const item = k === 'live' ? terms[terms.length - 1] : terms[Number(k)];
    if (item) copyText(cleanTerm(item.out || ''), co);
    return;
  }
  const pu = e.target.closest('[data-purl]');
  // 在应用右边的浏览器窗格里打开；窗格上有「用系统浏览器打开」。老外壳没有 pane.open 时退回系统浏览器
  if (pu) return window.vela?.pane?.open ? window.vela.pane.open(pu.dataset.purl) : window.open(pu.dataset.purl);
  const ps = e.target.closest('[data-pstop]');
  if (ps) {
    ps.disabled = true;
    try { await m.api('POST', `/api/processes/${ps.dataset.pstop}/stop`); } catch (err) { m.toast(err.message); }
    return refreshProcs();
  }
  if (e.target.closest('#wrapToggle')) {
    wrapLines = !wrapLines;
    try { localStorage.setItem(WRAP_KEY, wrapLines ? '1' : '0'); } catch { /* 记不住就每次默认 */ }
    return syncWrap();
  }
  if (e.target.closest('#wideToggle')) return setWide(!$('#changes').classList.contains('pn-wide'));
  if (e.target.closest('#toggleAllFiles')) {
    if (tab === 'term') {
      const terms = termItems();
      if (!terms.length) return;
      const anyOpen = terms.some((t, i) => isTermOpen(t.running ? 'live' : String(i), i, terms.length, t));
      for (let i = 0; i < terms.length; i++) termOpen.set(terms[i].running ? 'live' : String(i), !anyOpen);
      return render();
    }
    if (!data?.files?.length) return;
    const allCollapsed = data.files.every((f) => collapsed.has(f.path));
    if (allCollapsed) collapsed.clear();
    else for (const f of data.files) collapsed.add(f.path);
    return render();
  }
  if (e.target.closest('#undoAllBtn')) return undoAll();
  if (e.target.closest('#commitBtn')) return openCommit();
  if (e.target.closest('#closePanel')) { setWide(false); return m.onClose?.(); }
}

async function undoAll() {
  const s = m.session();
  if (!s || !data?.files.length) return;
  if (!m.confirmInline(`把这个对话改过的 ${data.files.length} 个文件全部退回改之前的样子？之后又被别人改过的文件不会动。`)) return;
  try {
    const r = await m.api('POST', `/api/sessions/${s.id}/undo-all`);
    const parts = [];
    if (r.restored?.length) parts.push(`退回了 ${r.restored.length} 个文件`);
    if (r.moved_back?.length) parts.push(`${r.moved_back.length} 个文件挪回了原位置`);
    if (r.removed?.length) parts.push(`新建的 ${r.removed.length} 个挪进了回收区`);
    if (r.skipped?.length) parts.push(`${r.skipped.length} 个没动（${r.skipped[0].reason}）`);
    m.toast(parts.length ? `已撤销：${parts.join('，')}` : '没有需要撤销的');
    await m.onUndone?.();
  } catch (err) { m.toast(err.message); }
  refreshPanel();
}

async function undoOne(path) {
  const s = m.session();
  if (!s) return;
  const name = path.split(/[\\/]/).pop();
  if (!m.confirmInline(`把「${name}」退回改之前的样子？其余文件不动。`)) return;
  try {
    const r = await m.api('POST', `/api/sessions/${s.id}/undo-file`, { path });
    m.toast(r.removed ? `已删掉新建的「${name}」（在回收区里）` : `已把「${name}」退回改之前`);
    await m.onUndone?.();
  } catch (err) { m.toast(err.message); }
  refreshPanel();
}

function openCommit() {
  const s = m.session();
  if (!s) return;
  const f = $('#commitForm');
  // 先放标题，同时让模型按改动写一句；人还没动过输入框才换上
  const title = (s.title || '').replace(/…$/, '');
  f.message.value = title;
  f.message.placeholder = '正在根据改动写提交说明…';
  m.api('POST', `/api/sessions/${s.id}/commit-message`).then((r) => {
    if ($('#commitDlg').open && f.message.value === title && r.message) { f.message.value = r.message; f.message.select(); }
  }).catch(() => { /* 用标题就行 */ });
  $('#commitMsg').textContent = `提交这个对话改过的 ${data.files.length} 个文件到「${data.git.branch || '当前分支'}」。你自己改过、没让它动的文件不会带上。`;
  $('#commitDlg').showModal();
  f.message.select();
}

async function onCommit(e) {
  e.preventDefault();
  const s = m.session();
  const msg = $('#commitForm').message.value.trim();
  if (!msg) return;
  $('#commitSubmit').disabled = true;
  try {
    const r = await m.api('POST', `/api/sessions/${s.id}/commit`, { message: msg });
    $('#commitDlg').close();
    m.toast(`已提交 ${r.hash}（${r.files} 个文件）`);
    s.meta = { ...(s.meta || {}), commit: { hash: r.hash } };
    refreshPanel();
  } catch (err) { $('#commitMsg').textContent = err.message; }
  $('#commitSubmit').disabled = false;
}
