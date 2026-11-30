// 界面。所有状态都在核心里，这里只画：对话列表、一轮一轮的回复、确认卡、文件卡、状态条。
// 两种模式：聊天（默认，给所有业务人员，文件拖进来就是上下文）和代码（先打开一个文件夹，对话归在文件夹下，
// 右侧改动面板在 code-panel.js）。文案规则：结论在前带数字、说对象不说工具名、按钮写后果。

import { marked } from './vendor/marked.esm.js';
import DOMPurify from './vendor/purify.es.mjs';
import { initMemoryPage, openMemory, closeMemory, isMemoryOpen, currentMemoryPage } from './memory-page.js';
import { initSettingsPage, openSettingsPage, closeSettingsPage, isSettingsOpen } from './settings-page.js';
import { initExplorePicker } from './explore-picker.js';
import { initModelPicker, refreshModelPicker } from './model-picker.js';
import { initPersonaPicker } from './persona-picker.js';
import { initThinkPicker } from './think-picker.js';
import { initPermPicker, renderPerm } from './perm-picker.js';
import { initMsgNav } from './msg-nav.js';
import { initResizers } from './resizers.js';
import { closePane, initWebPane, openFilePreview, paneAskDone, paneIsOpen } from './web-pane.js';
import { clearPanel, focusFiles, initPanel, panelLiveTerm, panelRunningTerm, refreshPanel, refreshProcs, schedulePanelRefresh, showTab } from './code-panel.js';
import { initSessionMenu, openSessionMenu, openGroupPicker, closeSessionMenu } from './session-menu.js';

const $ = (s, el = document) => el.querySelector(s);
const vela = window.vela;

const IC = {
  folder: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  file: '<path d="M7 3h7l5 5v13H7z"/><path d="M14 3v5h5M10 13h6M10 17h6"/>',
  x: '<path d="M7 7l10 10M17 7L7 17"/>',
  left: '<path d="M15 6l-6 6 6 6"/>',
  right: '<path d="M9 6l6 6-6 6"/>',
  down: '<path d="M6 9l6 6 6-6"/>',
  undo: '<path d="M9 14L4 9l5-5"/><path d="M4 9h10a6 6 0 0 1 0 12h-3"/>',
  trash: '<path d="M5 7h14M10 7V5h4v2M7 7l1 12h8l1-12"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  edit: '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M14 6l4 4"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V5a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h3"/>',
  redo: '<path d="M20 12a8 8 0 1 1-2.3-5.7"/><path d="M20 4v5h-5"/>',
  check: '<path d="M5 12l5 5 9-10"/>',
  clock: '<circle cx="12" cy="12" r="8"/><path d="M12 8v4l3 2"/>',
  play: '<path d="M8 5v14l11-7z"/>',
  eye: '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
  pause: '<path d="M9 5v14M15 5v14"/>',
  spark: '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/>',
  list: '<path d="M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01"/>',
  table: '<rect x="4" y="5" width="16" height="14" rx="2"/><path d="M4 10h16M10 10v9"/>',
  globe: '<circle cx="12" cy="12" r="8"/><path d="M4 12h16M12 4c2.5 2.5 2.5 13.5 0 16M12 4c-2.5 2.5-2.5 13.5 0 16"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2.2M12 19.3v2.2M4.9 4.9l1.6 1.6M17.5 17.5l1.6 1.6M2.5 12h2.2M19.3 12h2.2M4.9 19.1l1.6-1.6M17.5 6.5l1.6-1.6"/>',
  moon: '<path d="M20.5 14.5A8.5 8.5 0 0 1 9.5 3.5a8.5 8.5 0 1 0 11 11z"/>',
  diff: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9.5 13h5M12 10.5v5M9.5 17.5h5"/>',
  pin: '<path d="M12 17v5M9 4h6l-1 5 3 3v2H7v-2l3-3-1-5z"/>',
  archive: '<rect x="3" y="4" width="18" height="4" rx="1"/><path d="M5 8v10a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8M10 12h4"/>',
  unarchive: '<rect x="3" y="4" width="18" height="4" rx="1"/><path d="M5 8v10a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8M12 16v-5M9.5 13.5L12 11l2.5 2.5"/>',
  more: '<circle cx="5" cy="12" r="1.4" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none"/><circle cx="19" cy="12" r="1.4" fill="currentColor" stroke="none"/>',
  checkSq: '<rect x="4" y="4" width="16" height="16" rx="3"/><path d="M8.5 12l2.5 2.5L16 9.5"/>',
  code: '<path d="M8.5 8l-4 4 4 4M15.5 8l4 4-4 4M13.5 6l-3 12"/>',
  grid: '<rect x="4" y="4" width="6.5" height="6.5" rx="1.6"/><rect x="13.5" y="4" width="6.5" height="6.5" rx="1.6"/><rect x="4" y="13.5" width="6.5" height="6.5" rx="1.6"/><rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.6"/>',
  chat: '<path d="M20 11.5c0 4-3.6 7-8 7-1.2 0-2.3-.2-3.3-.7L4.5 19l1.2-3.4A6.7 6.7 0 0 1 4 11.5c0-4 3.6-7 8-7s8 3 8 7z"/>',
  incog: '<path d="M3 10h18M5 10l2-5h10l2 5"/><circle cx="8.5" cy="16" r="2.5"/><circle cx="15.5" cy="16" r="2.5"/><path d="M11 16h2"/>',
  star: '<path d="M12 3.5l2.6 5.3 5.9.9-4.3 4.1 1 5.9L12 16.9 6.8 19.7l1-5.9-4.3-4.1 5.9-.9z"/>',
};
const icon = (name, cls = 'ic') => `<svg class="${cls}" viewBox="0 0 24 24" aria-hidden="true">${IC[name]}</svg>`;
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const md = (s) => DOMPurify.sanitize(marked.parse(String(s || ''), { breaks: true }), { FORBID_TAGS: ['style', 'form', 'iframe'] });

// 对话里的文件名点一下就看：能应用内预览的在右侧窗格打开（核心给一个本机地址，见 page_server.py），
// 预览不了的（Word / Excel / PPT / 压缩包 / 音视频等）在文件夹中显示，避免误启动重型软件或锁住文件；
// 底部结果文件卡保留明确的「打开 / 预览」和「在文件夹中显示」按钮。
const PREVIEWABLE = /\.(html?|pdf|png|jpe?g|gif|bmp|webp|svg|ico|md|markdown|csv|tsv|txt|log|json|jsonl|xml|ya?ml|toml|ini|conf|cfg|py|mjs|cjs|jsx?|tsx?|css|scss|less|sql|sh|bash|zsh|bat|ps1|java|go|rs|c|h|cpp|hpp|cs|php|rb|swift|kt|vue|svelte|diff|patch)$/i;
const REVEALABLE_EXT = /\.(docx?|xlsx|xlsm|xls|pptx?|wps|et|dps|ofd|rtf|odt|ods|odp|zip|rar|7z|tar|gz|tgz|bz2|xz|mp4|mov|avi|mkv|webm|mp3|wav|m4a|flac|aac|dmg|exe|msi|apk|ipa|db|sqlite3?|parquet|epub|psd|ai|sketch|fig)$/i;
const OPENABLE_EXT = /\.(docx?|xlsx|xlsm|xls|csv|tsv|pptx?|pdf|txt|md|markdown|log|png|jpe?g|gif|bmp|webp|svg|ico|wps|et|dps|ofd|html?|json|xml|ya?ml|toml|ini|conf|cfg|rtf|odt|ods|odp)$/i;
const NOT_FILE_CODE = /^(console|logger|logging)\.log$/i;

function isClickableFile(v, { allowSpace = false } = {}) {
  if (!v || /[<>"|*?]/.test(v) || (!allowSpace && /\s/.test(v)) || /^[a-z][a-z0-9+.-]*:\/\//i.test(v)) return false;
  if (NOT_FILE_CODE.test(v)) return false;
  if (!PREVIEWABLE.test(v) && !REVEALABLE_EXT.test(v)) return false;
  if (!/[\\/]/.test(v) && /\.[ch]$/i.test(v)) {
    const stem = v.slice(0, v.lastIndexOf('.'));
    if (stem.length < 2) return false;
  }
  return true;
}

const viewTitle = (p) => (PREVIEWABLE.test(p) ? '在应用内预览' : '在文件夹中显示');

function collectPathHints(el) {
  if (!el) return [];
  const out = [];
  const seen = new Set();
  const add = (h) => {
    if (!h || seen.has(h) || out.length >= 20) return;
    seen.add(h);
    out.push(h);
  };
  for (const scope of [el.closest('tr'), el.closest('li, p'), el.closest('.md')]) {
    if (!scope) continue;
    for (const c of scope.querySelectorAll('code')) {
      if (c === el || c.closest('pre')) continue;
      const v = c.textContent.trim();
      if (!v || /[\s<>"|*?]/.test(v) || /^[a-z][a-z0-9+.-]*:\/\//i.test(v)) continue;
      const slash = Math.max(v.lastIndexOf('/'), v.lastIndexOf('\\'));
      if (slash < 0) continue;
      const lastSeg = v.slice(slash + 1);
      if (slash === v.length - 1) add(v);
      else if (lastSeg.includes('.')) add(v.slice(0, slash + 1));
      else { add(v); add(v.slice(0, slash + 1)); }
      if (out.length >= 20) return out;
    }
  }
  return out;
}

async function viewFile(p, opt = {}) {
  const { base = folderOf(state.current), preferOpen = false, hints = [] } = typeof opt === 'string' ? { base: opt } : (opt || {});
  let r;
  try {
    r = await api('POST', '/api/resolve-file', { path: p, base, session_id: state.current?.id || '', hints });
  } catch (e) {
    toast(e.message);
    return;
  }
  if (r.previewable && r.url) {
    openFilePreview(r.url, r.path, { canOpenExternal: OPENABLE_EXT.test(r.path) });
    return;
  }
  if (preferOpen && OPENABLE_EXT.test(r.path)) {
    const err = await vela?.openPath?.(r.path);
    if (err) toast(`打不开：${err}`);
    return;
  }
  const ok = await vela?.showInFolder?.(r.path);
  if (ok === false) toast('找不到这个文件，可能已经挪走或删掉了');
}
// 回复里写的文件路径（`prototype/登录.html`、`汇总.xlsx`、[登录页](prototype/登录.html)）变成能点的
function mdView(s, sources) {
  const t = document.createElement('template');
  t.innerHTML = md(s);
  if (sources?.length) citeMarks(t.content, sources);
  for (const c of t.content.querySelectorAll('code')) {
    const v = c.textContent.trim();
    if (c.closest('pre') || !isClickableFile(v)) continue;
    c.classList.add('flink');
    c.dataset.view = v;
    c.title = viewTitle(v);
  }
  for (const a of t.content.querySelectorAll('a[href]')) {
    const h = (a.getAttribute('href') || '').split(/[?#]/)[0];
    if (!h || /^[a-z][a-z0-9+.-]*:/i.test(h)) continue;
    let decoded = h;
    try { decoded = decodeURI(h); } catch { decoded = h; }
    if (!isClickableFile(decoded, { allowSpace: true })) continue;
    a.dataset.view = decoded;
    a.title = viewTitle(decoded);
  }
  for (const pre of t.content.querySelectorAll('pre')) {
    if (pre.parentElement?.classList.contains('code-block')) continue;
    const code = pre.querySelector('code');
    const langMatch = code?.className.match(/language-([a-z0-9_+#.-]+)/i);
    const lang = langMatch ? langMatch[1] : '';
    const box = document.createElement('div');
    box.className = 'code-block';
    const bar = document.createElement('div');
    bar.className = 'code-bar';
    bar.innerHTML = `<span class="code-lang">${esc(lang)}</span><button type="button" class="code-copy" data-copy-code>${icon('copy')}<span>复制</span></button>`;
    pre.replaceWith(box);
    box.append(bar, pre);
  }
  for (const tb of t.content.querySelectorAll('table')) {
    if (tb.parentElement?.classList.contains('md-table-wrap')) continue;
    const wrap = document.createElement('div');
    wrap.className = 'md-table-wrap';
    tb.replaceWith(wrap);
    wrap.append(tb);
  }
  return t.innerHTML;
}

// 回复里的来源标注（[1]、[1][2]、[1, 2]、【1】、[来源 1]，同核心 web_read.CITE_RE）变成能点的小编号，点一下在应用里的
// 浏览器打开那一页。只认核心给的来源表里有的编号（模型写了个没有的就原样留着），代码块和链接里的不动
const CITE_RE = /[\[【](?:来源\s*)?(\d{1,3}(?:\s*[,，、]\s*\d{1,3})*)[\]】](?!\()/g;
function citeMarks(root, sources) {
  const byN = new Map(sources.map((x) => [x.n, x]));
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes = [];
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (!n.parentElement?.closest('code, pre, a') && /[\[【]/.test(n.nodeValue)) nodes.push(n);
  }
  for (const node of nodes) {
    const text = node.nodeValue;
    const frag = document.createDocumentFragment();
    let last = 0;
    let hit = false;
    for (const m of text.matchAll(CITE_RE)) {
      const nums = m[1].split(/[^\d]+/).map(Number);
      if (!nums.every((n) => byN.has(n))) continue;
      hit = true;
      frag.append(text.slice(last, m.index));
      for (const n of nums) {
        const src = byN.get(n);
        const b = document.createElement('button');
        b.className = 'cite';
        b.dataset.src = src.url;
        b.title = `${src.title || src.host}\n${src.url}`;
        b.textContent = n;
        frag.append(b);
      }
      last = m.index + m[0].length;
    }
    if (!hit) continue;
    frag.append(text.slice(last));
    node.replaceWith(frag);
  }
}

// 回复下面的来源：正文里标到的排在「来源」后面；读过但没标到的收在「还看过 N 个网页」里（没有一处标注时直接列出来，
// 叫「查过的网页」——那时候说不准哪句话出自哪一页，不冒充来源）
function sourcesRow(sources) {
  const wrap = document.createElement('div');
  wrap.className = 'sources';
  if (!sources?.length) { wrap.hidden = true; return wrap; }
  const chip = (x) => `<button class="src" data-src="${esc(x.url)}" title="${esc(x.url)}"><span class="src-n">${x.n}</span><span class="src-t">${esc(x.title || x.host)}</span><span class="src-h">${esc(x.host)}</span></button>`;
  const cited = sources.filter((x) => x.cited);
  const rest = sources.filter((x) => !x.cited);
  if (cited.length) wrap.innerHTML = `<div class="src-row"><span class="src-lbl">来源</span>${cited.map(chip).join('')}</div>`
    + (rest.length ? `<details class="src-more"><summary>还看过 ${rest.length} 个网页</summary><div class="src-row">${rest.map(chip).join('')}</div></details>` : '');
  else wrap.innerHTML = `<div class="src-row"><span class="src-lbl">查过的网页</span>${rest.map(chip).join('')}</div>`;
  return wrap;
}
function openWeb(url) {
  if (!/^https?:/i.test(url)) return;
  if (window.vela?.pane?.open) window.vela.pane.open(url); else window.open(url);
}

const STARTERS = [
  { ic: 'file', t: '整理文档', p: '帮我整理这份文档，提炼要点并输出成 Word：' },
  { ic: 'table', t: '汇总表格', p: '帮我把这几份表格合并汇总，去重并统计：' },
  { ic: 'globe', t: '上网查资料', p: '帮我查一下 ' },
  { ic: 'clock', t: '设例行任务', p: '帮我设一个例行任务：每个工作日 ' },
];
const TALK_STARTERS = [
  { t: '聊聊一个新想法', p: '我最近有个想法，想找你一起聊聊看靠不靠谱：' },
  { t: '用大白话讲讲', p: '用通俗易懂的例子给我讲讲 ' },
  { t: '帮我拿个主意', p: '我现在在纠结一件事，帮我客观分析一下利弊：' },
  { t: '把这段话改顺口', p: '帮我把下面这段话润色得更自然顺口一些：\n' },
];

// ---------- 与核心通信 ----------
let core = await vela.coreInfo();
vela.on('core:down', () => toast('助手核心意外停了，正在重新启动…'));
vela.on('core:up', (info) => { core = info; toast('已恢复'); refreshSessions(); });

class ApiError extends Error {
  constructor(status, msg) { super(msg); this.status = status; }
}

async function api(method, path, body) {
  let r;
  try {
    r = await fetch(core.base + path, {
      method, headers: { 'content-type': 'application/json', 'x-vela-token': core.token },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, '连不上助手核心，稍等几秒再试。');
  }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new ApiError(r.status, typeof data.detail === 'string' ? data.detail : '出了点问题');
  return data;
}

async function* sse(path, signal) {
  const r = await fetch(core.base + path, { headers: { 'x-vela-token': core.token }, signal });
  if (!r.ok) throw new ApiError(r.status, '这一轮已经结束了');
  const reader = r.body.getReader();
  const dec = new TextDecoder();
  let buf = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf('\n\n')) >= 0) {
      const chunk = buf.slice(0, i);
      buf = buf.slice(i + 2);
      const line = chunk.split('\n').find((l) => l.startsWith('data: '));
      if (line) yield JSON.parse(line.slice(6));
    }
  }
}

// ---------- 状态 ----------
const MODE_KEY = 'vela-mode';
const VALID_MODES = new Set(['talk', 'chat', 'code']);
const state = {
  mode: (() => {
    try {
      const m = localStorage.getItem(MODE_KEY);
      return VALID_MODES.has(m) ? m : 'chat';
    } catch { return 'chat'; }
  })(),
  talkWeb: false, // 对话模式：是否开启联网搜索（prefs.talk_web）
  draftIncognito: false, // 对话模式：准备开启无痕临时对话（还没发第一句）
  draftFolder: '', // 代码模式：选了文件夹、还没发第一句
  draftRepoList: [], // 代码模式：选的文件夹里有多个仓库时的清单（[{name, path}]），一个仓库或没有时为空
  draftRepos: [], // 还没有对话时勾的「这次要改」的仓库名
  panelOpen: window.innerWidth > 1180,
  sessions: [],
  groups: [], // 通用模式的单层会话分组：[{ id, name, count, created_at, updated_at }]
  draftGroupId: '', // 在某个分组里点「+」准备开新对话，还没发第一句
  collapsedGroups: (() => {
    try { return new Set(JSON.parse(localStorage.getItem('vela-collapsed-groups') || '[]')); } catch { return new Set(); }
  })(),
  archivedView: false, // 侧栏当前是否在看「已归档」列表
  archivedCount: 0, // 当前模式下已归档的对话数量
  sessionTotal: 0, // 当前视图（活跃 / 已归档）的总会话数，用于分页加载
  sessionHasMore: false,
  sessionLoadingMore: false,
  batch: false, // 侧栏是否处于批量管理模式
  selected: new Set(), // 批量管理选中的对话 id
  batchConfirmDel: false, // 批量删除二次确认状态
  current: null, // { id, title, scope, turns }
  live: null, // { turnId, view, abort, startedAt, step }
  draftScope: { folders: [], files: [] }, // 还没有对话时先放这里，发第一句时一起建
  pasted: [], // 输入框里粘贴的图片（data URL），随下一句一起发，发出去就清掉
  search: '',
  folders: [], // 代码模式打开过的文件夹（核心里存着，不随对话删光而消失）：[{path, name, writable, used_at, exists}]
  skills: [], // 下载进 agent/ 目录的技能（GET /api/skills）
};

// ---------- 小工具 ----------
let toastTimer;
function toast(msg, opt = 3200) {
  const { ms = 3200, actionText = '', onAction = null } = typeof opt === 'number' ? { ms: opt } : (opt || {});
  const el = $('#toast');
  el.innerHTML = '';
  el.classList.toggle('has-act', !!actionText);
  const span = document.createElement('span');
  span.textContent = msg;
  el.append(span);
  if (actionText && onAction) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'toast-act';
    btn.textContent = actionText;
    btn.addEventListener('click', () => {
      clearTimeout(toastTimer);
      el.hidden = true;
      onAction();
    });
    el.append(btn);
  }
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, ms);
}
const baseName = (p) => String(p).split(/[\\/]/).filter(Boolean).pop() || p;
function fmtClock(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}
const fmtSecs = (n) => (n < 60 ? `${n} 秒` : `${Math.floor(n / 60)} 分 ${n % 60} 秒`);
// 跑着的命令输出里最后一行有字的（进度条用 \r 刷新的取最后一段）
const lastLine = (out) => (String(out || '').split(/\r?\n/).map((l) => l.split('\r').pop().trim()).filter(Boolean).pop() || '');
const ongoing = (label) => String(label || '')
  .replace(/^运行 /, '正在运行 ').replace(/^搜了/, '正在搜')
  .replace(/^整理了/, '正在整理').replace(/^记住了：/, '正在记：').replace(/^忘掉了：/, '正在删掉：').replace(/^翻了/, '正在翻').replace(/^查了/, '正在查')
  .replace(/^分段读了/, '正在分段读').replace(/^在 (.+) 里搜了/, '正在 $1 里搜')
  .replace(/^读了/, '正在读').replace(/^改了/, '正在改').replace(/^写入/, '正在写入')
  .replace(/^看了/, '正在看').replace(/^运行了/, '正在运行').replace(/^问了你/, '正在问你')
  .replace(/^打开了/, '正在打开').replace(/^点了/, '正在点').replace(/^填了/, '正在填').replace(/^选了/, '正在选')
  .replace(/^设了/, '正在设').replace(/^停掉了/, '正在停掉')
  .replace(/^派了/, '正在派').replace(/^按了/, '正在按').replace(/^给网页截了图/, '正在给网页截图').replace(/^后退了/, '正在后退');

// ---------- 侧栏 ----------
function saveCollapsedGroups() {
  try { localStorage.setItem('vela-collapsed-groups', JSON.stringify([...state.collapsedGroups])); } catch { /* 忽略 */ }
}

const SESSION_PAGE_SIZE = 100;
let refreshSeq = 0;

async function refreshSessions() {
  const seq = ++refreshSeq;
  try {
    const q = state.search.trim();
    const arch = state.archivedView ? 'only' : (q ? 'all' : 'active');
    const limit = q ? 80 : (isCode() ? 200 : SESSION_PAGE_SIZE);
    const [sessions, counts, folders, groups] = await Promise.all([
      api('GET', `/api/sessions?mode=${state.mode}&archived=${arch}&limit=${limit}&offset=0${q ? `&q=${encodeURIComponent(q)}` : ''}`),
      api('GET', `/api/sessions/counts?mode=${state.mode}`),
      state.mode === 'code' ? api('GET', '/api/folders') : Promise.resolve(state.folders),
      state.mode === 'chat' ? api('GET', '/api/session-groups') : Promise.resolve([]),
    ]);
    if (seq !== refreshSeq) return;
    state.sessions = sessions;
    state.archivedCount = counts.archived || 0;
    state.sessionTotal = state.archivedView ? (counts.archived || 0) : (counts.active || 0);
    state.sessionHasMore = !q && !isCode() && sessions.length >= limit && sessions.length < state.sessionTotal;
    state.sessionLoadingMore = false;
    state.folders = folders;
    state.groups = groups;
    if (state.draftGroupId && !groups.some((g) => g.id === state.draftGroupId)) {
      state.draftGroupId = '';
      renderDraftGroup();
    }
    // 在已归档视图里把最后一条也恢复 / 删掉后，自动回到对话列表
    if (state.archivedView && state.archivedCount === 0 && !q) {
      state.archivedView = false;
      exitBatch(false);
      return refreshSessions();
    }
    if (state.batch) {
      const selectable = new Set(sessions.filter((s) => !s.running).map((s) => s.id));
      for (const id of [...state.selected]) if (!selectable.has(id)) state.selected.delete(id);
      state.batchConfirmDel = false;
    }
  } catch (e) { return toast(e.message); }
  renderSidebar();
  renderArchiveBar();
  renderDraftGroup();
  if (state.mode === 'code' && !state.current && !state.draftFolder) renderRecentFolders();
  syncRoutines();
}

// ---------- 例行任务：告诉外壳有几个开着、侧栏顶上问错过的那次补不补、第一次设好时问开机自启 ----------
let routinesSeq = 0;
async function syncRoutines() {
  const my = ++routinesSeq;
  let rs;
  try { rs = await api('GET', '/api/routines'); } catch { return; }
  if (my !== routinesSeq) return; // 期间又刷新过一次，以后来的为准
  const on = rs.filter((r) => r.enabled);
  const soonest = on.filter((r) => r.next_at).sort((a, b) => a.next_at - b.next_at)[0];
  vela.routines?.({ count: on.length, next: soonest ? `${soonest.next_text} ${soonest.title}` : '' });
  const row = $('#openRoutines');
  $('.side-row-n', row).textContent = rs.length || ''; // 一个都没有也常驻：点进去是空页，告诉人怎么在对话里设
  row.title = on.length < rs.length ? `${on.length} 个开着，${rs.length - on.length} 个暂停了` : '';
  renderMissed(rs.filter((r) => r.missed_at));
  if (on.length) maybeAskLogin();
}

function renderMissed(rs) {
  $('#rtMissed').innerHTML = rs.map((r) => `<div class="rt-missed" data-rid="${r.id}">
      <div class="rt-missed-t">${icon('clock')}<span>「${esc(r.title)}」${r.pending?.length
        ? `有 ${r.pending.length} 份新文件还没做：${r.pending.slice(0, 2).map((n) => `《${esc(n)}》`).join('')}${r.pending.length > 2 ? '等' : ''}（来的时候 轻舟 没开）`
        : `${esc(r.missed_text)} 那次没做（当时 轻舟 没开）`}</span></div>
      <div class="rt-missed-a"><button class="btn btn-pri btn-sm" data-rt-now>现在做</button>
        <button class="btn btn-sec btn-sm" data-rt-skip>这次不做了</button></div></div>`).join('');
}
$('#rtMissed').addEventListener('click', async (e) => {
  const box = e.target.closest('[data-rid]');
  const b = e.target.closest('button');
  if (!box || !b) return;
  b.disabled = true;
  try {
    if (b.hasAttribute('data-rt-now')) {
      const { session_id: sid } = await api('POST', `/api/routines/${box.dataset.rid}/run`);
      await refreshSessions();
      openSession(sid);
    } else {
      await api('POST', `/api/routines/${box.dataset.rid}/skip`);
      syncRoutines();
    }
  } catch (err) { b.disabled = false; toast(err.message); }
});

// 关掉窗口以后例行任务还做不做：Mac 上有例行任务就留在菜单栏；Windows 看设置「常规」里点关闭按钮时怎么办
async function closeNote() {
  const v = platform === 'darwin' || !vela.closeAction ? 'tray' : await vela.closeAction.get();
  if (v === 'quit') return '现在点关闭按钮会直接退出，退出后就不按时做了（设置「常规」里可以改成收到托盘）';
  if (v === 'ask') return `点关闭按钮时选「收到托盘」，它会留在后台按时做`;
  return platform === 'darwin' ? '关掉窗口后它还在后台按时做，按 ⌘Q 才退出' : '关掉窗口时它会留在托盘里按时做';
}

let loginAsking = false;
async function maybeAskLogin() {
  if (loginAsking || !vela.login) return;
  const st = await vela.login.get();
  if (!st.supported || st.asked || st.on || document.querySelector('dialog[open]')) return;
  loginAsking = true;
  $('#loginDlg p').textContent = `例行任务要 轻舟 开着才会按时做。${await closeNote()}；开机时也可以让它自己在后台打开，不弹窗口。`;
  $('#loginDlg').showModal();
}
$('#loginYes').addEventListener('click', async () => {
  if ($('#loginDlg').dataset.blocked) { $('#loginDlg').close(); return; } // 已经在说「拦了」：这是「知道了」
  const r = await vela.login.set(true);
  if (r.on) { $('#loginDlg').close(); toast('好，开机时 轻舟 会在后台打开'); return; }
  showLoginBlocked();
});
// 设了但读回来没生效：多半是系统安全软件拦了开机启动。照实说，告诉人现在怎么办
function showLoginBlocked() {
  const dlg = $('#loginDlg');
  $('h2', dlg).textContent = '这台电脑不让 轻舟 开机自动打开';
  const ps = dlg.querySelectorAll('p');
  ps[0].textContent = '系统安全软件拦下了开机启动（注册表和「启动」文件夹都试过了）。例行任务照样能用：每天开机后打开一次 轻舟。';
  closeNote().then((t) => { ps[0].textContent += `${t}。`; });
  ps[1].textContent = '想让它开机就在后台，可以在安全软件里放行 轻舟 的开机启动。';
  $('#loginNo').hidden = true;
  $('#loginYes').textContent = '知道了';
  dlg.dataset.blocked = '1';
  if (!dlg.open) dlg.showModal();
}
$('#loginNo').addEventListener('click', () => { vela.login.asked(); $('#loginDlg').close(); });
$('#loginDlg').addEventListener('cancel', () => vela.login.asked()); // 按 Esc 也算问过了，不追着问

const isCode = () => state.mode === 'code';
const isTalk = () => state.mode === 'talk';
const isChat = () => state.mode === 'chat';
const folderOf = (s) => (s?.scope?.folders || [])[0] || '';

function threadItem(s, { showArchTag = false, inGroup = false, groupTag = '' } = {}) {
  const pinned = (s.pinned_at || 0) > 0 && !(s.archived_at > 0);
  const archived = (s.archived_at || 0) > 0;
  const current = !state.batch && state.current?.id === s.id && !isMemoryOpen() && !isSettingsOpen();
  const checked = state.batch && state.selected.has(s.id);
  const badge = showArchTag && archived ? '已归档' : groupTag;
  return `
    <div class="thread-item${inGroup ? ' in-group' : ''}${checked ? ' is-selected' : ''}${state.batch && s.running ? ' is-busy' : ''}" role="${state.batch ? 'checkbox' : 'button'}" ${state.batch ? `aria-checked="${checked}"` : ''} tabindex="0" data-id="${s.id}" title="${esc(s.title || '新对话')}" ${current ? 'aria-current="page"' : ''}>
      ${state.batch ? `<input type="checkbox" class="vela-chk th-chk" tabindex="-1" ${checked ? 'checked' : ''} ${s.running ? 'disabled title="正在进行中，不能批量操作"' : ''} aria-hidden="true">` : ''}
      ${pinned ? `<span class="pin-ic" title="已置顶">${icon('pin')}</span>` : ''}
      ${s.meta?.incognito ? `<span class="incog-ic" title="无痕对话 · 不读不记长期记忆">${icon('incog')}</span>` : ''}
      ${s.meta?.routine ? `<span class="rt-ic" title="例行任务，到点自动开始的">${icon('clock')}</span>` : ''}
      <span class="t">${esc(s.title || '新对话')}</span>
      ${badge ? `<span class="arch-tag">${esc(badge)}</span>` : ''}
      ${s.running ? '<span class="live-dot" aria-label="进行中"></span>' : ''}
      ${state.batch ? '' : `<button type="button" class="more" aria-label="更多操作" title="更多操作" aria-haspopup="menu" aria-expanded="false" data-more="${s.id}">${icon('more', 'ic')}</button>`}
    </div>`;
}

// 代码模式：侧栏是打开过的文件夹（一个文件夹 = 一个项目），对话挂在底下。文件夹按最近用过排；
// 对话删光了文件夹照样在，点名字就在里面开新对话。搜索时只列有命中的文件夹
function renderCodeSidebar(list) {
  const bySession = new Map();
  for (const s of state.sessions) {
    const f = folderOf(s);
    if (!bySession.has(f)) bySession.set(f, []);
    bySession.get(f).push(s);
  }
  if (state.archivedView) {
    const entries = [...bySession.entries()];
    if (!entries.length) {
      list.innerHTML = `<div class="empty-list">${state.search ? '没有找到相关的已归档对话' : '还没有已归档的代码对话'}</div>`;
      return;
    }
    list.innerHTML = entries.map(([path, xs]) =>
      `<div class="group-h arch-folder-h" title="${esc(path)}">${icon('folder')}<span>${esc(path ? baseName(path) : '未归属文件夹')}</span></div>`
      + xs.map((s) => threadItem(s)).join('')
    ).join('');
    return;
  }
  const latest = (f) => Math.max(f.used_at || 0, ...(bySession.get(f.path) || []).map((s) => s.updated_at));
  let folders = [...state.folders].sort((a, b) => latest(b) - latest(a));
  if (state.draftFolder && !folders.some((f) => f.path === state.draftFolder)) {
    folders.unshift({ path: state.draftFolder, name: baseName(state.draftFolder), exists: true });
  }
  if (state.search) {
    // 搜索命中了已移除文件夹里的旧对话 / 已归档对话也一并展示
    const known = new Set(folders.map((f) => f.path));
    for (const p of bySession.keys()) {
      if (p && !known.has(p)) folders.push({ path: p, name: baseName(p), exists: true });
    }
    folders = folders.filter((f) => bySession.has(f.path));
  }
  if (!folders.length) {
    list.innerHTML = `<div class="empty-list">${state.search ? '没有找到相关的对话' : '还没有打开过文件夹。点上面的「打开文件夹」，或者把文件夹拖进来。<br><br>通用的对话都还在，点顶上的「通用」回去。'}</div>`;
    return;
  }
  const showArchTag = !!state.search.trim();
  list.innerHTML = folders.map((f) => {
    const xs = bySession.get(f.path) || [];
    const on = state.draftFolder === f.path || folderOf(state.current) === f.path;
    return `<div class="folder-h${on ? ' on' : ''}" title="${esc(f.path)}${f.exists === false ? '（文件夹已经不在了）' : ''}" data-folder-path="${esc(f.path)}">
        <button class="fh-open" data-newin="${esc(f.path)}" aria-label="在「${esc(f.name || baseName(f.path))}」里开新对话">${icon('folder')}<span class="t${f.exists === false ? ' gone' : ''}">${esc(f.name || baseName(f.path))}</span></button>
        <button class="add" data-newin="${esc(f.path)}" aria-label="新对话" title="新对话">${icon('plus')}</button>
        <button class="add" data-rmfolder="${esc(f.path)}" aria-label="从列表移除" title="从列表移除">${icon('x')}</button></div>`
      + (xs.length ? xs.map((s) => threadItem(s, { showArchTag })).join('') : '<div class="folder-empty">还没有对话</div>');
  }).join('');
}

// 从列表移除文件夹：标题原地变成确认，写清楚只是拿掉、文件和对话都不动
function askRemoveFolder(head) {
  const path = head.dataset.folderPath;
  if (state.live && folderOf(state.current) === path) return toast('这个文件夹里正在做事，等做完再移除');
  head.classList.add('confirming');
  head.innerHTML = `<span class="t">从列表移除？文件和对话都不动，再打开就回来</span>
    <button class="btn btn-pri btn-sm" data-rmfolder-yes="${esc(path)}">移除</button>
    <button class="btn btn-sec btn-sm" data-del-no>取消</button>`;
  $('[data-del-no]', head).focus();
}

function renderSidebarChrome() {
  const selectable = state.sessions.filter((s) => !s.running);
  const canBatch = selectable.length > 0;

  $('#archiveHead').hidden = !state.archivedView;
  $('#archiveHeadCount').textContent = state.archivedCount ? ` · ${state.archivedCount}` : '';
  $('#archiveManage').hidden = !state.archivedView || state.batch || !canBatch;
  $('#rtMissed').hidden = state.archivedView;

  const oa = $('#openArchived');
  oa.hidden = state.archivedView || state.batch || state.archivedCount === 0;
  $('#archivedCount').textContent = state.archivedCount || '';

  $('#batchHead').hidden = !state.batch;
  $('#batchFoot').hidden = !state.batch;
  if (state.batch) {
    const n = state.selected.size;
    $('#batchCount').textContent = `已选 ${n} 项`;
    const allChk = $('#batchAll');
    allChk.disabled = selectable.length === 0;
    allChk.checked = selectable.length > 0 && n === selectable.length;
    allChk.indeterminate = n > 0 && n < selectable.length;
    renderBatchFoot();
  }
}

function renderBatchFoot() {
  const foot = $('#batchFoot');
  const ids = [...state.selected];
  const n = ids.length;
  if (state.batchConfirmDel && n > 0) {
    foot.innerHTML = `<span class="bf-warn">删除选中的 ${n} 个对话？文件不受影响</span>
      <div class="bf-acts bf-2">
        <button type="button" class="btn btn-sec btn-sm" data-batch-act="cancel-del">取消</button>
        <button type="button" class="btn btn-pri btn-sm pm-danger" data-batch-act="delete-yes">确认删除</button>
      </div>`;
    return;
  }
  const picked = state.sessions.filter((s) => state.selected.has(s.id));
  const allPinned = n > 0 && picked.every((s) => (s.pinned_at || 0) > 0);
  const allArchived = state.archivedView || (n > 0 && picked.every((s) => (s.archived_at || 0) > 0));
  if (allArchived) {
    foot.innerHTML = `<div class="bf-acts bf-2">
      <button type="button" class="bf-btn" data-batch-act="unarchive" ${n ? '' : 'disabled'}>${icon('unarchive')}<span>取消归档</span></button>
      <button type="button" class="bf-btn bf-del" data-batch-act="delete" ${n ? '' : 'disabled'}>${icon('trash')}<span>删除</span></button>
    </div>`;
  } else if (!isChat()) {
    foot.innerHTML = `<div class="bf-acts bf-2">
      <button type="button" class="bf-btn" data-batch-act="${allPinned ? 'unpin' : 'pin'}" ${n ? '' : 'disabled'}>${icon('pin')}<span>${allPinned ? '取消置顶' : '置顶'}</span></button>
      <button type="button" class="bf-btn" data-batch-act="archive" ${n ? '' : 'disabled'}>${icon('archive')}<span>归档</span></button>
      <button type="button" class="bf-btn bf-del bf-span" data-batch-act="delete" ${n ? '' : 'disabled'}>${icon('trash')}<span>删除选中</span></button>
    </div>`;
  } else {
    foot.innerHTML = `<div class="bf-acts bf-2">
      <button type="button" class="bf-btn" data-batch-act="${allPinned ? 'unpin' : 'pin'}" ${n ? '' : 'disabled'}>${icon('pin')}<span>${allPinned ? '取消置顶' : '置顶'}</span></button>
      <button type="button" class="bf-btn" data-batch-act="group" aria-haspopup="menu" aria-expanded="false" ${n ? '' : 'disabled'}>${icon('folder')}<span>移到分组</span></button>
      <button type="button" class="bf-btn" data-batch-act="archive" ${n ? '' : 'disabled'}>${icon('archive')}<span>归档</span></button>
      <button type="button" class="bf-btn bf-del" data-batch-act="delete" ${n ? '' : 'disabled'}>${icon('trash')}<span>删除</span></button>
    </div>`;
  }
}

function renderDraftGroup() {
  const el = $('#draftGroupBanner');
  if (!el) return;
  const g = isChat() && !state.current && state.draftGroupId
    ? state.groups.find((x) => x.id === state.draftGroupId)
    : null;
  el.hidden = !g;
  if (!g) return;
  el.innerHTML = `${icon('folder')}<span>新对话将放进分组「<b>${esc(g.name)}</b>」</span><button type="button" class="icon-btn" id="clearDraftGroup" aria-label="取消分组" title="取消">${icon('x')}</button>`;
}

function renderArchiveBar() {
  const bar = $('#archiveBar');
  const show = !!(state.current && (state.current.archived_at || 0) > 0);
  bar.hidden = !show;
}

function renderHandoffBar() {
  const bar = $('#handoffBar');
  if (!bar) return;
  const h = state.current?.meta?.handoff;
  const show = !!(h && h.context);
  bar.hidden = !show;
  if (!show) return;
  const turnsNote = h.turns ? `（${h.turns} 轮）` : '';
  $('#handoffText').textContent = `已带入对话「${h.from_title || '之前的对话'}」的讨论上下文${turnsNote}`;
  $('#handoffBack').hidden = !h.from_id;
}

function renderIncognitoBar() {
  const bar = $('#incognitoBar');
  if (!bar) return;
  const isDraft = isTalk() && !state.current && state.draftIncognito;
  const isSess = !!(state.current && state.current.mode === 'talk' && state.current.meta?.incognito);
  const show = isDraft || isSess;
  bar.hidden = !show;
  $('#newIncog')?.classList.toggle('is-on', isDraft);
  if (!show) return;
  $('#incogExit').hidden = !isDraft;
  $('#incogDelete').hidden = !isSess;
}

function flushTalkMemory(sess) {
  if (!sess || sess.mode !== 'talk' || sess.meta?.incognito) return;
  if (!(sess.turns?.length)) return;
  api('POST', `/api/sessions/${sess.id}/flush-memory`).catch(() => {});
}

function renderSidebar() {
  closeSessionMenu();
  renderSidebarChrome();
  const list = $('#threadList');
  if (isCode()) return renderCodeSidebar(list);
  const groupMap = new Map(state.groups.map((g) => [g.id, g]));
  if (!state.sessions.length && (state.archivedView || !state.groups.length || state.search.trim())) {
    const empty = state.archivedView
      ? (state.search ? '没有找到相关的已归档对话' : '还没有已归档的对话')
      : (state.search ? '没有找到相关的对话' : isTalk() ? '还没有聊天记录，随便聊点什么吧。' : '还没有对话。说一件要做的事就开始了。');
    list.innerHTML = `<div class="empty-list">${empty}</div>`;
    return;
  }
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() / 1000;
  if (state.archivedView) {
    const groups = [['今天归档', []], ['近 7 天', []], ['更早', []]];
    for (const s of state.sessions) {
      const ts = s.archived_at || s.updated_at;
      const g = ts >= today ? 0 : ts >= today - 6 * 86400 ? 1 : 2;
      groups[g][1].push(s);
    }
    const archHtml = groups.filter(([, xs]) => xs.length).map(([h, xs]) =>
      `<div class="group-h">${h}</div>` + xs.map((s) => threadItem(s, { groupTag: groupMap.get(s.group_id)?.name || '' })).join('')
    ).join('');
    list.innerHTML = archHtml + loadMoreHtml();
    return;
  }
  const pinned = [];
  const archived = [];
  const byGroup = new Map(state.groups.map((g) => [g.id, []]));
  const dateGroups = [['今天', []], ['近 7 天', []], ['更早', []]];
  for (const s of state.sessions) {
    if ((s.archived_at || 0) > 0) { archived.push(s); continue; }
    if (s.group_id && byGroup.has(s.group_id)) { byGroup.get(s.group_id).push(s); continue; }
    if ((s.pinned_at || 0) > 0) { pinned.push(s); continue; }
    const g = s.updated_at >= today ? 0 : s.updated_at >= today - 6 * 86400 ? 1 : 2;
    dateGroups[g][1].push(s);
  }
  const parts = [];
  if (pinned.length) {
    parts.push(`<div class="group-h">置顶</div>` + pinned.map((s) => threadItem(s)).join(''));
  }
  const searching = !!state.search.trim();
  let renderedGroups = 0;
  for (const g of state.groups) {
    const xs = byGroup.get(g.id) || [];
    if (searching && !xs.length) continue;
    renderedGroups++;
    const collapsed = !searching && state.collapsedGroups.has(g.id);
    const on = state.draftGroupId === g.id || (!isMemoryOpen() && !isSettingsOpen() && state.current?.group_id === g.id);
    parts.push(`<div class="sgroup-h${on ? ' on' : ''}${collapsed ? ' is-collapsed' : ''}" data-gid="${esc(g.id)}">
      <button type="button" class="sg-toggle" data-gtoggle="${esc(g.id)}" aria-expanded="${!collapsed}" title="${esc(g.name)}">
        ${icon(collapsed ? 'right' : 'down', 'ic sg-chev')}${icon('folder', 'ic sg-ic')}<span class="t">${esc(g.name)}</span>${xs.length ? `<span class="sg-n">${xs.length}</span>` : ''}
      </button>
      ${state.batch ? '' : `<button type="button" class="sg-act" data-gnew="${esc(g.id)}" aria-label="在「${esc(g.name)}」里开新对话" title="在这个分组里开新对话">${icon('plus')}</button>
      <button type="button" class="sg-act" data-gren="${esc(g.id)}" aria-label="重命名分组" title="重命名分组">${icon('edit')}</button>
      <button type="button" class="sg-act" data-gdel="${esc(g.id)}" aria-label="删除分组" title="删除分组">${icon('trash')}</button>`}
    </div>`);
    if (!collapsed) {
      parts.push(xs.length ? xs.map((s) => threadItem(s, { inGroup: true })).join('') : '<div class="sgroup-empty">还没有对话</div>');
    }
  }
  const hasDateGroups = dateGroups.some(([, xs]) => xs.length);
  if (renderedGroups > 0 && hasDateGroups) {
    parts.push('<div class="sgroup-sep" role="separator"></div>');
  }
  for (const [h, xs] of dateGroups) {
    if (xs.length) parts.push(`<div class="group-h">${h}</div>` + xs.map((s) => threadItem(s)).join(''));
  }
  if (archived.length) {
    parts.push(`<div class="group-h">已归档</div>` + archived.map((s) => threadItem(s, { showArchTag: true })).join(''));
  }
  const more = loadMoreHtml();
  if (more) parts.push(more);
  list.innerHTML = parts.join('');
}

function loadMoreHtml() {
  if (!state.sessionHasMore || state.search.trim() || isCode()) return '';
  const lbl = state.sessionLoadingMore
    ? '正在加载更多对话…'
    : `显示更多对话（已显示 ${state.sessions.length} / ${state.sessionTotal}）`;
  return `<div class="load-more-row"><button type="button" class="btn btn-sec btn-sm load-more-btn" data-load-more ${state.sessionLoadingMore ? 'disabled' : ''}>${lbl}</button></div>`;
}

async function loadMoreSessions() {
  if (state.sessionLoadingMore || !state.sessionHasMore || state.search.trim() || isCode()) return;
  const seq = refreshSeq;
  const mode = state.mode;
  const arch = state.archivedView ? 'only' : 'active';
  const offset = state.sessions.length;
  state.sessionLoadingMore = true;
  const btn = $('#threadList [data-load-more]');
  if (btn) { btn.disabled = true; btn.textContent = '正在加载更多对话…'; }
  try {
    const next = await api('GET', `/api/sessions?mode=${mode}&archived=${arch}&limit=${SESSION_PAGE_SIZE}&offset=${offset}`);
    if (seq !== refreshSeq || state.mode !== mode) return;
    const seen = new Set(state.sessions.map((s) => s.id));
    for (const s of next) if (!seen.has(s.id)) state.sessions.push(s);
    state.sessionHasMore = next.length >= SESSION_PAGE_SIZE && state.sessions.length < state.sessionTotal;
  } catch (e) {
    toast(e.message);
  } finally {
    state.sessionLoadingMore = false;
    if (seq === refreshSeq) {
      const list = $('#threadList');
      const top = list.scrollTop;
      renderSidebar();
      list.scrollTop = top;
    }
  }
}

function findSession(id) {
  return state.sessions.find((x) => x.id === id) || (state.current?.id === id ? state.current : null);
}

async function setPinned(id, wantPin) {
  try {
    const r = await api('PATCH', `/api/sessions/${id}`, { pinned: wantPin });
    if (state.current?.id === id) {
      state.current.pinned_at = r.pinned_at;
      state.current.archived_at = r.archived_at;
    }
    toast(wantPin ? '已置顶' : '已取消置顶');
    await refreshSessions();
  } catch (err) { toast(err.message); }
}

async function setArchived(id, wantArch) {
  const wasCurrent = state.current?.id === id;
  try {
    const r = await api('PATCH', `/api/sessions/${id}`, { archived: wantArch });
    if (wasCurrent) {
      if (wantArch && !state.archivedView) {
        newChat();
      } else {
        state.current.archived_at = r.archived_at;
        state.current.pinned_at = r.pinned_at;
        renderArchiveBar();
      }
    }
    await refreshSessions();
    if (wantArch) {
      toast('已归档，可在侧栏底部「已归档」查看', {
        ms: 5000,
        actionText: '撤销',
        onAction: async () => {
          await setArchived(id, false);
          if (wasCurrent && !state.current) openSession(id);
        },
      });
    } else {
      toast('已取消归档');
    }
  } catch (err) { toast(err.message); }
}

function enterBatch(preselectId = '') {
  closeSessionMenu();
  state.batch = true;
  state.batchConfirmDel = false;
  state.selected.clear();
  if (preselectId) {
    const s = state.sessions.find((x) => x.id === preselectId);
    if (s && !s.running) state.selected.add(preselectId);
  }
  renderSidebar();
}

function exitBatch(rerender = true) {
  if (!state.batch) return;
  state.batch = false;
  state.batchConfirmDel = false;
  state.selected.clear();
  if (rerender) renderSidebar();
}

async function runBatch(action) {
  const ids = [...state.selected];
  if (!ids.length) return;
  if (action === 'delete') {
    state.batchConfirmDel = true;
    renderBatchFoot();
    return;
  }
  if (action === 'cancel-del') {
    state.batchConfirmDel = false;
    renderBatchFoot();
    return;
  }
  const realAction = action === 'delete-yes' ? 'delete' : action;
  try {
    const r = await api('POST', '/api/sessions/batch', { ids, action: realAction });
    const affected = r.affected || 0;
    const skipped = r.skipped_running?.length || 0;
    const skippedSet = new Set(r.skipped_running || []);
    const touched = ids.filter((id) => !skippedSet.has(id));
    if (state.current && touched.includes(state.current.id)) {
      if (realAction === 'delete' || (realAction === 'archive' && !state.archivedView)) {
        newChat();
      } else if (realAction === 'unarchive') {
        state.current.archived_at = 0;
        renderArchiveBar();
      } else if (realAction === 'pin' || realAction === 'unpin') {
        state.current.pinned_at = realAction === 'pin' ? Date.now() / 1000 : 0;
      }
    }
    exitBatch(false);
    await refreshSessions();
    const verb = { pin: '已置顶', unpin: '已取消置顶', archive: '已归档', unarchive: '已取消归档', delete: '已删除' }[realAction];
    const msg = skipped ? `${verb} ${affected} 个对话，${skipped} 个正在进行已跳过` : `${verb} ${affected} 个对话`;
    if (realAction === 'archive' && touched.length) {
      toast(msg, {
        ms: 5000,
        actionText: '撤销',
        onAction: async () => {
          try {
            await api('POST', '/api/sessions/batch', { ids: touched, action: 'unarchive' });
            await refreshSessions();
            toast(`已恢复 ${touched.length} 个对话`);
          } catch (err) { toast(err.message); }
        },
      });
    } else {
      toast(msg);
    }
  } catch (err) { toast(err.message); }
}

async function moveToGroup(id, groupId) {
  try {
    const r = await api('PATCH', `/api/sessions/${id}`, { group_id: groupId });
    if (state.current?.id === id) state.current.group_id = r.group_id;
    if (groupId && state.collapsedGroups.has(groupId)) {
      state.collapsedGroups.delete(groupId);
      saveCollapsedGroups();
    }
    const gname = groupId ? state.groups.find((g) => g.id === groupId)?.name : '';
    toast(gname ? `已移到「${gname}」` : '已移出分组');
    await refreshSessions();
  } catch (err) { toast(err.message); }
}

async function createGroupAndMove(id, name) {
  let g;
  try {
    g = await api('POST', '/api/session-groups', { name });
  } catch (err) {
    toast(err.message);
    throw err;
  }
  state.groups.push(g);
  await moveToGroup(id, g.id);
}

async function batchMoveGroup(groupId) {
  const ids = [...state.selected];
  if (!ids.length) return;
  try {
    const r = await api('POST', '/api/sessions/batch', { ids, action: 'group', group_id: groupId });
    if (state.current && ids.includes(state.current.id)) state.current.group_id = groupId;
    if (groupId && state.collapsedGroups.has(groupId)) {
      state.collapsedGroups.delete(groupId);
      saveCollapsedGroups();
    }
    const gname = groupId ? state.groups.find((g) => g.id === groupId)?.name : '';
    exitBatch(false);
    await refreshSessions();
    toast(gname ? `已把 ${r.affected} 个对话移到「${gname}」` : `已把 ${r.affected} 个对话移出分组`);
  } catch (err) { toast(err.message); }
}

function startInGroup(gid) {
  if (!gid) return;
  if (state.collapsedGroups.has(gid)) {
    state.collapsedGroups.delete(gid);
    saveCollapsedGroups();
  }
  const wasArch = state.archivedView;
  if (wasArch) state.archivedView = false;
  exitBatch(false);
  newChat();
  state.draftGroupId = gid;
  renderDraftGroup();
  if (wasArch) refreshSessions(); else renderSidebar();
  $('#input').focus({ preventScroll: true });
}

function startRenameGroup(head) {
  const gid = head.dataset.gid;
  const g = state.groups.find((x) => x.id === gid);
  const t = $('.t', head);
  if (!g || !t || $('.ren-input', head)) return;
  const inp = document.createElement('input');
  inp.className = 'ren-input';
  inp.value = g.name;
  inp.maxLength = 40;
  inp.setAttribute('aria-label', '分组名称');
  t.replaceWith(inp);
  inp.focus();
  inp.select();
  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    const name = inp.value.trim();
    if (save && name && name !== g.name) {
      try {
        await api('PATCH', `/api/session-groups/${gid}`, { name });
        g.name = name;
        renderDraftGroup();
      } catch (err) { toast(err.message); }
    }
    renderSidebar();
  };
  inp.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); finish(true); }
    if (e.key === 'Escape') { e.preventDefault(); finish(false); }
    e.stopPropagation();
  });
  inp.addEventListener('blur', () => finish(true));
}

function askDeleteGroup(head) {
  const gid = head.dataset.gid;
  const g = state.groups.find((x) => x.id === gid);
  if (!g) return;
  head.classList.add('confirming');
  head.innerHTML = `<span class="t">删除分组「${esc(g.name)}」？里面的对话不会删，会回到普通列表</span>
    <button type="button" class="btn btn-pri btn-sm" data-gdel-yes="${esc(gid)}">删除</button>
    <button type="button" class="btn btn-sec btn-sm" data-del-no>取消</button>`;
  $('[data-del-no]', head).focus();
}

function handleSessionMenuAction(act, id, rowEl) {
  if (act === 'pin') return setPinned(id, true);
  if (act === 'unpin') return setPinned(id, false);
  if (act === 'archive') return setArchived(id, true);
  if (act === 'unarchive') return setArchived(id, false);
  if (act === 'batch') return enterBatch(id);
  if (act === 'handoff-chat') return handoffSession(id, 'chat');
  if (act === 'handoff-code') return handoffSession(id, 'code');
  const item = rowEl || $(`#threadList .thread-item[data-id="${id}"]`);
  if (act === 'rename' && item) return startRename(item);
  if (act === 'delete' && item) return askDelete(item);
}

$('#openArchived').addEventListener('click', () => {
  state.archivedView = true;
  exitBatch(false);
  refreshSessions();
});
$('#archiveBack').addEventListener('click', () => {
  state.archivedView = false;
  exitBatch(false);
  refreshSessions();
});
$('#archiveManage').addEventListener('click', () => enterBatch());
$('#batchDone').addEventListener('click', () => exitBatch());
$('#batchAll').addEventListener('change', (e) => {
  state.batchConfirmDel = false;
  if (e.target.checked) {
    for (const s of state.sessions) if (!s.running) state.selected.add(s.id);
  } else {
    state.selected.clear();
  }
  renderSidebar();
});
$('#batchFoot').addEventListener('click', (e) => {
  const b = e.target.closest('[data-batch-act]');
  if (!b || b.disabled) return;
  if (b.dataset.batchAct === 'group') {
    e.stopPropagation();
    const picked = state.sessions.filter((s) => state.selected.has(s.id));
    const allowClear = picked.some((s) => !!s.group_id);
    const sameGid = picked.length && picked.every((s) => s.group_id && s.group_id === picked[0].group_id) ? picked[0].group_id : '';
    openGroupPicker({
      triggerEl: b,
      groups: state.groups,
      currentGroupId: sameGid,
      allowClear,
      title: `把选中的 ${picked.length} 个对话移到分组`,
      onPick: (gid) => batchMoveGroup(gid),
      onCreate: async (name) => {
        let g;
        try { g = await api('POST', '/api/session-groups', { name }); } catch (err) { toast(err.message); throw err; }
        state.groups.push(g);
        await batchMoveGroup(g.id);
      },
    });
    return;
  }
  runBatch(b.dataset.batchAct);
});
$('#draftGroupBanner').addEventListener('click', (e) => {
  if (e.target.closest('#clearDraftGroup')) {
    state.draftGroupId = '';
    renderDraftGroup();
    renderSidebar();
  }
});
$('#abUnarchive').addEventListener('click', () => {
  if (state.current) setArchived(state.current.id, false);
});
$('#abDelete').addEventListener('click', async () => {
  if (!state.current) return;
  const id = state.current.id;
  if (!confirmInline('删除这个已归档对话？文件不受影响。')) return;
  try {
    await api('DELETE', `/api/sessions/${id}`);
    newChat();
    refreshSessions();
    toast('已删除');
  } catch (err) { toast(err.message); }
});

$('#threadList').addEventListener('click', async (e) => {
  if (e.target.closest('[data-load-more]')) return loadMoreSessions();
  const nw = e.target.closest('[data-newin]');
  if (nw) return startInFolder(nw.dataset.newin);
  const rm = e.target.closest('[data-rmfolder]');
  if (rm) { e.stopPropagation(); return askRemoveFolder(rm.closest('.folder-h')); }
  const rmYes = e.target.closest('[data-rmfolder-yes]');
  if (rmYes) {
    const path = rmYes.dataset.rmfolderYes;
    try {
      await api('DELETE', `/api/folders?path=${encodeURIComponent(path)}`);
      state.folders = state.folders.filter((f) => f.path !== path);
      if (state.draftFolder === path || folderOf(state.current) === path) { state.draftFolder = ''; newChat(); }
      refreshSessions();
    } catch (err) { toast(err.message); }
    return;
  }
  if (e.target.closest('.ren-input')) return;
  const gt = e.target.closest('[data-gtoggle]');
  if (gt) {
    const gid = gt.dataset.gtoggle;
    if (state.collapsedGroups.has(gid)) state.collapsedGroups.delete(gid); else state.collapsedGroups.add(gid);
    saveCollapsedGroups();
    renderSidebar();
    return;
  }
  const gn = e.target.closest('[data-gnew]');
  if (gn) { e.stopPropagation(); return startInGroup(gn.dataset.gnew); }
  const gr = e.target.closest('[data-gren]');
  if (gr) { e.stopPropagation(); return startRenameGroup(gr.closest('.sgroup-h')); }
  const gd = e.target.closest('[data-gdel]');
  if (gd) { e.stopPropagation(); return askDeleteGroup(gd.closest('.sgroup-h')); }
  const gdYes = e.target.closest('[data-gdel-yes]');
  if (gdYes) {
    e.stopPropagation();
    const gid = gdYes.dataset.gdelYes;
    try {
      await api('DELETE', `/api/session-groups/${gid}`);
      state.collapsedGroups.delete(gid);
      saveCollapsedGroups();
      if (state.draftGroupId === gid) { state.draftGroupId = ''; renderDraftGroup(); }
      if (state.current?.group_id === gid) state.current.group_id = '';
      await refreshSessions();
      toast('已删除分组，对话已回到普通列表');
    } catch (err) { toast(err.message); renderSidebar(); }
    return;
  }
  const more = e.target.closest('[data-more]');
  if (more) {
    e.stopPropagation();
    const id = more.dataset.more;
    openSessionMenu(findSession(id), { rowEl: more.closest('.thread-item'), triggerEl: more });
    return;
  }
  const no = e.target.closest('[data-del-no]');
  if (no) { e.stopPropagation(); return renderSidebar(); }
  const yes = e.target.closest('[data-del-yes]');
  if (yes) {
    e.stopPropagation();
    const id = yes.dataset.delYes;
    try {
      await api('DELETE', `/api/sessions/${id}`);
      if (state.current?.id === id) newChat();
      refreshSessions();
    } catch (err) { toast(err.message); renderSidebar(); }
    return;
  }
  const item = e.target.closest('.thread-item');
  if (!item || item.classList.contains('confirming')) return;
  if (state.batch) {
    const id = item.dataset.id;
    const s = state.sessions.find((x) => x.id === id);
    if (s?.running) return toast('这个对话还在进行，不能批量操作');
    state.batchConfirmDel = false;
    if (state.selected.has(id)) state.selected.delete(id); else state.selected.add(id);
    const on = state.selected.has(id);
    item.classList.toggle('is-selected', on);
    item.setAttribute('aria-checked', String(on));
    const chk = $('.th-chk', item);
    if (chk) chk.checked = on;
    renderSidebarChrome();
    return;
  }
  openSession(item.dataset.id);
});
$('#threadList').addEventListener('scroll', () => {
  if (!state.sessionHasMore || state.sessionLoadingMore) return;
  const el = $('#threadList');
  if (el.scrollHeight - el.scrollTop - el.clientHeight < 180) loadMoreSessions();
}, { passive: true });
$('#threadList').addEventListener('contextmenu', (e) => {
  if (state.batch) return;
  const item = e.target.closest('.thread-item');
  if (!item || item.classList.contains('confirming') || $('.ren-input', item)) return;
  e.preventDefault();
  openSessionMenu(findSession(item.dataset.id), { rowEl: item, x: e.clientX, y: e.clientY });
});
$('#threadList').addEventListener('keydown', (e) => {
  if (!e.target.classList.contains('thread-item')) return;
  if (e.key === 'Enter' || (state.batch && e.key === ' ')) {
    e.preventDefault();
    e.target.click();
  }
});
$('#threadList').addEventListener('dblclick', (e) => {
  if (state.batch) return;
  const item = e.target.closest('.thread-item');
  if (item && !item.classList.contains('confirming') && !e.target.closest('[data-more]')) startRename(item);
});

// 记住的事 / 代码面板里删东西用的一次性确认：第二次点才删（不用原生 confirm，它会阻塞整个界面）
let pendingDelete = null;
function confirmInline(msg) {
  if (pendingDelete && pendingDelete.msg === msg && Date.now() - pendingDelete.at < 4000) { pendingDelete = null; return true; }
  pendingDelete = { msg, at: Date.now() };
  toast(msg + ' 再点一次删除。', 4000);
  return false;
}

// 删除对话：条目原地变成「删除这个对话？删除 / 取消」，点错了一眼看得出、不会一闪就没（原来是再点一次 + 一条提示）
function askDelete(item) {
  const id = item.dataset.id;
  const running = state.sessions.find((x) => x.id === id)?.running;
  item.classList.add('confirming');
  item.innerHTML = `<span class="t">${running ? '还在做，先停下再删' : '删除这个对话？文件不受影响'}</span>
    ${running ? '' : `<button class="btn btn-pri btn-sm" data-del-yes="${id}">删除</button>`}
    <button class="btn btn-sec btn-sm" data-del-no>${running ? '知道了' : '取消'}</button>`;
  $('[data-del-no]', item).focus();
}

// 改名：双击标题或点笔，原地变输入框；回车存、Esc 放弃、点别处也存
function startRename(item) {
  const id = item.dataset.id;
  const s = state.sessions.find((x) => x.id === id);
  const t = $('.t', item);
  if (!t || $('.ren-input', item)) return;
  const inp = document.createElement('input');
  inp.className = 'ren-input';
  inp.value = s?.title || '';
  inp.maxLength = 60;
  inp.setAttribute('aria-label', '对话名称');
  t.replaceWith(inp);
  inp.focus();
  inp.select();
  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    const title = inp.value.trim();
    if (save && title && title !== s?.title) {
      try {
        await api('PATCH', `/api/sessions/${id}`, { title });
        if (s) s.title = title;
        if (state.current?.id === id) state.current.title = title;
      } catch (err) { toast(err.message); }
    }
    renderSidebar();
  };
  inp.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); finish(true); }
    if (e.key === 'Escape') { e.preventDefault(); finish(false); }
    e.stopPropagation();
  });
  inp.addEventListener('blur', () => finish(true));
}

let searchTimer;
$('#searchInput').addEventListener('input', (e) => {
  state.search = e.target.value;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(refreshSessions, 200);
});

function activeStarters() {
  return isTalk() ? TALK_STARTERS : STARTERS;
}

function renderStarters() {
  const list = activeStarters();
  $('#starterCards').innerHTML = list.map((s, i) => `<button class="card" data-i="${i}">${s.ic ? icon(s.ic) : ''}<span>${esc(s.t)}</span></button>`).join('');
}

// ---------- 视图切换 ----------
function showWelcome(on) {
  document.body.classList.toggle('welcome', on);
  $('#welcome').hidden = !on;
  $('#thread').hidden = on;
  const composer = $('#composer');
  $('#input').rows = on ? 3 : 1; // 对话里输入框先一行、打字再长高：矮窗口里把地方留给对话
  if (on) $('#scroller').scrollTop = 0; // 从一段很长的对话回到欢迎页：别停在原来滚到的位置，标题被顶出去
  const slot = on ? $('.welcome-composer-slot') : $('#bottom .col');
  if (composer.parentElement !== slot) slot.appendChild(composer);
  // 代码模式还没选文件夹：没有输入框，只有「打开文件夹」和最近的文件夹
  const noFolder = isCode() && !state.current && !state.draftFolder;
  composer.hidden = noFolder;
  $('#codeWelcome').hidden = !noFolder;
  $('#starterCards').hidden = isCode();
  if (!isCode()) renderStarters();
  $('#welcomeTitle').textContent = isTalk() ? '聊点什么？'
    : !isCode() ? '今天要做什么？'
      : noFolder ? '在哪个文件夹里干活？' : `在「${baseName(currentFolder())}」里要做什么？`;
  if (noFolder) renderRecentFolders();
  autosize(); // 挪完位置、显示出来以后再量，藏着的时候量出来是 0
}

function currentFolder() {
  return state.current ? folderOf(state.current) : state.draftFolder;
}

function currentRepos() {
  if (!isCode()) return [];
  if (state.current) return state.current.repos || [];
  return state.draftRepoList.map((r) => ({ name: r.name, writable: state.draftRepos.includes(r.name) }));
}

// ---------- 多仓库：这次改哪几个（没勾的只读，见 core/repos.py） ----------
let repoDlgResolve = null;
function pickRepos(repos) {
  return new Promise((resolve) => {
    $('#repoList').innerHTML = repos.map((r) => `<label class="radio"><input type="checkbox" value="${esc(r.name)}" ${r.writable ? 'checked' : ''}><span class="mono">${esc(r.name)}</span></label>`).join('');
    repoDlgResolve = resolve;
    $('#repoDlg').showModal();
  });
}
function closeRepoDlg(value) {
  const r = repoDlgResolve;
  repoDlgResolve = null;
  $('#repoDlg').close();
  r?.(value);
}

// 打开文件夹：记进列表；里面有多个仓库时，勾过的沿用上次，没勾过的才问
async function askReposForDraft(folder) {
  let f = null;
  try { f = await api('POST', '/api/folders', { path: folder }); } catch (e) { toast(e.message); }
  if (f && !state.folders.some((x) => x.path === f.path)) { state.folders.push(f); renderSidebar(); }
  if (state.current || state.draftFolder !== folder) return;
  const list = f?.repos || [];
  state.draftRepoList = list;
  const names = new Set(list.map((r) => r.name));
  state.draftRepos = (f?.writable || []).filter((n) => names.has(n));
  renderCodeChrome();
  if (list.length < 2 || f?.writable) return;
  const v = await pickRepos(currentRepos());
  if (state.current || state.draftFolder !== folder) return;
  state.draftRepos = v || [];
  saveFolderRepos(folder, state.draftRepos);
  renderCodeChrome();
  $('#input').focus({ preventScroll: true });
}

function saveFolderRepos(folder, names) {
  const f = state.folders.find((x) => x.path === folder);
  if (f) f.writable = names;
  api('PUT', '/api/folders/writable', { path: folder, writable: names }).catch(() => { /* 记不住下次再问一遍 */ });
}

async function editRepos() {
  if (state.live) return toast('正在做事时不能改，等这一步做完');
  const v = await pickRepos(currentRepos());
  if (v === null) return;
  if (!state.current) { state.draftRepos = v; saveFolderRepos(state.draftFolder, v); return renderCodeChrome(); }
  try {
    const r = await api('POST', `/api/sessions/${state.current.id}/repos`, { writable: v });
    state.current.repos = r.repos;
    state.current.scope = r.scope;
    const f = state.folders.find((x) => x.path === folderOf(state.current));
    if (f) f.writable = v; // 核心那边已经记到文件夹上了
  } catch (e) { toast(e.message); }
  renderCodeChrome();
}

function newChat({ incognito = false } = {}) {
  flushTalkMemory(state.current);
  closePages();
  stopTailing();
  state.current = null;
  state.draftScope = { folders: [], files: [] };
  state.draftGroupId = '';
  state.draftIncognito = isTalk() && !!incognito;
  if (!isCode()) state.draftFolder = '';
  $('#thread').innerHTML = '';
  showWelcome(true);
  renderChips();
  setRunning(false);
  renderCodeChrome();
  renderArchiveBar();
  renderDraftGroup();
  renderSidebar();
  $('#input').focus({ preventScroll: true });
}

// ---------- 代码模式的外框：顶上的路径条、改文件前问不问、右侧面板 ----------
function renderCodeChrome() {
  const code = isCode();
  const talk = isTalk();
  document.body.classList.toggle('code', code);
  document.body.classList.toggle('talk', talk);
  for (const b of document.querySelectorAll('#modeSeg [data-mode]')) b.setAttribute('aria-pressed', String(b.dataset.mode === state.mode));
  $('#newChatRow').hidden = code;
  $('#newChat').hidden = code;
  $('#openFolder').hidden = !code;
  if ($('#openMemoryLabel')) $('#openMemoryLabel').textContent = talk ? '记忆' : '技能与记忆';
  $('#searchInput').placeholder = code ? '搜索代码对话' : talk ? '搜索聊天记录' : '搜索对话';
  if ($('#addFilesLabel')) $('#addFilesLabel').textContent = talk ? '附件' : '添加文件';
  $('#addFiles').title = talk ? '添加附件（仅作为聊天参考，不会改动原文件）' : '添加文件';
  const dropTxt = $('#dropMask div');
  if (dropTxt) dropTxt.textContent = talk ? '松开鼠标，作为只读参考文件加入对话' : '松开鼠标，把这些文件交给它处理';
  if (!state.live && $('#input')) {
    $('#input').placeholder = code ? '说说要改什么，或想了解项目的哪一块'
      : talk ? '有什么想聊的？'
        : '说说要做的事，或把文件、文件夹拖进来';
  }
  const folder = currentFolder();
  $('#codeBar').hidden = !code || !folder;
  $('#cbPath').textContent = folder ? '\u200e' + folder : ''; // 从左边截（CSS 里 rtl），开头的 LRM 让斜杠不被挪到另一头
  $('#cbPath').title = folder;
  const repos = currentRepos();
  $('#cbWritable').hidden = repos.length > 0;
  $('#cbRepos').hidden = !repos.length;
  if (repos.length) {
    const can = repos.filter((r) => r.writable).map((r) => r.name);
    const ro = repos.filter((r) => !r.writable).map((r) => r.name);
    $('#cbRepos').textContent = !can.length ? '全部只读 · 选要改的仓库' : can.length > 2 ? `可改：${can.slice(0, 2).join('、')} 等 ${can.length} 个` : `可改：${can.join('、')}`;
    $('#cbRepos').title = `可改：${can.join('、') || '无'}\n只读：${ro.join('、') || '无'}\n点一下改`;
  }
  if (!state.current) $('#cbBranch').hidden = true;
  const hasSession = code && !!state.current;
  $('#panelToggle').hidden = !hasSession;
  $('#panelToggle').setAttribute('aria-pressed', String(state.panelOpen));
  $('#changes').hidden = !hasSession || !state.panelOpen;
  renderPerm();
  renderHandoffBar();
  renderIncognitoBar();
  if (hasSession) refreshPanel(); else clearPanel();
}

function renderRecentFolders() {
  const seen = state.folders.filter((f) => f.exists !== false).map((f) => f.path);
  $('#recentFolders').innerHTML = seen.length ? '<div class="rf-h">最近</div>' + seen.slice(0, 6).map((f) =>
    `<button class="rf" data-folder="${esc(f)}">${icon('folder')}<span style="min-width:0"><div class="n">${esc(baseName(f))}</div><div class="p mono">${esc(f)}</div></span></button>`).join('') : '';
}

function startInFolder(folder) {
  if (!folder) return;
  closePages();
  stopTailing();
  state.current = null;
  state.draftFolder = folder;
  state.draftRepoList = [];
  state.draftRepos = [];
  $('#thread').innerHTML = '';
  showWelcome(true);
  setRunning(false);
  renderCodeChrome();
  renderArchiveBar();
  renderSidebar();
  $('#input').focus({ preventScroll: true });
  askReposForDraft(folder);
}

let newProjectParent = '';
let projectsRoot = '';
function paintProjectWhere() {
  const where = newProjectParent || projectsRoot;
  $('#projectMsg').textContent = where ? `建在 ${where} 里，是一个空文件夹（带 git，右边可以随时提交一版）。` : '';
}

async function openNewProject() {
  if (state.live) return toast('正在做事时不能换项目');
  if (!projectsRoot) { try { projectsRoot = (await api('GET', '/api/projects/root')).root; } catch { /* 显示不了位置也能建 */ } }
  newProjectParent = '';
  $('#projectForm').pname.value = '';
  paintProjectWhere();
  $('#projectDlg').showModal();
  $('#projectForm').pname.focus();
}

async function pickAndStart() {
  const [f] = await vela.pickFolder();
  if (f) startInFolder(f);
}

function setMode(mode) {
  if (mode === state.mode) return;
  state.mode = mode;
  try { localStorage.setItem(MODE_KEY, mode); } catch { /* 记不住就每次从聊天开始 */ }
  state.search = '';
  $('#searchInput').value = '';
  state.archivedView = false;
  state.archivedCount = 0;
  exitBatch(false);
  state.draftFolder = '';
  state.sessions = [];
  newChat();
  refreshSessions();
}

async function openSession(id) {
  closePages(); // 从「它记得的」/ 设置那页点进对话：先回到对话区
  if (state.current?.id === id && !state.live) return;
  if (state.current?.id !== id) flushTalkMemory(state.current);
  stopTailing();
  let s;
  try { s = await api('GET', `/api/sessions/${id}`); } catch (e) { return toast(e.message); }
  const targetMode = VALID_MODES.has(s.mode) ? s.mode : 'chat';
  if (targetMode !== state.mode) { // 从搜索结果、原对话跳转等点进另一种模式的对话
    state.mode = targetMode;
    try { localStorage.setItem(MODE_KEY, state.mode); } catch { /* 同上 */ }
    refreshSessions();
  }
  state.current = s;
  state.draftFolder = '';
  state.draftGroupId = '';
  state.draftIncognito = false;
  const thread = $('#thread');
  thread.innerHTML = '';
  if (!s.turns.length && s.meta?.handoff?.context) {
    const h = s.meta.handoff;
    const hint = document.createElement('div');
    hint.className = 'handoff-empty';
    hint.innerHTML = `${icon('spark')}<div><b>已带入对话「${esc(h.from_title || '之前的对话')}」的讨论内容</b><p class="muted">${s.mode === 'code'
      ? '直接告诉我按这个方案改哪块代码，或者先让我检查一下相关文件。'
      : '直接告诉我要做成什么文件、怎么整理，或者交给它继续办。'}</p></div>`;
    thread.append(hint);
  } else {
    for (const t of s.turns) {
      if (s.running && t.id === s.running.turn_id) continue;
      thread.append(...renderStaticTurn(t));
    }
  }
  showWelcome(false);
  renderChips();
  renderCodeChrome();
  renderArchiveBar();
  renderDraftGroup();
  renderSidebar();
  if (s.running) {
    const t = s.turns.find((x) => x.id === s.running.turn_id);
    if (t) thread.append(userBubble(t.user_text, t.attach_label, t.id, t.images));
    tailTurn(s.running.turn_id, t ? t.started_at * 1000 : Date.now());
  } else setRunning(false);
  scrollToEnd(true);
  if (state.search) markHits(state.search);
}

// ---------- 回复下面的操作：复制 / 重新做 / 改了重发 ----------
$('#thread').addEventListener('click', async (e) => {
  const v = e.target.closest('[data-view]');
  if (v) { e.preventDefault(); return viewFile(v.dataset.view, { hints: collectPathHints(v) }); }
  const src = e.target.closest('[data-src]');
  if (src) { e.preventDefault(); return openWeb(src.dataset.src); }
  const cp = e.target.closest('[data-copy]');
  if (cp) return copyTurn(cp);
  const cpc = e.target.closest('[data-copy-code]');
  if (cpc) return copyCode(cpc);
  const redo = e.target.closest('[data-redo]');
  if (redo) return redoTurn(redo.dataset.redo);
  const big = e.target.closest('.u-imgs img');
  if (big) return big.classList.toggle('big');
  const ed = e.target.closest('[data-edit]');
  if (ed) return startEdit(ed.closest('.u-msg'));
  if (e.target.closest('[data-settings]')) return openSettings('model');
  if (e.target.closest('[data-continue]')) return send('继续');
});

async function handoffSession(sid, targetMode) {
  if (state.live) return toast('正在回复，等这一轮说完再转');
  if (!sid) return;
  let folder = '';
  if (targetMode === 'code') {
    const picked = await vela.pickFolder();
    folder = picked?.[0] || '';
    if (!folder) return;
  }
  try {
    const s = await api('POST', `/api/sessions/${sid}/handoff`, { target_mode: targetMode, folder });
    await openSession(s.id);
    toast(targetMode === 'code' ? '已带入对话内容，切到代码模式' : '已带入对话内容，切到通用模式');
    $('#input').focus({ preventScroll: true });
  } catch (e) { toast(e.message); }
}

async function copyCode(btn) {
  const pre = btn.closest('.code-block')?.querySelector('pre');
  if (!pre) return;
  const text = pre.textContent || '';
  let ok = false;
  if (vela.copy) ok = await vela.copy(text);
  else if (navigator.clipboard?.writeText) ok = await navigator.clipboard.writeText(text).then(() => true, () => false);
  if (!ok) return toast('没复制上，选中代码按 Ctrl C 试试');
  const lbl = $('span', btn);
  const svg = btn.querySelector('svg');
  if (svg) svg.innerHTML = IC.check;
  if (lbl) lbl.textContent = '已复制';
  clearTimeout(btn._cpTimer);
  btn._cpTimer = setTimeout(() => {
    if (svg) svg.innerHTML = IC.copy;
    if (lbl) lbl.textContent = '复制';
  }, 1600);
}

async function copyTurn(btn) {
  const t = state.current?.turns?.find((x) => x.id === btn.dataset.copy);
  const c = t ? turnCopyContent(t.display || {}) : null;
  const m = btn.closest('.a-turn')?.querySelector('.md');
  if (!c && !m) return;
  let ok = false;
  if (c) ok = await vela.copy?.(c.text, c.html);
  else {
    const clone = m.cloneNode(true);
    for (const b of clone.querySelectorAll('.code-bar')) b.remove();
    ok = await vela.copy?.(clone.innerText.trim(), clone.innerHTML);
  }
  if (!ok) return toast('没复制上，选中文字按 Ctrl C 试试');
  const lbl = $('span', btn);
  btn.querySelector('svg').innerHTML = IC.check;
  lbl.textContent = '已复制';
  setTimeout(() => { btn.querySelector('svg').innerHTML = IC.copy; lbl.textContent = '复制'; }, 1600);
}

// 复制的是这一轮回复本身，按显示顺序：计划清单 → 正文 → 提问 / 计划卡片（选项写成列表，不带按钮文字）。
// 步骤里的命令和输出是过程，不放进来
function turnCopyContent(d) {
  const text = [];
  const html = [];
  const list = (tag, items) => `<${tag}>${items.map((x) => `<li>${esc(x)}</li>`).join('')}</${tag}>`;
  if (d.plan?.length) {
    text.push('计划：\n' + d.plan.map((x, i) => `${i + 1}. ${x.text}${x.status === 'done' ? '（已完成）' : ''}`).join('\n'));
    html.push('<p>计划：</p>' + list('ol', d.plan.map((x) => x.text + (x.status === 'done' ? '（已完成）' : ''))));
  }
  if (d.text) {
    const m = document.createElement('div');
    m.innerHTML = md(d.text);
    // innerText 只在挂进文档时按版面算（表格才是制表符分隔），量完就拿掉
    m.style.cssText = 'position:fixed;left:-99999px;top:0;white-space:normal';
    document.body.append(m);
    text.push(m.innerText.trim());
    m.remove();
    html.push(m.innerHTML);
    // 正文里标了 [1] 的，贴到别处也得知道 [1] 是哪一页
    const cited = (d.sources || []).filter((x) => x.cited);
    if (cited.length) {
      text.push('来源：\n' + cited.map((x) => `[${x.n}] ${x.title || x.host} ${x.url}`).join('\n'));
      html.push('<p>来源：</p>' + cited.map((x) => `<p>[${x.n}] <a href="${esc(x.url)}">${esc(x.title || x.host)}</a></p>`).join(''));
    }
  }
  const q = d.question;
  if (q?.kind === 'plan') {
    const steps = (q.steps || []).map((x) => `${x.title}${x.detail ? `：${x.detail}` : ''}`);
    const head = q.summary || q.question || '';
    text.push([head, ...steps.map((x, i) => `${i + 1}. ${x}`)].filter(Boolean).join('\n'));
    html.push((head ? `<p>${esc(head)}</p>` : '') + list('ol', steps));
  } else if (q) {
    const head = q.question || (typeof q === 'string' ? q : '');
    const opts = q.options || [];
    text.push([head, ...opts.map((o, i) => `${i + 1}. ${o}`)].filter(Boolean).join('\n'));
    html.push((head ? `<p>${esc(head)}</p>` : '') + (opts.length ? list('ol', opts) : ''));
  }
  const t = text.filter(Boolean).join('\n\n');
  return t ? { text: t, html: html.join('') } : null;
}

// 从某一轮重来：核心截掉这一轮和之后的对话（可选把文件退回），再把话重新发一遍
async function rewindAndSend(turnId, text, undoFiles) {
  if (state.live) return toast('正在做事，等它做完或先停下');
  const sid = state.current?.id;
  if (!sid) return;
  // 这一轮贴过图的话，重来时图跟着这句话一起再发（文件在核心里，截掉对话不删它们）
  const n = state.current.turns?.find((x) => x.id === turnId)?.images || 0;
  const images = (await Promise.all([...Array(n)].map((_, i) => turnImageData(turnId, i)))).filter(Boolean);
  let r;
  try {
    r = await api('POST', `/api/sessions/${sid}/rewind`, { turn_id: turnId, undo_files: undoFiles });
  } catch (e) { return toast(e.message); }
  state.current = null;
  await openSession(sid);
  if (r.kept?.length) toast(`这几个文件没退回（之后又被改过，或者动的文件太多没留副本）：${r.kept.join('、')}`, 7000);
  else if (r.restored) toast(`已把改过的 ${r.restored} 个文件退回去`);
  await send(text, images);
}

async function turnImageBlob(turnId, i) {
  try {
    const r = await fetch(`${core.base}/api/turns/${turnId}/images/${i}`, { headers: { 'x-vela-token': core.token } });
    return r.ok ? await r.blob() : null;
  } catch { return null; }
}
async function turnImageUrl(turnId, i) {
  const b = await turnImageBlob(turnId, i);
  return b ? URL.createObjectURL(b) : '';
}
async function turnImageData(turnId, i) {
  const b = await turnImageBlob(turnId, i);
  return b ? blobToDataUrl(b) : '';
}
function blobToDataUrl(b) {
  return new Promise((res) => {
    const fr = new FileReader();
    fr.onload = () => res(String(fr.result || ''));
    fr.onerror = () => res('');
    fr.readAsDataURL(b);
  });
}

function redoTurn(turnId) {
  const t = state.current?.turns?.find((x) => x.id === turnId);
  if (t) rewindAndSend(t.id, t.user_text, true);
}

function startEdit(bubble) {
  if (state.live) return toast('正在做事，等它做完或先停下');
  const turns = state.current?.turns || [];
  const t = turns.find((x) => x.id === bubble?.dataset.turn);
  if (!t || bubble.querySelector('.u-editbox')) return;
  const later = turns.filter((x) => x.seq >= t.seq);
  const nFiles = later.filter((x) => !x.undone).reduce((n, x) => n + ((x.display || {}).files || []).length, 0);
  const box = document.createElement('div');
  box.className = 'u-editbox';
  box.innerHTML = `<textarea rows="3" aria-label="改这句话"></textarea>
    ${later.length > 1 ? `<p class="u-edit-note">这句后面的 ${later.length - 1} 轮对话会一起换掉。</p>` : ''}
    <div class="u-edit-bar">
      ${nFiles ? `<label><input type="checkbox" data-undo checked> 同时把它改过的 ${nFiles} 个文件退回去</label>` : ''}
      <span class="spacer"></span>
      <button class="btn btn-sec btn-sm" data-cancel>取消</button>
      <button class="btn btn-pri btn-sm" data-go>重新发</button>
    </div>`;
  const ta = $('textarea', box);
  ta.value = t.user_text;
  bubble.classList.add('editing');
  bubble.append(box);
  ta.focus();
  ta.setSelectionRange(ta.value.length, ta.value.length);
  const close = () => { box.remove(); bubble.classList.remove('editing'); };
  const go = () => {
    const text = ta.value.trim();
    if (!text) return;
    rewindAndSend(t.id, text, !!$('[data-undo]', box)?.checked);
  };
  $('[data-cancel]', box).addEventListener('click', close);
  $('[data-go]', box).addEventListener('click', go);
  ta.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); go(); }
    if (e.key === 'Escape') { e.preventDefault(); close(); }
    e.stopPropagation();
  });
}

// 从搜索结果点进来：把命中的字标出来，滚到第一处。长对话里不标的话，等于让人再自己找一遍
function markHits(q) {
  q = (q || '').trim();
  if (!q) return;
  const ql = q.toLowerCase();
  const roots = document.querySelectorAll('#thread .md, #thread .u-text');
  let first = null;
  for (const root of roots) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const n of nodes) {
      const text = n.nodeValue;
      let i = text.toLowerCase().indexOf(ql);
      if (i < 0) continue;
      const frag = document.createDocumentFragment();
      let last = 0;
      while (i >= 0) {
        frag.append(text.slice(last, i));
        const m = document.createElement('mark');
        m.className = 'hit';
        m.textContent = text.slice(i, i + q.length);
        frag.append(m);
        first = first || m;
        last = i + q.length;
        i = text.toLowerCase().indexOf(ql, last);
      }
      frag.append(text.slice(last));
      n.replaceWith(frag);
    }
  }
  if (first) first.scrollIntoView({ block: 'center' });
}

function scrollToEnd(force = false) {
  const sc = $('#scroller');
  const near = sc.scrollHeight - sc.scrollTop - sc.clientHeight < 160;
  if (force || near) sc.scrollTop = sc.scrollHeight;
}

// ---------- 渲染一轮 ----------
// images：实时发出的是 data URL 数组；重新打开的对话是张数，按需从核心取
function userBubble(text, attach, turnId, images) {
  const el = document.createElement('div');
  el.className = 'u-msg';
  const isFile = attach && /\.[A-Za-z0-9]{1,5}$/.test(attach);
  el.innerHTML = (attach ? `<div class="u-attach">${icon(isFile ? 'file' : 'folder')}${esc(attach)}</div>` : '') + `<span class="u-text">${esc(text)}</span>`;
  const n = Array.isArray(images) ? images.length : (images || 0);
  if (n) {
    const row = document.createElement('div');
    row.className = 'u-imgs';
    for (let i = 0; i < n; i++) {
      const img = document.createElement('img');
      img.alt = `贴的图 ${i + 1}`;
      img.title = '点一下放大 / 缩回';
      if (Array.isArray(images)) img.src = images[i];
      else turnImageUrl(turnId, i).then((u) => { if (u) img.src = u; });
      row.append(img);
    }
    el.prepend(row);
  }
  if (turnId) {
    el.dataset.turn = turnId;
    el.insertAdjacentHTML('beforeend', `<button class="u-edit icon-btn" data-edit aria-label="改这句话重新发" title="改这句话，从这里重来">${icon('edit')}</button>`);
  }
  return el;
}

function fmtTokens(u) {
  if (!u) return null;
  const p = Number(u.prompt || 0);
  const c = Number(u.completion || 0);
  const total = p + c;
  if (!total) return null;
  const short = total >= 1000 ? `${(total / 1000).toFixed(total >= 10000 ? 0 : 1)}k` : String(total);
  const cached = u.cached != null ? `（缓存命中 ${Number(u.cached).toLocaleString()}）` : '';
  return { label: `${short} tokens`, title: `输入 ${p.toLocaleString()}${cached} · 输出 ${c.toLocaleString()}` };
}

// 每轮回复下面的一排：复制（纯文字 + 表格格式，粘进 Excel 是一格一格的）、最后一轮可以「重新做」
function turnActions(t, last) {
  const el = document.createElement('div');
  el.className = 'turn-acts';
  const d = t.display || {};
  const n = (d.files || []).length && !t.undone ? d.files.length : 0;
  const failed = t.status === 'error';
  const halfway = t.status === 'interrupted' || t.status === 'cancelled';
  const talk = isTalk();
  const tok = fmtTokens(d.usage);
  el.innerHTML = (d.text || d.question || d.plan?.length ? `<button class="act" data-copy="${t.id}" title="复制这段回复">${icon('copy')}<span>复制</span></button>` : '')
    + (last ? `<button class="act" data-redo="${t.id}" title="${n ? `先把这次改的 ${n} 个文件退回去，再按原话重新做一遍` : talk ? '按原话重新生成一遍' : '按原话重新做一遍'}">${icon('redo')}<span>${failed ? '再试一次' : talk ? '重新生成' : '重新做'}</span></button>` : '')
    // 做到一半停了：接着做，不推倒重来（「重新做」会先把已经改好的退回去）
    + (last && halfway ? `<button class="act" data-continue>${icon('right')}<span>接着做</span></button>` : '')
    // 连不上模型 / 密钥不对：问题在设置里，按钮就放在出错的地方
    + (last && failed && /连不上模型|拒绝了访问|设置/.test(d.error || '') ? `<button class="act" data-settings>${icon('edit')}<span>打开设置</span></button>` : '')
    + (tok ? `<span class="turn-usage mono" title="${esc(tok.title)}">${esc(tok.label)}</span>` : '');
  return el;
}

// 三步以上的活模型会先列计划、做一项勾一项：清单本身就是进度，不再在步骤里重复「更新了计划」
function planBlock(items) {
  const el = document.createElement('div');
  el.className = 'plan';
  paintPlan(el, items);
  return el;
}

function paintPlan(el, items) {
  const done = items.filter((x) => x.status === 'done').length;
  const MK = { done: '✓', doing: '▸', todo: '○' };
  el.innerHTML = `<div class="plan-h">计划 ${done}/${items.length}</div><ul>${items.map((x) =>
    `<li class="${x.status}"><span class="mk" aria-hidden="true">${MK[x.status] || '○'}</span><span>${esc(x.text)}</span></li>`).join('')}</ul>`;
}

function stepsBlock(steps, summary) {
  steps = steps.filter((s) => s.kind !== 'plan');
  const wrap = document.createElement('div');
  if (!steps.length) return wrap;
  wrap.innerHTML = `<button class="step steps-toggle" aria-expanded="false">${icon('right')}<span class="lbl">${esc(summary)}</span></button>
    <div class="steps-list" hidden></div>`;
  const list = $('.steps-list', wrap);
  for (const s of steps) list.append(stepLine(s));
  const btn = $('.steps-toggle', wrap);
  btn.addEventListener('click', () => {
    const open = list.hidden;
    list.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
    btn.querySelector('svg').innerHTML = open ? IC.down : IC.right;
  });
  return wrap;
}

// 步骤的说法跟着它的状态走：工具的 label 是过去时（「改了 预算.xlsx」），进行中、等确认、被拒时照搬就成了
// 「还没同意就说改了」
function stepText(s) {
  if (s.phase === 'pending') return ongoing(s.label).replace(/^正在/, '准备') + '（等你确认）';
  if (s.phase === 'denied') return ongoing(s.label).replace(/^正在/, '没') + '（你没同意）';
  if (s.phase === 'running') return ongoing(s.label);
  return s.label;
}

// 一步的思考：收起时一行「想了 N 秒」，点开看全文（和 dsh 一样不进最终回复）
function thinkLine(s) {
  const el = document.createElement('div');
  el.className = 'step-think';
  el.innerHTML = `<button class="step think-toggle" aria-expanded="false">${icon('right')}<span>${esc(s.label)}</span></button><div class="think-body" hidden></div>`;
  const btn = $('.think-toggle', el);
  const body = $('.think-body', el);
  btn.addEventListener('click', () => {
    const open = body.hidden;
    if (open && !body.textContent) body.textContent = s.text || '';
    body.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
    btn.querySelector('svg').innerHTML = open ? IC.down : IC.right;
  });
  return el;
}

// 「改了 登录.html」「改了 预算.xlsx」里的文件名做成能点的（做成了的就能点：可预览的预览，其余定位到文件夹）
function fileLinked(s) {
  const text = esc(stepText(s));
  const name = s.path ? s.path.split(/[\\/]/).pop() : '';
  if (!name || s.ok === false || (s.phase && s.phase !== 'done')) return text;
  const en = esc(name);
  const k = text.lastIndexOf(en);
  if (k < 0) return text;
  return `${text.slice(0, k)}<button class="flink" data-view="${esc(s.path)}" title="${viewTitle(name)}">${en}</button>${text.slice(k + en.length)}`;
}

function stepLine(s) {
  if (s.kind === 'think') return thinkLine(s);
  const el = document.createElement('div');
  el.className = 'step' + (s.ok === false ? ' fail' : '');
  const cmd = s.kind === 'exec' && /^运行 /.test(s.label) ? s.label.slice(3) : '';
  const tail = s.term && s.term.code !== 0 ? (s.term.code == null ? '已终止' : `退出码 ${s.term.code}`) : '没成';
  const verb = s.phase === 'pending' ? '准备运行' : s.phase === 'denied' ? '没运行' : s.phase === 'running' ? '正在运行' : '运行';
  el.innerHTML = (cmd ? `${verb} <span class="cmd" title="${esc(cmd)}">${esc(cmd)}</span>` : fileLinked(s))
    + (s.ok === false ? ` <span class="pill pill-no">${tail}</span>` : '');
  if (s.phase === 'running' && s.live != null) {
    // 跑着的命令：底下一行实时显示跑了多久、最新一行输出，一眼看出它在动
    const wrap = document.createElement('div');
    wrap.className = 'step-group';
    const row = document.createElement('div');
    row.className = 'step step-sub running';
    row.innerHTML = `<span class="sub-title">${fmtSecs(s.secs || 0)}</span><span class="sub-line mono">${esc(s.live || '（还没有输出）')}</span>`;
    wrap.append(el, row);
    return wrap;
  }
  if (!s.subs?.length) return el;
  // explore 派出去的子任务：每件一行，跑着的时候实时刷新在查什么
  const wrap = document.createElement('div');
  wrap.className = 'step-group';
  wrap.append(el);
  for (const sub of s.subs) {
    const row = document.createElement('div');
    row.className = 'step step-sub' + (sub.ok === false ? ' fail' : '') + (sub.done ? '' : ' running');
    row.innerHTML = `<span class="sub-title">${esc(sub.title)}</span><span class="sub-line">${esc(sub.line || '')}</span>`;
    wrap.append(row);
  }
  return wrap;
}

// 代码模式不画文件卡：改动在右侧面板里看
function changedRow(turn) {
  const files = turn.display?.files || [];
  const el = document.createElement('div');
  if (!files.length) return el;
  el.className = 'changed-row' + (turn.undone ? ' is-undone' : '');
  el.innerHTML = turn.undone
    ? `<span class="pill pill-no">已撤销</span><span>这一轮改的 ${files.length} 个文件已经退回</span>`
    : `<span class="changed-info">${icon('diff')}<span>改了 <b>${files.length}</b> 个文件</span></span><button class="btn btn-sm changed-btn" title="在右边的改动面板里找到这一轮改的文件"><span>看改动</span>${icon('right')}</button>`;
  $('button', el)?.addEventListener('click', () => { openPanel(); focusFiles(files.map((f) => f.path)); });
  return el;
}

function fileCards(turn) {
  const d = turn.display || {};
  const files = d.files || [];
  const wrap = document.createElement('div');
  wrap.style.cssText = 'display:flex;flex-direction:column;gap:8px';
  if (!files.length) return wrap;
  const single = files.length === 1;
  // 一轮动了很多文件（整理文件夹）：先给 3 张，其余收起来，不让卡片铺满一屏
  const SHOW = files.length > 4 ? 3 : files.length;
  let moreBox = null;
  for (const [i, f] of files.entries()) {
    const canPreview = PREVIEWABLE.test(f.path);
    const canOpen = OPENABLE_EXT.test(f.path);
    const acts = turn.undone ? '' : canPreview
      ? '<button class="btn btn-pri" data-open>预览</button><button class="btn btn-sec" data-show>在文件夹中显示</button>'
      : canOpen
        ? '<button class="btn btn-pri" data-open>打开</button><button class="btn btn-sec" data-show>在文件夹中显示</button>'
        : '<button class="btn btn-pri" data-show>在文件夹中显示</button>';
    const undoBtn = single && d.undoable && !turn.undone ? `<button class="btn btn-sec" data-undo>${icon('undo')}撤销这次</button>` : '';
    const allActs = `${acts}${undoBtn}`;
    const card = document.createElement('div');
    card.className = 'file-card' + (turn.undone ? ' undone' : '');
    card.innerHTML = `<div class="file-ic" aria-hidden="true">${icon('file')}</div>
      <div class="file-body"><div class="file-name" title="${esc(f.path)}">${esc(f.name)}</div><div class="file-meta">${esc(turn.undone ? '已撤销' : f.meta)}</div></div>
      ${allActs ? `<div class="file-acts">${allActs}</div>` : ''}`;
    $('[data-open]', card)?.addEventListener('click', () => viewFile(f.path, { preferOpen: !canPreview }));
    $('[data-show]', card)?.addEventListener('click', async () => {
      const ok = await vela?.showInFolder?.(f.path);
      if (ok === false) toast('找不到这个文件，可能已经挪走或删掉了');
    });
    if (i < SHOW) { wrap.append(card); continue; }
    if (!moreBox) {
      moreBox = document.createElement('div');
      moreBox.style.cssText = 'display:flex;flex-direction:column;gap:8px';
      moreBox.hidden = true;
      const btn = document.createElement('button');
      btn.className = 'btn btn-sec btn-sm';
      btn.style.alignSelf = 'flex-start';
      btn.textContent = `还有 ${files.length - SHOW} 个文件`;
      btn.addEventListener('click', () => { moreBox.hidden = false; btn.remove(); });
      wrap.append(btn, moreBox);
    }
    moreBox.append(card);
  }
  if (!single && d.undoable && !turn.undone) {
    const row = document.createElement('div');
    row.className = 'undo-row';
    row.innerHTML = `<button class="btn btn-sec btn-sm" data-undo>${icon('undo')}撤销这次的 ${files.length} 处改动</button>`;
    wrap.append(row);
  }
  for (const b of wrap.querySelectorAll('[data-undo]')) b.addEventListener('click', () => undoTurn(turn, wrap));
  return wrap;
}

async function undoTurn(turn, wrap) {
  try {
    const r = await api('POST', `/api/turns/${turn.id}/undo`);
    const parts = [];
    if (r.restored?.length) parts.push(`退回了 ${r.restored.length} 个文件`);
    if (r.moved_back?.length) parts.push(`${r.moved_back.length} 个文件挪回了原位置`);
    if (r.removed?.length) parts.push(`新建的 ${r.removed.length} 个文件已挪走（没删，收在 轻舟 自己的回收区里）`);
    if (r.skipped?.length) parts.push(`${r.skipped.length} 个没动（${r.skipped[0].reason}）`);
    toast(parts.length ? `已撤销：${parts.join('，')}` : '没有需要撤销的');
    if (r.restored?.length || r.removed?.length || r.moved_back?.length) {
      turn.undone = true;
      wrap.replaceWith(fileCards(turn));
    }
  } catch (e) { toast(e.message); }
}

function planCard(q, interactive) {
  const el = document.createElement('div');
  el.className = 'ask plan-card';
  const dis = interactive ? '' : 'disabled';
  el.innerHTML = `<div class="ask-q">${esc(q.summary || q.question)}</div>` +
    `<ol class="pc-steps">${(q.steps || []).map((x) => `<li><div>${esc(x.title)}</div>${x.detail ? `<div class="muted pc-d">${esc(x.detail)}</div>` : ''}</li>`).join('')}</ol>` +
    ((q.repos || []).length ? `<div class="pc-repos">要改的仓库：${q.repos.map((r) => `<span class="mono">${esc(r.name)}</span>${r.writable ? '' : '<span class="pill pill-no">现在只读，批准后开成可改</span>'}`).join('')}</div>` : '') +
    `<div class="ask-opts"><button class="btn btn-pri" data-act="go" ${dis}>按计划执行</button><button class="btn btn-sec" data-act="edit" ${dis}>提修改意见</button></div>`;
  if (!interactive) return el;
  const btns = el.querySelectorAll('.ask-opts .btn');
  el.querySelector('[data-act=go]').addEventListener('click', async () => {
    btns.forEach((x) => { x.disabled = true; });
    const need = (q.repos || []).filter((r) => !r.writable).map((r) => r.name);
    if (need.length && state.current) {
      try {
        const r = await api('POST', `/api/sessions/${state.current.id}/repos`, { add: need });
        state.current.repos = r.repos;
        state.current.scope = r.scope;
        renderCodeChrome();
      } catch (e) { btns.forEach((x) => { x.disabled = false; }); return toast(e.message); }
    }
    // 计划原文跟着批准一起发：下一轮模型翻历史找计划并不可靠（回放里它以为记录截断了，只照半份计划做）
    const lines = (q.steps || []).map((x, i) => `${i + 1}. ${x.title}${x.detail ? `：${x.detail}` : ''}`);
    send(`按这个计划执行\n\n${q.summary || ''}\n${lines.join('\n')}`);
  });
  el.querySelector('[data-act=edit]').addEventListener('click', () => {
    const input = $('#input');
    input.value = '计划要调整：';
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  });
  return el;
}

function askBlock(q, interactive) {
  if (q.kind === 'plan') return planCard(q, interactive);
  const el = document.createElement('div');
  el.className = 'ask';
  el.innerHTML = `<div class="ask-q">${esc(q.question)}</div>` + (q.options?.length ? `<div class="ask-opts">${q.options.map((o) =>
    `<button class="btn btn-sec" ${interactive ? '' : 'disabled'}>${esc(o)}</button>`).join('')}</div>` : '');
  if (interactive) {
    el.querySelectorAll('.ask-opts .btn').forEach((b) => b.addEventListener('click', () => {
      el.querySelectorAll('.ask-opts .btn').forEach((x) => { x.disabled = true; });
      send(b.textContent);
    }));
  }
  return el;
}

const STATUS_LINE = {
  denied: ['没改', '文件保持原样。要换个做法就直接说。'],
  cancelled: ['已停下', '做到一半停下了。改过的文件可以用上面的「撤销这次」退回。'],
  interrupted: ['中断了', '上次助手被关掉时这一轮还没做完。'],
};

function renderStaticTurn(t, { lastTurn = false } = {}) {
  const d = t.display || {};
  const out = [userBubble(t.user_text, t.attach_label, t.id, t.images)];
  const a = document.createElement('div');
  a.className = 'a-turn';
  a.append(stepsBlock(d.steps || [], d.summary || ''));
  if (d.plan?.length) a.append(planBlock(d.plan));
  if (d.text) {
    const m = document.createElement('div');
    m.className = 'md';
    m.innerHTML = mdView(d.text, d.sources);
    a.append(m);
  }
  if (d.sources?.length) a.append(sourcesRow(d.sources));
  if (d.question) a.append(askBlock(d.question, lastTurn || isLastTurn(t)));
  a.append(isCode() ? changedRow(t) : fileCards(t));
  if (d.error) a.append(errLine(d.error));
  const st = t.status === 'denied' && d.denied?.deny_pill ? [d.denied.deny_pill, d.denied.deny_text] : STATUS_LINE[t.status];
  if (st && !(t.status === 'cancelled' && d.text)) a.append(pillLine(st[0], st[1]));
  if (t.status !== 'running') a.append(turnActions(t, lastTurn || isLastTurn(t)));
  out.push(a);
  return out;
}

function isLastTurn(t) {
  const ts = state.current?.turns || [];
  return ts.length && ts[ts.length - 1].id === t.id;
}

function pillLine(pill, text, ok = false) {
  const el = document.createElement('div');
  el.className = 'step';
  el.innerHTML = `<span class="pill ${ok ? 'pill-ok' : 'pill-no'}">${esc(pill)}</span>${esc(text)}`;
  return el;
}

function errLine(msg) {
  const el = document.createElement('div');
  el.className = 'err';
  el.innerHTML = `<span class="pill pill-no">没做成</span><span>${esc(msg)}</span>`;
  return el;
}

// ---------- 进行中的一轮 ----------
class LiveTurn {
  constructor(el) {
    this.el = el;
    this.steps = [];
    this.text = '';
    this.stepsEl = document.createElement('div');
    this.stepsEl.innerHTML = `<button class="step steps-toggle" aria-expanded="false" hidden>${icon('right')}<span class="lbl"></span></button><div class="steps-list" hidden></div>`;
    const btn = $('.steps-toggle', this.stepsEl);
    const list = $('.steps-list', this.stepsEl);
    btn.addEventListener('click', () => {
      const open = list.hidden;
      list.hidden = !open;
      btn.setAttribute('aria-expanded', String(open));
      btn.querySelector('svg').innerHTML = open ? IC.down : IC.right;
    });
    this.planEl = null;
    this.mdEl = document.createElement('div');
    this.mdEl.className = 'md';
    this.extra = document.createElement('div');
    this.extra.style.cssText = 'display:flex;flex-direction:column;gap:10px';
    el.append(this.stepsEl, this.mdEl, this.extra);
    this.renderPending = false;
  }

  setStepLabel() {
    const btn = $('.steps-toggle', this.stepsEl);
    if (!this.steps.length) return;
    btn.hidden = false;
    const real = this.steps.filter((x) => x.kind !== 'think'); // 「想了 N 秒」不算一步，也不当标题
    const last = real[real.length - 1] || this.steps[this.steps.length - 1];
    $('.lbl', btn).textContent = stepText(last) + (real.length > 1 ? `（共 ${real.length} 步）` : '');
  }

  setPhase(id, phase) {
    const s = this.steps.find((x) => x.id === id);
    if (!s || s.phase === phase) return;
    s.phase = phase;
    s.el.replaceWith((s.el = stepLine(s)));
    this.setStepLabel();
  }

  // 正在想：步骤上方一行，只显示最新那一行，一行一行闪过；想完收进步骤列表
  paintThink() {
    if (this.thinkPending) return;
    this.thinkPending = true;
    requestAnimationFrame(() => {
      this.thinkPending = false;
      const lines = this.thinkText.split('\n').map((x) => x.trim()).filter(Boolean);
      if (!lines.length) return;
      if (!this.thinkEl) {
        this.thinkEl = document.createElement('div');
        this.thinkEl.className = 'think-live';
        this.thinkEl.innerHTML = '<span class="tl-tag">思考</span><span class="tl-line"></span>';
        this.mdEl.before(this.thinkEl);
      }
      let line = lines[lines.length - 1];
      if (line.length > 160) line = '…' + line.slice(-160);
      const el = $('.tl-line', this.thinkEl);
      el.textContent = line;
      if (lines.length !== this.thinkLines) { // 换了一行：重新淡入一次
        this.thinkLines = lines.length;
        el.classList.remove('flash');
        void el.offsetWidth;
        el.classList.add('flash');
      }
      scrollToEnd();
    });
  }

  dropThink() {
    this.thinkEl?.remove();
    this.thinkEl = null;
    this.thinkText = '';
    this.thinkLines = 0;
  }

  dropDraft() {
    this.draftEl?.remove();
    this.draftEl = null;
  }

  paintText() {
    if (this.renderPending) return;
    this.renderPending = true;
    requestAnimationFrame(() => {
      this.renderPending = false;
      this.mdEl.innerHTML = mdView(this.text);
      this.mdEl.classList.toggle('cursor', !!this.text);
      scrollToEnd();
    });
  }

  on(ev) {
    switch (ev.type) {
      case 'step':
        this.dropDraft();
        this.dropThink();
        this.thinking = ev.n === 1 ? '正在想' : '正在想下一步';
        status(this.thinking + '…', ev.n);
        break;
      case 'thinking':
        status(`${this.thinking || '正在想'}…（已想 ${ev.chars.toLocaleString()} 字）`);
        if (ev.delta) { this.thinkText = (this.thinkText || '') + ev.delta; this.paintThink(); }
        break;
      case 'thinking_end': {
        this.dropThink();
        const s = { id: ev.id, kind: 'think', label: ev.label, text: ev.text, ok: true };
        this.steps.push(s);
        s.el = stepLine(s);
        $('.steps-list', this.stepsEl).append(s.el);
        this.setStepLabel();
        break;
      }
      case 'drafting': {
        // 模型在生成工具参数（整份文档、一大段代码）：参数收齐前没有 tool_start，不报就是一段空白
        const what = ongoing(ev.label).trim() || (ev.kind === 'write' ? '正在准备修改' : '正在准备下一步');
        // 字数要先有一点再报：「已写 0 字」停在那儿几十秒（模型常把参数攒着一次吐出来），看着像卡死
        const line = ev.chars >= 50 ? `${what}… 已写 ${ev.chars.toLocaleString()} 字` : `${what}…`;
        status(line);
        if (ev.chars < 300) break; // 小参数一闪而过，不在对话里画
        if (!this.draftEl) {
          this.draftEl = document.createElement('div');
          this.draftEl.className = 'step drafting';
          this.extra.before(this.draftEl);
        }
        this.draftEl.textContent = line;
        scrollToEnd();
        break;
      }
      case 'text':
        this.text += ev.delta;
        this.paintText();
        status('正在写回复…');
        break;
      case 'text_end':
        this.dropDraft();
        // 带工具调用那一步的话是过程叙述：收进步骤列表，正文区只留最后的结论
        if (this.text.trim()) {
          const t = this.text.trim().replace(/\s+/g, ' ');
          $('.steps-list', this.stepsEl).append(stepLine({ label: t.length > 80 ? t.slice(0, 80) + '…' : t }));
        }
        this.text = '';
        this.paintText();
        break;
      case 'plan':
        if (!this.planEl) { this.planEl = planBlock(ev.items); this.mdEl.before(this.planEl); } else paintPlan(this.planEl, ev.items);
        scrollToEnd();
        break;
      case 'tool_start': {
        if (ev.desktop) this.usedDesktop = true;
        if (ev.kind === 'plan') break;
        const s = { id: ev.id, label: ev.label, kind: ev.kind, path: ev.path, ok: true, phase: 'running' };
        this.steps.push(s);
        s.el = stepLine(s);
        $('.steps-list', this.stepsEl).append(s.el);
        this.setStepLabel();
        status(ongoing(ev.label) + '…');
        break;
      }
      case 'tool_output': {
        const s = this.steps.find((x) => x.id === ev.id);
        if (!s || s.phase !== 'running') break;
        s.live = lastLine(ev.out);
        s.secs = ev.elapsed;
        s.el.replaceWith((s.el = stepLine(s)));
        status(`正在运行命令，已 ${fmtSecs(ev.elapsed)}` + (s.live ? `：${s.live.slice(0, 80)}` : '（还没有输出）'));
        if (isCode()) panelRunningTerm({ cmd: ev.cmd, cwd: ev.cwd, out: ev.out, elapsed: ev.elapsed });
        break;
      }
      case 'tool_end': {
        const s = this.steps.find((x) => x.id === ev.id);
        if (s) delete s.live;
        if (s && ev.term) s.term = ev.term;
        if (s) {
          if (!ev.ok && !ev.denied) s.ok = false;
          if (ev.label && ev.ok && !ev.denied) s.label = ev.label; // 做完才知道的说法（实际读到了第几页）
          s.phase = ev.denied ? 'denied' : 'done';
          s.el.replaceWith((s.el = stepLine(s)));
          this.setStepLabel();
        }
        if (isCode()) {
          panelRunningTerm(null);
          if (ev.term) panelLiveTerm(ev.term);
          if (ev.proc) refreshProcs();
          if (s && (s.kind === 'write' || s.kind === 'exec') && !ev.denied) schedulePanelRefresh();
        }
        break;
      }
      case 'tool_progress': {
        const s = this.steps.find((x) => x.id === ev.id);
        if (s) { s.subs = ev.subs; s.el.replaceWith((s.el = stepLine(s))); }
        const running = (ev.subs || []).filter((x) => !x.done).length;
        if (ev.status) status(ev.status); // 解析大文档的进度
        else if (running) status(`${running} 个子任务在查…`);
        break;
      }
      case 'confirm':
        if (this.usedDesktop) window.vela.win.front(); // 用户正看着被操作的软件，确认卡在 轻舟 里
        this.extra.append(this.confirmCard(ev));
        this.setPhase(ev.id, 'pending');
        status('等你确认');
        attention(this, 'confirm', ev.title.replace(/，可以吗？$/, ''), ev.id);
        scrollToEnd(true);
        break;
      case 'confirm_result': {
        paneAskDone();
        const card = this.extra.querySelector(`[data-confirm="${CSS.escape(ev.id)}"]`);
        if (card) card.replaceWith(ev.allow ? pillLine('已允许', card.dataset.title, true) : pillLine(card.dataset.denyPill, card.dataset.denyText));
        this.setPhase(ev.id, ev.allow ? 'running' : 'denied');
        vela.clearNotify?.();
        status(ev.allow ? '正在改…' : '已停下');
        break;
      }
      case 'note_applied':
        for (const n of document.querySelectorAll('.note-inline[data-state="sent"]')) {
          n.dataset.state = 'applied';
          $('.s', n).textContent = '已生效';
        }
        break;
      default:
    }
  }

  confirmCard(ev) {
    const el = document.createElement('div');
    el.className = 'confirm';
    el.dataset.confirm = ev.id;
    el.dataset.title = ev.title.replace(/，可以吗？$/, '').replace(/^要/, '');
    el.dataset.denyPill = ev.deny_pill || '没改';
    el.dataset.denyText = ev.deny_text || '文件保持原样。要换个做法就直接说。';
    // 代码模式的人看得懂命令和改动片段，直接给原文；聊天模式不出现脚本代码
    el.innerHTML = `<div class="confirm-title">${esc(ev.title)}</div>
      ${ev.items?.length ? confirmItems(ev.items) : ''}
      ${ev.body ? `<div class="confirm-body">${esc(ev.body)}</div>` : ''}
      ${isCode() && ev.detail ? `<pre class="confirm-detail">${esc(ev.detail)}</pre>` : ''}
      <div class="confirm-actions">
        <button class="btn btn-pri" data-yes>${esc(ev.allow_label || '可以，改吧')}</button>
        ${ev.always ? '' : '<button class="btn btn-sec" data-yes-session>可以，这次对话都不用再问</button>'}
        <button class="btn btn-sec" data-no>${esc(ev.deny_label || '先不要')}</button>
      </div>
      ${ev.always ? '' : '<div class="confirm-skip">输入框底下的「模式」能随时切换问不问</div>'}`;
    const decide = async (allow, remember = false) => {
      el.querySelectorAll('button').forEach((b) => { b.disabled = true; });
      try {
        await api('POST', `/api/turns/${state.live.turnId}/confirm`, { id: ev.id, allow, remember });
        if (remember && state.current?.perm === 'ask') { state.current.perm = 'auto'; renderPerm(); } // 核心那边已经切成自动
      } catch (e) {
        toast(e.message);
        el.querySelectorAll('button').forEach((b) => { b.disabled = false; });
      }
    };
    $('[data-yes]', el).addEventListener('click', () => decide(true));
    $('[data-yes-session]', el)?.addEventListener('click', () => decide(true, true));
    $('[data-no]', el).addEventListener('click', () => decide(false));
    setTimeout(() => $('[data-yes]', el).focus(), 0);
    return el;
  }
}

// 确认卡上的逐条清单（怎么整理、脚本要做什么）：说人话的，两种模式都给看。太长就收起后面的
function confirmItems(items) {
  const SHOW = 12;
  const li = (x) => `<li>${esc(x)}</li>`;
  const more = items.length > SHOW
    ? `<details><summary>还有 ${items.length - SHOW} 项</summary><ul>${items.slice(SHOW).map(li).join('')}</ul></details>` : '';
  return `<div class="confirm-items"><ul>${items.slice(0, SHOW).map(li).join('')}</ul>${more}</div>`;
}

// ---------- 叫人回来 ----------
// 等确认、要问问题、做完、出错：人不在窗口前时发系统通知；在窗口里但看着别的对话时弹一句提示。
// 同一件事只叫一次（前台跟着的这一轮和切走后在后台盯着的那份会各看到一遍）
const called = new Set();
let winFocused = true;
vela.on('win:focus', (on) => { winFocused = !!on; });
const CALL = {
  confirm: (t, x) => ['等你确认', x],
  ask: (t, x) => ['有个问题要问你', x],
  done: (t, x) => ['做完了', x],
  error: (t, x) => ['没做成', x],
};
function attention(t, kind, text, key = '') {
  const k = `${t.turnId}:${kind}:${key}`;
  if (called.has(k)) return;
  called.add(k);
  const watching = state.current?.id === t.sessionId;
  if (watching && winFocused) return;
  const [title, body] = CALL[kind](t, String(text || '').replace(/\s+/g, ' ').trim());
  // 名字现取，不用开轮时记下的：新对话开轮那一刻还没标题（核心随后才起），记下的是空的，
  // 落成「这个对话做完了」——人正看着别的对话，读起来像在说眼前这个
  const name = state.sessions?.find((s) => s.id === t.sessionId)?.title || t.title || '另一个对话';
  if (!winFocused) vela.notify?.({ title: `${title} · ${name}`, body, session: t.sessionId, kind });
  else toast(`「${name}」${title}${kind === 'done' ? '' : '，点左边的对话去看'}`, 5000);
}

// 轮次结束：问了问题 / 出错 / 做完，各叫一次。操作别的软件时窗口已经被拉回前面了，不用再叫
function attentionAtEnd(t, done) {
  if (!done || t.usedDesktop) return;
  const d = done.display || {};
  if (done.status === 'ask' && d.question) attention(t, 'ask', d.question.question || d.question);
  else if (done.status === 'error') attention(t, 'error', d.error || '出了点问题');
  // 例行任务过了试运行（前几次）之后，做完不再叫人：只在等确认、要问、出错时叫
  else if (done.status === 'done' && !t.quiet) attention(t, 'done', String(d.text || d.summary || '').replace(/[#*`|>_-]+/g, ' ').slice(0, 120));
}

// 新对话的标题由核心在这一轮跑的同时概括出来，到了就换掉侧栏里截断的原话
function onSessionTitle(t, title) {
  t.title = title;
  const s = state.sessions?.find((x) => x.id === t.sessionId);
  if (s) s.title = title;
  if (state.current?.id === t.sessionId) state.current.title = title;
  renderSidebar();
}

// 切到别的对话后，原来那一轮在后台照跑：静静跟着它的事件，只为了在要人的时候叫一声
async function watchInBackground(t, from) {
  try {
    for await (const ev of sse(`/api/turns/${t.turnId}/events?from_seq=${from}`)) {
      if (ev.type === 'session_title') onSessionTitle(t, ev.title);
      else if (ev.type === 'confirm') attention(t, 'confirm', ev.title.replace(/，可以吗？$/, ''), ev.id);
      else if (ev.type === 'done') { attentionAtEnd(t, ev); refreshSessions(); return; }
    }
  } catch { /* 核心重启之类：后台提醒尽力而为 */ }
}
vela.on('attn:open', (id) => { if (id) openSession(id); });

// 例行任务到点自己开了一个对话：侧栏里冒出来，再像切走的对话一样在后台跟着，要人时叫一声。
// 核心重启、连接断了就隔几秒重连
async function listenFeed() {
  for (;;) {
    try {
      for await (const ev of sse('/api/feed')) {
        if (ev.type === 'routine_started') {
          refreshSessions();
          watchInBackground({ turnId: ev.turn_id, sessionId: ev.session_id, title: ev.title, quiet: ev.quiet }, 0);
        } else if (ev.type === 'routine_done') refreshSessions();
        else if (ev.type === 'routine_missed') {
          syncRoutines();
          // 窗口在前台就只在侧栏顶上问；不在（收在托盘里、电脑刚醒）发系统通知
          if (!winFocused) vela.notify?.({ kind: 'missed', title: `例行任务没按时做 · ${ev.title}`, body: ev.files ? `有 ${ev.files} 份新文件还没做（来的时候 轻舟 没开），现在做吗？打开 轻舟 看看`
            : `${ev.when} 那次没做（当时 轻舟 没开），现在做吗？打开 轻舟 看看` });
        } else if (ev.type === 'talk_memory_saved') {
          if (isTalk() && ev.count > 0 && Array.isArray(ev.titles) && ev.titles.length) {
            const preview = ev.titles.slice(0, 2).join('、') + (ev.titles.length > 2 ? ` 等 ${ev.titles.length} 条` : '');
            toast(`记住了：${preview}`, {
              ms: 4500,
              actionText: '查看',
              onAction: () => openMemory('notes'),
            });
          }
        }
      }
    } catch { /* 下面等一下再连 */ }
    await new Promise((r) => setTimeout(r, 5000));
  }
}

let clockTimer = null;
function status(text, step) {
  if (!state.live) return;
  if (step) state.live.step = step;
  $('#statusText').textContent = text;
  if (state.live.step) $('#statusClock').dataset.step = state.live.step;
}

function setRunning(on) {
  window.vela?.turnRunning?.(on);
  document.body.classList.toggle('running', on);
  $('#statusBar').hidden = !on;
  $('#stopBtn').hidden = !on;
  $('#sendBtn').hidden = on;
  $('#addFiles').hidden = on || isCode();
  $('#addFolder').hidden = on || isCode();
  if (on) { $('#undoAllBtn').disabled = true; $('#commitBtn').disabled = true; } // 收尾时面板按落盘记录重画，会重新算
  $('#composerHint').textContent = on ? 'Enter 补充一句' : 'Enter 发送 · Shift Enter 换行';
  $('#input').placeholder = on ? '补充一句，它做完这一步就会看到'
    : isCode() ? `在「${baseName(currentFolder())}」里要做什么？` : (state.current ? '接着说' : '说说要做的事，或把文件、文件夹拖进来');
  clearInterval(clockTimer);
  if (on) {
    const tick = () => {
      if (!state.live) return;
      const n = $('#statusClock').dataset.step;
      $('#statusClock').textContent = `${n && isCode() ? `第 ${n} 步 · ` : ''}${fmtClock(Date.now() - state.live.startedAt)}`;
    };
    tick();
    clockTimer = setInterval(tick, 1000);
  } else {
    delete $('#statusClock').dataset.step;
  }
}

function stopTailing() {
  if (state.live) {
    state.live.abort.abort();
    state.live = null;
  }
  setRunning(false);
}

async function tailTurn(turnId, startedAt) {
  const el = document.createElement('div');
  el.className = 'a-turn';
  $('#thread').append(el);
  for (const b of document.querySelectorAll('#thread [data-redo]')) b.remove(); // 只有最后一轮能「重新做」
  const view = new LiveTurn(el);
  view.turnId = turnId;
  view.sessionId = state.current?.id;
  view.title = state.current?.title || '';
  const abort = new AbortController();
  state.live = { turnId, view, abort, startedAt, step: 0 };
  setRunning(true);
  status('正在想…');
  let done = null;
  let next = 0;
  // 流断了但这一轮没收到 done（网络抖动、核心那边的连接被关）：从断开的地方接着收，不当成结束
  for (let tries = 0; !done && tries < 5; tries++) {
    let got = false;
    try {
      for await (const ev of sse(`/api/turns/${turnId}/events?from_seq=${next}`, abort.signal)) {
        got = true;
        if (typeof ev.seq === 'number') next = ev.seq + 1;
        if (ev.type === 'done') { done = ev; break; }
        if (ev.type === 'session_title') { onSessionTitle(view, ev.title); continue; }
        view.on(ev);
      }
    } catch (e) {
      if (abort.signal.aborted) { watchInBackground(view, next); return; } // 切到别的对话了，这一轮在后台照跑
      if (tries === 4) toast(e.message);
    }
    if (abort.signal.aborted) { watchInBackground(view, next); return; }
    if (got) tries = 0;
    if (!done) await new Promise((r) => setTimeout(r, 1000));
  }
  panelRunningTerm(null);
  if (view.usedDesktop) window.vela.win.front(); // 刚在别的软件上操作完：把结果摆到用户眼前
  attentionAtEnd(view, done);
  if (state.live?.turnId !== turnId) return;
  state.live = null;
  setRunning(false);
  // 收尾：按落盘的记录重画这一轮，和重新打开对话时看到的完全一样
  try {
    const s = await api('GET', `/api/sessions/${state.current.id}`);
    state.current = s;
    const t = s.turns.find((x) => x.id === turnId);
    if (t) {
      const [, block] = renderStaticTurn(t, { lastTurn: true });
      for (const n of el.parentElement.querySelectorAll('.note-inline[data-state="sent"]')) {
        n.dataset.state = 'missed';
        $('.s', n).textContent = '这一轮没读到这句';
      }
      el.replaceWith(block);
    }
    if (isCode()) renderCodeChrome(); // 确认卡上点了「这次对话都不用再问」会改掉开关；面板也按落盘的记录重算
  } catch (e) { toast(e.message); }
  if (done && done.status === 'error' && !el.isConnected) scrollToEnd(true);
  scrollToEnd();
  refreshSessions();
  refreshSkills();
  $('#input').focus({ preventScroll: true });
}

// ---------- 发送 / 补充 / 停止 ----------
async function ensureSession() {
  if (state.current) return state.current;
  if (isCode()) {
    const multi = state.draftRepoList.length >= 2;
    const s = await api('POST', '/api/sessions', { mode: 'code', folder: state.draftFolder, ...(multi ? { writable_repos: state.draftRepos } : {}) });
    state.current = { ...s, turns: [], repos: multi ? currentRepos() : [] }; // 确认方式由核心按上次选的填
    state.draftFolder = '';
    state.draftRepoList = [];
    state.draftRepos = [];
    renderCodeChrome();
    return state.current;
  }
  const s = await api('POST', '/api/sessions', {
    mode: state.mode,
    ...(isChat() && state.draftGroupId ? { group_id: state.draftGroupId } : {}),
    ...(isTalk() && state.draftIncognito ? { incognito: true } : {}),
  });
  state.current = { ...s, turns: [] };
  state.draftGroupId = '';
  state.draftIncognito = false;
  renderDraftGroup();
  renderIncognitoBar();
  const add = [...state.draftScope.folders, ...state.draftScope.files];
  if (add.length) {
    const r = await api('POST', `/api/sessions/${s.id}/scope`, { add });
    state.current.scope = r.scope;
  }
  state.draftScope = { folders: [], files: [] };
  return state.current;
}

// ---------- 输入框 / 技能菜单 ----------
let slashIdx = 0;
let slashMatches = [];
let slashHidden = false;

async function refreshSkills() {
  try {
    state.skills = await api('GET', '/api/skills');
  } catch { /* 连不上先不动 */ }
  updateSlashMenu();
}

function filteredSkills(q) {
  const ql = q.toLowerCase();
  const hits = state.skills.filter((s) => {
    const n = (s.name || '').toLowerCase();
    const d = (s.description || '').toLowerCase();
    return !ql || n.includes(ql) || d.includes(ql);
  });
  hits.sort((a, b) => {
    const an = (a.name || '').toLowerCase();
    const bn = (b.name || '').toLowerCase();
    const rank = (n) => (n === ql ? 0 : n.startsWith(ql) ? 1 : 2);
    return rank(an) - rank(bn) || an.localeCompare(bn);
  });
  return hits;
}

function hideSlashMenu() {
  const menu = $('#slashMenu');
  slashMatches = [];
  slashIdx = 0;
  if (!menu || menu.hidden) return;
  menu.hidden = true;
  menu.innerHTML = '';
}

function paintSlashMenu() {
  const menu = $('#slashMenu');
  menu.innerHTML = `<div class="pm-h">已装的技能（方向键选，Tab / 回车填入）</div>`
    + slashMatches.map((s, i) => {
      const d = s.description || '';
      const desc = d.length > 100 ? `${d.slice(0, 100)}…` : d;
      return `<button type="button" class="pm-item${i === slashIdx ? ' is-on' : ''}" role="option" aria-selected="${i === slashIdx}" data-slash="${i}">
        <span class="pm-text"><span class="pm-name">/${esc(s.name)}</span>${desc ? `<span class="pm-desc">${esc(desc)}</span>` : ''}</span>
      </button>`;
    }).join('');
  menu.hidden = false;
  menu.querySelector('.pm-item.is-on')?.scrollIntoView({ block: 'nearest' });
}

function updateSlashMenu() {
  const menu = $('#slashMenu');
  if (!menu) return;
  if (isTalk()) return hideSlashMenu();
  const val = $('#input').value;
  const m = !slashHidden && state.skills.length && /^\/([^\s]*)$/.exec(val);
  if (!m) return hideSlashMenu();
  slashMatches = filteredSkills(m[1]);
  if (!slashMatches.length) return hideSlashMenu();
  if (slashIdx >= slashMatches.length) slashIdx = 0;
  paintSlashMenu();
}

function applySlashSkill(skill) {
  if (!skill) return;
  const input = $('#input');
  input.value = `/${skill.name} `;
  slashHidden = false;
  hideSlashMenu();
  autosize();
  input.focus({ preventScroll: true });
  input.setSelectionRange(input.value.length, input.value.length);
}

$('#slashMenu').addEventListener('click', (e) => {
  const b = e.target.closest('[data-slash]');
  if (b) applySlashSkill(slashMatches[Number(b.dataset.slash)]);
});
document.addEventListener('click', (e) => {
  if (!e.target.closest('#composer')) hideSlashMenu();
});

// imagesArg：重来时带上原来那一轮的图；不给就用输入框里粘贴的
async function send(textArg, imagesArg) {
  const input = $('#input');
  const text = (textArg ?? input.value).trim();
  const fromComposer = textArg === undefined;
  const images = imagesArg ?? (fromComposer ? state.pasted.slice() : []);
  if (!text && !images.length) return;
  hideSlashMenu();
  if (state.live) {
    if (!text) return toast('正在做事，图会跟着下一句一起发');
    return sendNote(text); // 贴着的图留在输入框上，等下一句
  }
  let s;
  try { s = await ensureSession(); } catch (e) { return toast(e.message); }
  let r;
  try {
    r = await api('POST', `/api/sessions/${s.id}/turns`, { text, images, ...(isTalk() ? { web_search: state.talkWeb } : {}) });
  } catch (e) {
    if (e.status === 412) return openSettings('model', '先选一个能用的模型，才能开始对话。选好后再点发送。');
    return toast(e.message);
  }
  if (fromComposer) {
    input.value = '';
    if (!imagesArg) { state.pasted = []; renderPasted(); }
  }
  if (state.current?.archived_at) {
    state.current.archived_at = 0;
    if (state.archivedView) state.archivedView = false;
    renderArchiveBar();
  }
  autosize();
  showWelcome(false);
  $('#thread .handoff-empty')?.remove();
  const label = isCode() ? '' : attachLabel(state.current.scope);
  $('#thread').append(userBubble(text || '（见图片）', label, r.turn_id, images));
  scrollToEnd(true);
  refreshSessions();
  tailTurn(r.turn_id, Date.now());
}

function attachLabel(scope) {
  const f = scope?.folders || [];
  const fs = scope?.files || [];
  if (f.length === 1 && !fs.length) return baseName(f[0]);
  if (fs.length === 1 && !f.length) return baseName(fs[0]);
  const parts = [];
  if (f.length) parts.push(`${f.length} 个文件夹`);
  if (fs.length) parts.push(`${fs.length} 个文件`);
  return parts.join('、');
}

async function sendNote(text) {
  const live = state.live;
  $('#input').value = '';
  autosize();
  const el = document.createElement('div');
  el.className = 'note-inline';
  el.dataset.state = 'sent';
  el.innerHTML = `<span class="s">已收到，做完这一步就看</span><span class="t">${esc(text)}</span>`;
  live.view.extra.append(el);
  scrollToEnd(true);
  try {
    const r = await api('POST', `/api/turns/${live.turnId}/note`, { text });
    if (!r.ok) {
      el.remove();
      // 刚好收尾了：等这一轮落地，再当成新的一句发出去
      for (let i = 0; i < 20 && state.live; i++) await new Promise((res) => setTimeout(res, 150));
      if (!state.live) send(text);
      else { $('#input').value = text; toast('没送到，再按一次回车'); }
    }
  } catch (e) { toast(e.message); }
}

$('#sendBtn').addEventListener('click', () => send());
async function stopTurn() {
  if (!state.live) return;
  status('正在停下…');
  try { await api('POST', `/api/turns/${state.live.turnId}/cancel`); } catch (e) { toast(e.message); }
}
$('#stopBtn').addEventListener('click', stopTurn);
// 全局停止键：在别的程序里按下的，停下之后把 轻舟 拉回前面，人能看到停在哪
window.vela?.platform?.().then((p) => {
  $('#stopBtn').title = `停止（${p === 'darwin' ? '⌘⌥X' : 'Ctrl+Alt+X'}，在别的程序里也能按）`;
});
window.vela?.on?.('hotkey:stop', () => { if (state.live) { stopTurn(); window.vela.win.front(); } });
$('#input').addEventListener('keydown', (e) => {
  const menu = $('#slashMenu');
  if (menu && !menu.hidden && slashMatches.length && !e.isComposing) {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      slashIdx = (slashIdx + 1) % slashMatches.length;
      paintSlashMenu();
      return;
    }
    if (e.key === 'ArrowUp') {
      e.preventDefault();
      slashIdx = (slashIdx - 1 + slashMatches.length) % slashMatches.length;
      paintSlashMenu();
      return;
    }
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      slashHidden = true;
      hideSlashMenu();
      return;
    }
    if (e.key === 'Tab') {
      e.preventDefault();
      applySlashSkill(slashMatches[slashIdx]);
      return;
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      const picked = slashMatches[slashIdx];
      const typed = $('#input').value.trim().slice(1).toLowerCase();
      if (picked && typed === picked.name.toLowerCase()) {
        hideSlashMenu();
        send();
      } else if (picked) {
        applySlashSkill(picked);
      }
      return;
    }
  }
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
});
function autosize() {
  const t = $('#input');
  t.style.height = 'auto';
  if (!t.scrollHeight) return; // 输入框这会儿没显示出来：留给 rows 定高度
  t.style.height = Math.min(t.scrollHeight, 240, Math.round(window.innerHeight * 0.3)) + 'px'; // 矮窗口里别长到把对话挤没
}
$('#input').addEventListener('input', () => {
  slashHidden = false;
  autosize();
  updateSlashMenu();
});

// ---------- 粘贴图片（截图多半只在剪贴板里，没有文件可拖） ----------
const MAX_PASTED = 6;
$('#input').addEventListener('paste', async (e) => {
  const files = [...(e.clipboardData?.items || [])]
    .filter((it) => it.kind === 'file' && it.type.startsWith('image/'))
    .map((it) => it.getAsFile()).filter(Boolean);
  if (!files.length) return; // 纯文字照常粘贴
  // 同时有文字（从网页复制的图文）：文字照常进输入框，只把图另外收下
  const hasText = !!e.clipboardData.getData('text/plain');
  if (!hasText) e.preventDefault();
  await takeImages(files);
});

// 粘贴和拖进来的图片走同一条：变成输入框上的缩略图，随下一句发
async function takeImages(files) {
  const room = MAX_PASTED - state.pasted.length;
  if (room <= 0) return toast(`一次最多贴 ${MAX_PASTED} 张图`);
  if (files.length > room) toast(`一次最多贴 ${MAX_PASTED} 张图，多的没收`);
  const urls = (await Promise.all(files.slice(0, room).map(blobToDataUrl))).filter(Boolean);
  state.pasted.push(...urls);
  renderPasted();
  if (state.live) toast('正在做事，图会跟着下一句一起发');
  $('#input').focus({ preventScroll: true });
}

// 拖进来的文件里哪些当图片发：核心认得的格式、不超过核心的 20MB 上限。
// HEIC 之类核心打不开的、太大的，照旧当文件交给它（聊天模式），免得整句被拒
const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/bmp'];
function isSendableImage(f) {
  return IMAGE_TYPES.includes(f.type) && f.size <= 20 * 1024 * 1024;
}

function renderPasted() {
  const box = $('#pastedImgs');
  box.innerHTML = state.pasted.map((u, i) => `<span class="p-img"><img src="${u}" alt="贴的图 ${i + 1}">
    <button class="icon-btn" data-unpaste="${i}" aria-label="不发这张图" title="不发这张图">${icon('x')}</button></span>`).join('');
}

$('#pastedImgs').addEventListener('click', (e) => {
  const b = e.target.closest('[data-unpaste]');
  if (!b) return;
  state.pasted.splice(Number(b.dataset.unpaste), 1);
  renderPasted();
  $('#input').focus({ preventScroll: true });
});

// ---------- 文件范围（拖进来的文件 / 文件夹） ----------
function currentScope() {
  return state.current ? (state.current.scope || { folders: [], files: [] }) : state.draftScope;
}

function renderChips() {
  if (isCode()) { $('#chips').innerHTML = ''; return; } // 代码模式的文件夹在顶上的路径条里，换不了
  const sc = currentScope();
  const items = [...(sc.folders || []).map((p) => ['folder', p]), ...(sc.files || []).map((p) => ['file', p])];
  // 有对话之后这些是「这个对话一直能用的」，不是「下一句要附带的」：标出来，不然看着像附件没发出去
  const leadText = isTalk() ? '参考文件（只读）：' : '这个对话能用：';
  const lead = (state.current || isTalk()) && items.length ? `<span class="chips-lead">${leadText}</span>` : '';
  $('#chips').innerHTML = lead + items.map(([k, p]) => `<span class="chip" title="${esc(p)}">${icon(k)}<span class="n">${esc(baseName(p))}</span>
    <button aria-label="${isTalk() ? '移出参考文件' : '这个对话里不再给它用'}" title="${isTalk() ? '移出参考文件' : '这个对话里不再给它用'}" data-rm="${esc(p)}">${icon('x')}</button></span>`).join('');
}

$('#chips').addEventListener('click', async (e) => {
  const b = e.target.closest('[data-rm]');
  if (!b) return;
  const p = b.dataset.rm;
  if (!state.current) {
    state.draftScope.folders = state.draftScope.folders.filter((x) => x !== p);
    state.draftScope.files = state.draftScope.files.filter((x) => x !== p);
    return renderChips();
  }
  try {
    const r = await api('POST', `/api/sessions/${state.current.id}/scope`, { remove: [p] });
    state.current.scope = r.scope;
    renderChips();
  } catch (err) { toast(err.message); }
});

async function addPaths(paths) {
  paths = paths.filter(Boolean);
  if (!paths.length) return;
  if (state.live) return toast('正在做事时不能加文件，等这一步做完');
  try {
    const s = state.current || (await ensureSession());
    const r = await api('POST', `/api/sessions/${s.id}/scope`, { add: paths });
    s.scope = r.scope;
    if (r.skipped_dirs?.length) toast('对话模式只支持参考文件，已跳过文件夹（处理文件夹请切到「通用」模式）');
    else if (r.missing?.length) toast(`有 ${r.missing.length} 个找不到了：${baseName(r.missing[0])}`);
    renderChips();
    refreshSessions();
  } catch (e) { toast(e.message); }
  $('#input').focus({ preventScroll: true });
}

$('#addFiles').addEventListener('click', async () => addPaths(await vela.pickFiles()));
$('#addFolder').addEventListener('click', async () => addPaths(await vela.pickFolder()));

let dragDepth = 0;
window.addEventListener('dragenter', (e) => {
  if (!e.dataTransfer?.types?.includes('Files')) return;
  dragDepth++;
  $('#dropMask').hidden = false;
});
window.addEventListener('dragleave', () => { if (--dragDepth <= 0) { dragDepth = 0; $('#dropMask').hidden = true; } });
window.addEventListener('dragover', (e) => e.preventDefault());
window.addEventListener('drop', (e) => {
  e.preventDefault(); // 否则 Electron 会把文件当网页打开，整个界面被顶掉
  dragDepth = 0;
  $('#dropMask').hidden = true;
  const files = [...(e.dataTransfer?.files || [])];
  const images = files.filter(isSendableImage);
  if (images.length) takeImages(images);
  const paths = files.filter((f) => !isSendableImage(f)).map((f) => vela.pathForFile(f));
  if (!paths.length) return;
  if (isCode()) return dropInCodeMode(paths);
  addPaths(paths);
});

// 代码模式：拖进来一个文件夹 = 打开它；文件本来就在文件夹里，不用拖
async function dropInCodeMode(paths) {
  if (state.live) return toast('正在做事时不能换文件夹');
  const p = paths.filter(Boolean)[0];
  if (!p) return;
  if (await vela.isDir(p)) return startInFolder(p);
  toast('代码模式里拖一个文件夹进来就能打开它；单个文件直接在对话里说文件名就行，图片拖进来会随下一句发');
}

// 代码模式：改动面板和浏览器窗格一次只开一个。两个都开时（窗口 1280 宽）对话栏被挤到没有宽度。
// 点开网页时改动面板先收起，关了网页再回来；用户自己打开改动面板就把网页收起
document.addEventListener('webpane', (e) => {
  if (e.detail && state.panelOpen) { state.panelOpen = false; state.panelByPane = true; renderCodeChrome(); }
  else if (!e.detail && state.panelByPane) { state.panelByPane = false; state.panelOpen = true; renderCodeChrome(); }
});
function showPanel(on) {
  state.panelByPane = false;
  state.panelOpen = on;
  if (on && paneIsOpen()) closePane();
  renderCodeChrome();
}

function openPanel(t) {
  showPanel(true);
  if (t) showTab(t);
}

// ---------- 设置 ----------
async function loadConfig() {
  try {
    const c = await api('GET', '/api/config');
    // 窄窗口里只放得下十来个字：模型名是要紧的那部分，是哪个服务放进悬停提示
    $('#modelLabel').textContent = c.configured ? c.model : '未连接模型';
    renderFootNote(c);
    // 模型不支持调思考时，「思考」按钮藏起来
    $('#thinkWrap').hidden = c.thinking_dialect === 'none';
    $('#modelLabel').title = !c.configured ? '点右边的设置添加一个模型服务'
      : c.builtin ? `预置模型：${c.model}` : `${c.name || '模型服务'}：${c.model}\n${c.base_url || ''}`;
    refreshModelPicker();
    return c;
  } catch { return null; }
}

// 欢迎页底下那句：本地 / 内网服务提示数据不出内网，公网服务显示对应域名
function isIntranet(url) {
  let h;
  try { h = new URL(url).hostname; } catch { return false; }
  if (!h.includes('.') || h === 'localhost' || /\.(local|lan|internal|intranet|corp)$/i.test(h)) return true;
  const m = h.match(/^(\d+)\.(\d+)\.\d+\.\d+$/);
  return !!m && (m[1] === '10' || m[1] === '127' || (m[1] === '192' && m[2] === '168') || (m[1] === '172' && +m[2] >= 16 && +m[2] <= 31));
}
function renderFootNote(c) {
  let t = '本地桌面运行 · 对话与文件保存在本机';
  if (c.configured) {
    if (c.builtin || isIntranet(c.base_url)) t = '本地 / 内网模型 · 数据不出本地网络';
    else {
      try { t = `模型服务：${new URL(c.base_url).hostname}`; } catch { /* 地址写坏了就照旧 */ }
    }
  }
  for (const el of document.querySelectorAll('.foot-note')) el.textContent = t;
}

// 设置是主区域里的一页（settings-page.js）；这里补上「常规」「帮助与更新」两签要的状态
async function openSettings(tab, why = '') {
  closeMemory();
  renderUpdate();
  if (platform !== 'darwin' && vela.closeAction) {
    const v = await vela.closeAction.get();
    for (const r of document.querySelectorAll('#closeAction input')) r.checked = r.value === v;
  }
  // 新版已下好（设置图标上有提示）时直接落在「帮助与更新」，用户点进来就是为了它
  await openSettingsPage(tab || (dl.phase === 'ready' ? 'about' : 'model'), why);
}

// Windows 第一次点 X：外壳问界面要收到托盘还是退出（main.js close:ask），答了交回外壳照办
vela.on('close:ask', ({ routines } = {}) => {
  const dlg = $('#closeDlg');
  $('#cdQuitNote').textContent = routines ? `你有 ${routines} 个例行任务，退出后到点就不会做了` : '完全关掉，下次从桌面或开始菜单打开';
  $('#cdQuitNote').classList.toggle('warn', !!routines);
  $('#cdRemember').checked = true;
  if (!dlg.open) dlg.showModal();
  $('.cd-opt[data-close="tray"]', dlg).focus();
});
$('#closeDlg').addEventListener('click', (e) => {
  const b = e.target.closest('[data-close]');
  if (!b) return;
  $('#closeDlg').close();
  vela.closeAction.answer(b.dataset.close, $('#cdRemember').checked);
});
$('#closeDlg').addEventListener('cancel', () => vela.closeAction.answer('', false)); // Esc：不关了

$('#closeAction').addEventListener('change', async (e) => {
  const v = await vela.closeAction.set(e.target.value);
  toast(v === 'tray' ? '好，点关闭按钮时收到托盘' : v === 'quit' ? '好，点关闭按钮时直接退出' : '好，点关闭按钮时每次都问');
});

// ── 检查更新：读单位发布页的 releases.json；有新版就在这里下载、核对，点「重启并更新」由外壳装上再打开（updater.js）。
// 这台电脑装不了（免安装版、Mac 上没权限的位置、开发环境）就退回交给浏览器下载
let updateInfo = null; // 最近一次检查的结果
let dl = { phase: 'idle' }; // 外壳里下载的状态
let restartArmed = false; // 有对话在做时，「重启并更新」要点第二次
const fmtMB = (n) => (n ? `${Math.round(n / 1048576)} MB` : '');
function renderUpdate(checking = false) {
  const u = updateInfo;
  const has = !!(u?.newer && u.file);
  const busy = dl.phase === 'downloading';
  const ready = dl.phase === 'ready' && (!u?.latest || dl.version === u.latest);
  const auto = has && dl.canInstall && !!u.file.sha256;
  $('#checkUpdate').disabled = checking || busy;
  $('#checkUpdate').hidden = busy || ready;
  $('#downloadUpdate').hidden = !has || busy || ready;
  $('#downloadUpdate').textContent = auto ? (dl.phase === 'error' ? '重新下载' : '下载并更新') : '下载新版';
  $('#cancelUpdate').hidden = !busy;
  $('#installUpdate').hidden = !ready;
  $('#updateBar').hidden = !busy;
  if (busy) $('#updateBar').firstElementChild.style.width = `${dl.total ? Math.min(100, (dl.got / dl.total) * 100) : 5}%`;
  // 能自动装时也留一条退路：自动那条走不通（下载老断、装不上）还能自己下
  $('#updateAlt').hidden = !(auto && (dl.phase === 'error' || ready));
  $('#updateNotes').hidden = !u?.newer || !u.notes;
  if (u?.newer && u.notes) $('#updateNotes').innerHTML = md(u.notes);
  let msg = '检查是否有新版本可用。';
  if (checking) msg = '正在检查…';
  else if (busy) msg = `正在下载 ${dl.version}：${fmtMB(dl.got) || '0 MB'} / ${fmtMB(dl.total) || '?'}。可以关掉这个窗口接着用，下好了设置图标上会提示。`;
  else if (ready) msg = restartArmed ? '还有对话在做，重启会把它们停下（做到一半的可以之后点「接着做」）。确定的话再点一次「重启并更新」。'
    : `新版 ${dl.version} 已下载好。点「重启并更新」，轻舟 会关掉、装好后自己打开，对话和设置都保留。`;
  else if (dl.phase === 'error' && has) msg = dl.error || '下载没成功，请重试。';
  else if (u && !u.ok) msg = u.unconfigured ? u.error : `${u.error}，请检查网络后稍后再试。`;
  else if (u?.newer) {
    if (!u.file) msg = `有新版 ${u.latest}，但发布页上没有适合这台电脑的安装包。`;
    else if (auto) msg = `有新版 ${u.latest}（${u.date}），${fmtMB(u.file.size)}。下载好后重启一下就能用上，对话和设置都保留。`;
    else msg = `有新版 ${u.latest}（${u.date}）：${u.file.label}，${fmtMB(u.file.size)}。${dl.why ? dl.why + '。' : ''}下载后关掉 轻舟 再安装，对话和设置都会保留。`;
  } else if (u) msg = '已经是最新版。';
  $('#updateMsg').textContent = msg;
  $('#openSettings').classList.toggle('has-update', !!u?.newer || ready);
  $('#setUpdateDot').hidden = !(u?.newer || ready);
  $('#openSettings').title = ready ? `设置 · 新版 ${dl.version} 已下载好` : u?.newer ? `设置 · 有新版 ${u.latest}` : '设置';
}
async function checkUpdate(quiet = false) {
  if (!quiet) renderUpdate(true);
  const r = await vela.checkUpdate().catch((e) => ({ ok: false, error: String(e?.message || e) }));
  // 启动时悄悄查的那次连不上就不提：在家没连内网是常事
  if (quiet && !r.ok) return;
  updateInfo = r;
  renderUpdate();
}
vela.update.state().then((st) => { dl = st; renderUpdate(); });
vela.on('update:progress', (st) => {
  const was = dl.phase;
  dl = st;
  if (st.phase !== 'ready') restartArmed = false;
  renderUpdate();
  if (was === 'downloading' && st.phase === 'ready' && !winFocused) {
    vela.notify({ title: '轻舟 新版已下载好', body: '打开设置，点「重启并更新」' });
  }
});
$('#checkUpdate').addEventListener('click', () => checkUpdate());
$('#downloadUpdate').addEventListener('click', async () => {
  const u = updateInfo;
  if (!u?.file) return;
  if (!(dl.canInstall && u.file.sha256)) {
    vela.openUpdate(u.file.url);
    $('#updateMsg').textContent = '已交给浏览器下载。下载好后关掉 轻舟，再打开安装包。';
    return;
  }
  dl = await vela.update.download({ ...u.file, version: u.latest });
  renderUpdate();
});
$('#browserUpdate').addEventListener('click', (e) => {
  e.preventDefault();
  if (updateInfo?.file) vela.openUpdate(updateInfo.file.url);
  $('#updateMsg').textContent = '已交给浏览器下载。下载好后关掉 轻舟，再打开安装包。';
});
$('#cancelUpdate').addEventListener('click', async () => { dl = await vela.update.cancel(); renderUpdate(); });
$('#installUpdate').addEventListener('click', async () => {
  // 重启会停下正在做的对话：先说一声，再点一次才算数
  if (!restartArmed && state.sessions.some((s) => s.running)) { restartArmed = true; renderUpdate(); return; }
  $('#installUpdate').disabled = true;
  $('#updateMsg').textContent = '正在关闭 轻舟，装好后会自己打开…';
  const r = await vela.update.install().catch((e) => ({ ok: false, error: String(e?.message || e) }));
  if (!r.ok) {
    $('#installUpdate').disabled = false;
    restartArmed = false;
    $('#updateMsg').textContent = `${r.error}。`;
    $('#updateAlt').hidden = false;
  }
});
vela.version().then((v) => { $('#appVersion').textContent = v; });
// 启动后过一会儿悄悄查一次，之后每 6 小时一次（开着不关的人也能知道）
setTimeout(() => checkUpdate(true), 5000);
setInterval(() => checkUpdate(true), 6 * 3600 * 1000);

$('#openSettings').addEventListener('click', () => (isSettingsOpen() ? closeSettingsPage() : openSettings()));
$('#modelLabel').addEventListener('click', () => (isSettingsOpen() ? closeSettingsPage() : openSettings('model')));

// ---------- 外观主题（跟随系统 / 浅色 / 深色） ----------
const THEME_KEY = 'vela-theme';
const themeMql = window.matchMedia('(prefers-color-scheme: dark)');
let themeState = { mode: 'system', dark: themeMql.matches };

function renderTheme() {
  const { mode, dark } = themeState;
  if (mode === 'light' || mode === 'dark') document.documentElement.dataset.theme = mode;
  else delete document.documentElement.dataset.theme;
  for (const b of document.querySelectorAll('#themeSeg [data-theme-val]')) {
    b.setAttribute('aria-checked', String(b.dataset.themeVal === mode));
  }
  const btn = $('#themeToggle');
  if (btn) {
    const svg = btn.querySelector('svg');
    if (svg) svg.innerHTML = dark ? IC.sun : IC.moon;
    const curLabel = mode === 'system' ? `跟随系统（当前${dark ? '深色' : '浅色'}）` : (dark ? '深色' : '浅色');
    btn.title = `外观：${curLabel}，点一下切到${dark ? '浅色' : '深色'}`;
    btn.setAttribute('aria-label', dark ? '切换到浅色外观' : '切换到深色外观');
  }
}

async function applyThemeMode(mode, notify = false) {
  const m = mode === 'light' || mode === 'dark' ? mode : 'system';
  if (vela.theme?.set) {
    themeState = await vela.theme.set(m);
  } else {
    try { localStorage.setItem(THEME_KEY, m); } catch { /* ignore */ }
    themeState = { mode: m, dark: m === 'dark' || (m === 'system' && themeMql.matches) };
  }
  renderTheme();
  if (notify) toast(m === 'system' ? '外观已设为跟随系统' : m === 'dark' ? '已切换为深色外观' : '已切换为浅色外观');
}

$('#themeSeg').addEventListener('click', (e) => {
  const b = e.target.closest('[data-theme-val]');
  if (b && b.dataset.themeVal !== themeState.mode) applyThemeMode(b.dataset.themeVal, true);
});
$('#themeToggle').addEventListener('click', () => applyThemeMode(themeState.dark ? 'light' : 'dark'));

if (vela.theme?.get) {
  vela.theme.get().then((st) => { themeState = st; renderTheme(); }).catch(() => renderTheme());
  vela.on('theme:change', (st) => { if (st) { themeState = st; renderTheme(); } });
} else {
  const saved = (() => { try { return localStorage.getItem(THEME_KEY) || 'system'; } catch { return 'system'; } })();
  themeState = { mode: saved, dark: saved === 'dark' || (saved === 'system' && themeMql.matches) };
  renderTheme();
}
themeMql.addEventListener('change', (e) => {
  if (themeState.mode === 'system') { themeState.dark = e.matches; renderTheme(); }
});

// ---------- 启动 ----------
const platform = await vela.platform();
if (platform === 'darwin') {
  document.body.classList.add('mac');
  for (const el of document.querySelectorAll('.win-only')) el.hidden = true;
  $('#newChatKbd').textContent = '⌘ N';
  for (const w of document.querySelectorAll('.tray-word')) w.textContent = '菜单栏'; // Mac 上托盘图标在屏幕顶上的菜单栏
}
$('#winbtns').addEventListener('click', (e) => {
  const b = e.target.closest('[data-win]');
  if (b) vela.win[b.dataset.win]();
});
$('#newChat').addEventListener('click', () => {
  const wasArch = state.archivedView;
  if (wasArch) state.archivedView = false;
  exitBatch(false);
  newChat();
  if (wasArch) refreshSessions();
});
$('#newIncog').addEventListener('click', () => {
  const wasArch = state.archivedView;
  if (wasArch) state.archivedView = false;
  exitBatch(false);
  newChat({ incognito: true });
  if (wasArch) refreshSessions();
});
$('#incogExit').addEventListener('click', () => {
  state.draftIncognito = false;
  renderIncognitoBar();
  $('#input').focus({ preventScroll: true });
});
$('#incogDelete').addEventListener('click', async () => {
  if (!state.current) return;
  if (state.live) return toast('正在回复中，先停下再删');
  const id = state.current.id;
  if (!confirmInline('删除这个无痕对话？')) return;
  try {
    await api('DELETE', `/api/sessions/${id}`);
    newChat();
    refreshSessions();
    toast('已删除');
  } catch (e) { toast(e.message); }
});
$('#openFolder').addEventListener('click', pickAndStart);
$('#cbRepos').addEventListener('click', editRepos);
$('#repoForm').addEventListener('submit', (e) => {
  e.preventDefault();
  closeRepoDlg([...$('#repoList').querySelectorAll('input:checked')].map((x) => x.value));
});
$('#repoNone').addEventListener('click', () => closeRepoDlg([]));
$('#repoDlg').addEventListener('cancel', (e) => { e.preventDefault(); closeRepoDlg(null); });
$('#openFolderBig').addEventListener('click', pickAndStart);
$('#newProjectBig').addEventListener('click', openNewProject);
$('#projectCancel').addEventListener('click', () => $('#projectDlg').close());
$('#projectPick').addEventListener('click', async () => {
  const [f] = await vela.pickFolder();
  if (f) { newProjectParent = f; paintProjectWhere(); }
});
$('#projectForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const name = $('#projectForm').pname.value.trim();
  if (!name) return;
  $('#projectSubmit').disabled = true;
  try {
    const r = await api('POST', '/api/projects', { name, parent: newProjectParent });
    $('#projectDlg').close();
    startInFolder(r.folder);
    $('#input').placeholder = `「${name}」是个空文件夹：说说要做个什么，比如「做一个会议室预约的网页，能看当天哪间空着、能预约和取消」`;
  } catch (err) { $('#projectMsg').textContent = err.message; }
  $('#projectSubmit').disabled = false;
});
$('#procChip').addEventListener('click', () => openPanel('proc'));
$('#recentFolders').addEventListener('click', (e) => {
  const b = e.target.closest('[data-folder]');
  if (b) startInFolder(b.dataset.folder);
});
$('#modeSeg').addEventListener('click', (e) => {
  const b = e.target.closest('[data-mode]');
  if (b) setMode(b.dataset.mode);
});
$('#panelToggle').addEventListener('click', () => showPanel(!state.panelOpen));
initMemoryPage({
  api, toast, esc, icon, confirmInline, login: vela.login, closeNote, changed: syncRoutines,
  openSession: async (id) => { closeMemory(); await refreshSessions(); openSession(id); },
  useSkill: (name) => {
    closeMemory();
    if ($('#composer').hidden) { toast('先打开一个项目文件夹，再在对话框里用这个技能'); return; }
    applySlashSkill({ name });
  },
  onSkillsChange: refreshSkills,
  // 回到对话时把焦点还给输入框；侧栏上对应的那一行跟着亮 / 灭
  onToggle: (open) => {
    if (open) closeSettingsPage();
    markMemoryNav();
    if (!open && !isSettingsOpen() && !$('#composer').hidden) $('#input').focus({ preventScroll: true });
  },
});
initSettingsPage({
  api, toast, esc, icon, confirmInline,
  onModelChange: loadConfig,
  onToggle: (open) => {
    if (open) closeMemory();
    $('#openSettings').setAttribute('aria-pressed', String(open));
    renderSidebar();
    if (!open && !isMemoryOpen() && !$('#composer').hidden) $('#input').focus({ preventScroll: true });
  },
});
function closePages() { closeMemory(); closeSettingsPage(); }
function markMemoryNav() {
  const cur = currentMemoryPage();
  $('#openRoutines').toggleAttribute('aria-current', cur === 'routines');
  $('#openMemory').toggleAttribute('aria-current', cur === 'memory');
  renderSidebar();
}
$('#memTabs').addEventListener('click', () => queueMicrotask(markMemoryNav));
$('#openRoutines').addEventListener('click', () => openMemory('routines'));
$('#openMemory').addEventListener('click', () => openMemory(isTalk() ? 'notes' : 'memory'));
initPermPicker({ api, toast, esc, session: () => state.current });
initExplorePicker({ api, toast, esc });
initModelPicker({ api, toast, esc, onModelChange: loadConfig, openSettings });
initPersonaPicker({ api, toast, esc, icon, confirmInline });
initThinkPicker({ api, toast, esc });
initMsgNav({ esc });

// 对话模式：联网搜索开关（prefs.talk_web），与深度思考并排，复刻网页版双开关手感
function renderWebToggle() {
  const b = $('#webToggle');
  if (!b) return;
  b.setAttribute('aria-pressed', String(state.talkWeb));
  b.classList.toggle('is-on', state.talkWeb);
  b.title = state.talkWeb ? '联网搜索已开启（回答附可点来源编号）；点一下关闭' : '联网搜索已关闭（零工具、最省 Token）；点一下开启';
}
api('GET', '/api/prefs').then((p) => { state.talkWeb = p?.talk_web === 'on'; renderWebToggle(); }).catch(() => {});
$('#webToggle').addEventListener('click', async () => {
  const next = !state.talkWeb;
  try {
    await api('PUT', '/api/prefs', { talk_web: next ? 'on' : 'off' });
    state.talkWeb = next;
    renderWebToggle();
    toast(next ? '已开启联网搜索，下一句话起生效' : '已关闭联网搜索（零工具直连）');
    $('#input').focus({ preventScroll: true });
  } catch (err) { toast(err.message); }
});
$('#handoffBack').addEventListener('click', () => {
  const fromId = state.current?.meta?.handoff?.from_id;
  if (fromId) openSession(fromId);
});
initSessionMenu({
  icon, esc,
  getGroups: () => state.groups,
  onAction: handleSessionMenuAction,
  onMoveGroup: moveToGroup,
  onCreateGroupAndMove: createGroupAndMove,
});
initPanel({
  api, toast, esc, icon, confirmInline, viewFile,
  session: () => state.current,
  isRunning: () => !!state.live,
  onProcs: (live) => {
    $('#procChip').hidden = !live.length;
    $('#procChip span:last-child').textContent = `${live.length} 个程序在运行`;
  },
  onData: (d) => {
    const cnt = $('#panelToggleCount');
    if (!d?.files.length) cnt.innerHTML = '';
    else if (d.add || d.rem) cnt.innerHTML = `${d.add ? `<span class="pn-add">+${d.add}</span>` : ''}${d.rem ? `<span class="pn-del">−${d.rem}</span>` : ''}`;
    else cnt.textContent = String(d.files.length);
    const b = d?.git?.branch;
    $('#cbBranch').hidden = !b;
    $('#cbBranch span').textContent = b || '';
  },
  onUndone: async () => { if (state.current) { const id = state.current.id; state.current = null; await openSession(id); } },
  onClose: () => { state.panelOpen = false; renderCodeChrome(); },
});
// 收起侧栏：窄窗口里给对话让地方。记在本机；收起时标题栏左边留一个「新对话」
const SIDE_KEY = 'vela-side-collapsed';
function setSidebar(collapsed) {
  document.body.classList.toggle('side-collapsed', collapsed);
  $('#sideToggle').setAttribute('aria-pressed', String(collapsed));
  $('#sideToggle').title = collapsed ? `展开侧栏（${platform === 'darwin' ? '⌘' : 'Ctrl'} B）` : `收起侧栏（${platform === 'darwin' ? '⌘' : 'Ctrl'} B）`;
  $('#sideToggle').setAttribute('aria-label', collapsed ? '展开侧栏' : '收起侧栏');
  $('#sideNew').hidden = !collapsed;
  try { localStorage.setItem(SIDE_KEY, collapsed ? '1' : ''); } catch { /* 记不住就每次展开 */ }
}
$('#sideToggle').addEventListener('click', () => setSidebar(!document.body.classList.contains('side-collapsed')));
$('#sideNew').addEventListener('click', () => {
  if (!isCode()) return newChat();
  const f = currentFolder();
  return f ? startInFolder(f) : pickAndStart();
});
setSidebar((() => { try { return localStorage.getItem(SIDE_KEY) === '1'; } catch { return false; } })());
initResizers();
initWebPane();

window.addEventListener('keydown', (e) => {
  // 焦点不在任何输入框时直接打字：交给底下的输入框（中文输入法的第一个键也算）
  const a = document.activeElement;
  const typing = a && (a.tagName === 'INPUT' || a.tagName === 'TEXTAREA' || a.isContentEditable);
  const pressing = e.key === ' ' && a?.closest?.('button, [role="button"], summary, label'); // 空格是在按按钮
  if (!typing && !pressing && !e.ctrlKey && !e.metaKey && !e.altKey && (e.key.length === 1 || e.key === 'Process')
      && !document.querySelector('dialog[open]') && !$('#composer').hidden && !isMemoryOpen() && !isSettingsOpen()) {
    $('#input').focus({ preventScroll: true });
  }
  if (e.key === 'Escape' && state.batch && !document.querySelector('dialog[open]')) {
    e.preventDefault();
    return exitBatch();
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'b' && !e.shiftKey && !e.altKey) {
    e.preventDefault();
    return setSidebar(!document.body.classList.contains('side-collapsed'));
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'n') {
    e.preventDefault();
    if (isCode()) { const f = currentFolder(); return f ? startInFolder(f) : pickAndStart(); }
    newChat();
  }
});

renderStarters();
$('#starterCards').addEventListener('click', (e) => {
  const c = e.target.closest('.card');
  if (!c) return;
  const s = activeStarters()[c.dataset.i];
  if (!s) return;
  const t = $('#input');
  t.value = s.p;
  autosize();
  t.focus();
  t.setSelectionRange(t.value.length, t.value.length);
});

newChat();
refreshSessions();
refreshSkills();
listenFeed();
const cfg = await loadConfig();
if (cfg && !cfg.configured) openSettings('model', '欢迎使用轻舟 · Vela！先添加一个 OpenAI 兼容的模型服务即可开始使用。');

// ---------- 导出操作记录 ----------
$('#openExport').addEventListener('click', () => {
  const cur = $('#exportCurrent');
  cur.disabled = !state.current;
  (state.current ? cur : $('#exportForm').range[1]).checked = true;
  $('#exportMsg').textContent = '';
  $('#exportSubmit').disabled = false;
  $('#exportDlg').showModal();
});
$('#exportCancel').addEventListener('click', () => $('#exportDlg').close());
$('#exportForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  // 先抓住要导出的对话：保存对话框开着的时候侧栏可能被切走
  const sid = $('#exportForm').range.value === 'current' ? state.current?.id || '' : '';
  const day = new Date().toISOString().slice(0, 10);
  const out = await vela.pickSaveZip(`轻舟操作记录-${day}.zip`);
  if (!out) return;
  $('#exportSubmit').disabled = true;
  $('#exportMsg').textContent = '正在打包…';
  try {
    const r = await api('POST', '/api/support/export', { out, session_id: sid, days: 7, app_version: await vela.version() });
    $('#exportDlg').close();
    toast(`已导出 ${r.sessions} 个对话、${r.turns} 轮`);
    vela.showInFolder(r.path);
  } catch (err) {
    $('#exportMsg').textContent = err.message;
    $('#exportSubmit').disabled = false;
  }
});

// ---------- 导入外部聊天记录（DeepSeek 等） ----------
let importPreview = null;
let importMode = 'talk';
let importBusy = false;

function fmtBytes(n) {
  if (!n || n <= 0) return '0 B';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

function fmtDateRange(minTs, maxTs) {
  if (!minTs && !maxTs) return '';
  const f = (ts) => {
    const d = new Date(ts * 1000);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  };
  if (minTs && maxTs) {
    const a = f(minTs);
    const b = f(maxTs);
    return a === b ? a : `${a} 至 ${b}`;
  }
  return f(minTs || maxTs);
}

function setImportMode(m) {
  importMode = m === 'chat' ? 'chat' : 'talk';
  for (const b of document.querySelectorAll('#importModeSeg [data-imp-mode]')) {
    b.setAttribute('aria-checked', String(b.dataset.impMode === importMode));
  }
}

async function openImportPicker(kind) {
  if (importBusy) return;
  const picked = await vela.pickImport?.(kind);
  if (!picked) return;
  toast('正在扫描导出包…', 2000);
  let info;
  try {
    info = await api('POST', '/api/import/preview', { path: picked });
  } catch (err) {
    return toast(err.message || '无法识别这个导入包', 4500);
  }
  importPreview = info;
  setImportMode('talk');
  $('#importArchived').checked = false;
  $('#importImages').checked = info.image_count > 0;
  $('#importUpdateNewer').checked = info.new_sessions === 0 && info.updatable_count > 0;

  const span = fmtDateRange(info.date_min, info.date_max);
  $('#importSub').textContent = `${info.format_label} · ${info.name}${span ? ` · ${span}` : ''}`;

  const dupSub = info.duplicate_count > 0
    ? `新增 ${info.new_sessions} · 已存在 ${info.duplicate_count}`
    : '全部为新对话';
  const imgSub = info.image_count > 0 ? fmtBytes(info.image_bytes) : '无图片附件';
  $('#importStats').innerHTML = `
    <div class="imp-stat"><b>${info.total_sessions}</b><span>对话数（${esc(dupSub)}）</span></div>
    <div class="imp-stat"><b>${info.total_messages}</b><span>消息条数</span></div>
    <div class="imp-stat"><b>${info.image_count}</b><span>图片附件（${esc(imgSub)}）</span></div>`;

  const samplesEl = $('#importSamples');
  if (info.sample_titles?.length) {
    samplesEl.hidden = false;
    samplesEl.innerHTML = `<b>内容抽样：</b>${info.sample_titles.slice(0, 4).map((t) => esc(t)).join(' / ')}`;
  } else {
    samplesEl.hidden = true;
  }

  $('#importImagesRow').hidden = info.image_count === 0;
  $('#importImagesTitle').textContent = `同时导入图片附件（${info.image_count} 张，约 ${fmtBytes(info.image_bytes)}）`;

  $('#importUpdateRow').hidden = info.updatable_count === 0;
  $('#importUpdateTitle').textContent = `覆盖更新有新内容的已有对话（${info.updatable_count} 个）`;

  $('#importBar').hidden = true;
  $('#importBar i').style.width = '0%';
  const msg = $('#importMsg');
  msg.className = 'muted imp-msg';
  msg.textContent = info.new_sessions === 0 && info.updatable_count === 0
    ? '这些对话之前已经全部导入过了。'
    : '';
  $('#importSubmit').disabled = info.new_sessions === 0 && info.updatable_count === 0;
  $('#importCancel').disabled = false;
  $('#importDlg').showModal();
}

$('#openImportFolder')?.addEventListener('click', () => openImportPicker('folder'));
$('#openImportFile')?.addEventListener('click', () => openImportPicker('file'));
$('#importModeSeg')?.addEventListener('click', (e) => {
  if (importBusy) return;
  const b = e.target.closest('[data-imp-mode]');
  if (b) setImportMode(b.dataset.impMode);
});
$('#importCancel')?.addEventListener('click', () => {
  if (!importBusy) $('#importDlg').close();
});
$('#importDlg')?.addEventListener('cancel', (e) => {
  if (importBusy) e.preventDefault();
});

$('#importForm')?.addEventListener('submit', async (e) => {
  e.preventDefault();
  if (!importPreview || importBusy) return;
  importBusy = true;
  const submitBtn = $('#importSubmit');
  const cancelBtn = $('#importCancel');
  const bar = $('#importBar');
  const barFill = $('#importBar i');
  const msg = $('#importMsg');
  submitBtn.disabled = true;
  cancelBtn.disabled = true;
  bar.hidden = false;
  barFill.style.width = '4%';
  msg.className = 'muted imp-msg';
  msg.textContent = '准备导入…';

  const payload = {
    path: importPreview.path,
    mode: importMode,
    archived: $('#importArchived').checked,
    import_images: importPreview.image_count > 0 && $('#importImages').checked,
    duplicate_policy: $('#importUpdateNewer').checked ? 'update_newer' : 'skip',
  };

  let result = null;
  try {
    const resp = await fetch(`${core.base}/api/import/stream`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-vela-token': core.token },
      body: JSON.stringify(payload),
    });
    if (!resp.ok) {
      let detail = `导入失败 (${resp.status})`;
      try { detail = (await resp.json()).detail || detail; } catch { /* ignore */ }
      throw new Error(detail);
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let cut;
      while ((cut = buf.indexOf('\n\n')) >= 0) {
        const block = buf.slice(0, cut);
        buf = buf.slice(cut + 2);
        for (const line of block.split('\n')) {
          if (!line.startsWith('data: ')) continue;
          let ev;
          try { ev = JSON.parse(line.slice(6)); } catch { continue; }
          if (ev.type === 'progress') {
            msg.textContent = ev.message || '正在导入…';
            const frac = ev.total > 0 ? Math.min(1, ev.done / ev.total) : 0;
            let pct = 5;
            if (ev.phase === 'parsing') pct = 5 + frac * 35;
            else if (ev.phase === 'images') pct = 40 + frac * 35;
            else if (ev.phase === 'writing') pct = 75 + frac * 23;
            else if (ev.phase === 'done') pct = 100;
            barFill.style.width = `${Math.round(pct)}%`;
          } else if (ev.type === 'result') {
            result = ev;
            barFill.style.width = '100%';
          } else if (ev.type === 'error') {
            throw new Error(ev.message || '导入失败');
          }
        }
      }
    }
    if (!result) throw new Error('导入连接提前结束');
    importBusy = false;
    $('#importDlg').close();
    const parts = [];
    if (result.imported) parts.push(`导入 ${result.imported} 个对话`);
    if (result.updated) parts.push(`更新 ${result.updated} 个对话`);
    if (result.turns) parts.push(`${result.turns} 轮`);
    if (result.images) parts.push(`${result.images} 张图片`);
    if (result.skipped) parts.push(`跳过 ${result.skipped} 个重复`);
    const secs = (result.elapsed_ms / 1000).toFixed(1);
    const summary = (parts.length ? `已${parts.join('、')}` : '没有新增对话') + `（耗时 ${secs} 秒）`;
    if (result.imported + result.updated > 0 && state.mode !== result.mode) {
      toast(summary, {
        ms: 6000,
        actionText: result.mode === 'talk' ? '去对话模式查看' : '去通用模式查看',
        onAction: () => {
          closeSettingsPage();
          setMode(result.mode);
        },
      });
    } else {
      toast(summary, 5000);
    }
    await refreshSessions();
  } catch (err) {
    importBusy = false;
    msg.className = 'muted imp-msg bad';
    msg.textContent = err.message || '导入失败';
    submitBtn.disabled = false;
    cancelBtn.disabled = false;
  }
});
