// 浏览器窗格的外框：标题、地址、后退 / 刷新 / 在文件夹中显示 / 用系统默认程序或浏览器打开 / 收起。
// 网页本身是外壳（pane.js）压在 #wpBody 上面的原生视图，这里负责告诉外壳它该在哪、开没开：
// - #wpBody 的位置一变（拖分隔线、窗口缩放、侧栏收起）就把矩形报过去；
// - 有模态框开着时让外壳把网页先藏起来——原生视图在网页内容之上，否则设置页之类的对话框会被它挡住一块。
// AI 一打开网页就自动展开；用户收起之后，下次 AI 再开新网页时再展开（不然看不到它在干什么）。

const $ = (s, el = document) => el.querySelector(s);

let open = false;
let hasPage = false; // 打开过真正的网页之前，窗格里显示的是说明文字，不盖原生视图
const localPreviews = new Map(); // normUrl(url) -> { path, name, canOpenExternal }
let currentLocal = null;

const normUrl = (raw) => {
  try {
    const u = new URL(String(raw || ''));
    return `${u.origin}${u.pathname}`;
  } catch {
    return String(raw || '');
  }
};
const baseName = (p) => String(p || '').split(/[\\/]/).filter(Boolean).pop() || String(p || '');

// 没开过网页时不常驻在标题栏里；AI 打开网页或用户点开网页后才出现，方便随时收起/再展开
const syncToggle = () => { $('#paneToggle').hidden = !(hasPage || open); };

let rafSync = 0;
function sync() {
  const pane = window.vela?.pane;
  if (!pane) return;
  const show = open && hasPage;
  if (!show) { pane.show(false); return; }
  const r = $('#wpBody').getBoundingClientRect();
  const vv = window.visualViewport;
  const s = vv ? vv.scale : 1;
  const ox = vv ? vv.offsetLeft : 0;
  const oy = vv ? vv.offsetTop : 0;
  pane.bounds({
    x: (r.left - ox) * s,
    y: (r.top - oy) * s,
    width: r.width * s,
    height: r.height * s,
  });
  pane.show(true);
}

function scheduleSync() {
  sync();
  cancelAnimationFrame(rafSync);
  rafSync = requestAnimationFrame(sync);
}

function setOpen(on) {
  const was = open;
  open = on;
  $('#webPane').hidden = !on;
  $('#paneToggle').setAttribute('aria-pressed', String(on));
  syncToggle();
  if (!on) window.vela?.pane?.show(false);
  else requestAnimationFrame(sync);
  // 代码模式的改动面板据此让位（两个一起开，对话栏会被挤没），见 app.js
  if (was !== on) document.dispatchEvent(new CustomEvent('webpane', { detail: on }));
}

export const paneIsOpen = () => open;
export function closePane() { setOpen(false); }

export function openFilePreview(url, filePath, { canOpenExternal = true } = {}) {
  const item = { path: filePath, name: baseName(filePath), canOpenExternal: !!canOpenExternal };
  localPreviews.set(normUrl(url), item);
  const pane = window.vela?.pane;
  if (pane?.open) {
    if (!open) setOpen(true);
    pane.open(url);
  } else window.open(url);
}

function onNav(s) {
  if (!s) return;
  if (/^https?:/i.test(s.url || '')) hasPage = true;
  currentLocal = hasPage ? (localPreviews.get(normUrl(s.url)) || null) : null;
  const empty = $('#wpBody .pn-empty');
  if (empty) empty.hidden = hasPage; // 网页压在上面；藏起来，免得窗格让开（模态框）时露出一句「还没有打开网页」

  const validTitle = s.title && s.title !== s.url && !/^https?:\/\/127\.0\.0\.1(?::\d+)?(?:\/|$)/i.test(s.title) && !/^127\.0\.0\.1(?::\d+)?(?:\/|$)/.test(s.title);
  if (currentLocal) {
    $('#wpTitle').textContent = validTitle ? s.title : currentLocal.name;
    $('#wpUrl').textContent = currentLocal.path;
    $('#wpUrl').title = currentLocal.path;
  } else {
    $('#wpTitle').textContent = s.title && s.title !== s.url ? s.title : (hasPage ? '网页' : '浏览器');
    $('#wpUrl').textContent = hasPage ? s.url : '';
    $('#wpUrl').title = s.url || '';
  }

  const showBtn = $('#wpShowFolder');
  const extBtn = $('#wpExternal');
  const note = $('#wpNote');
  if (currentLocal) {
    if (showBtn) showBtn.hidden = false;
    if (extBtn) {
      extBtn.hidden = !currentLocal.canOpenExternal;
      extBtn.title = '用系统默认程序打开';
      extBtn.setAttribute('aria-label', '用系统默认程序打开');
    }
    if (note) note.hidden = !$('#webPane').classList.contains('wp-ask');
  } else {
    if (showBtn) showBtn.hidden = true;
    if (extBtn) {
      extBtn.hidden = false;
      extBtn.title = '用系统浏览器打开这一页';
      extBtn.setAttribute('aria-label', '用系统浏览器打开这一页');
    }
    if (note) note.hidden = false;
  }

  $('#wpBack').disabled = !s.canBack;
  $('#webPane').classList.toggle('wp-loading', !!s.loading);
  syncToggle();
  scheduleSync();
}

const NOTE = 'AI 用浏览器时就在这里，你也可以直接点、直接输入。';

export function initWebPane() {
  const pane = window.vela?.pane;
  if (!pane) { $('#paneToggle').hidden = true; return; } // 不在外壳里（单独打开页面调试）
  syncToggle();
  $('#paneToggle').addEventListener('click', () => setOpen(!open));
  $('#wpClose').addEventListener('click', () => setOpen(false));
  $('#wpBack').addEventListener('click', () => pane.back());
  $('#wpReload').addEventListener('click', () => pane.reload());
  $('#wpShowFolder')?.addEventListener('click', () => {
    if (currentLocal) window.vela?.showInFolder?.(currentLocal.path);
  });
  $('#wpExternal').addEventListener('click', async () => {
    if (currentLocal) {
      const err = await window.vela?.openPath?.(currentLocal.path);
      if (err) window.vela?.showInFolder?.(currentLocal.path);
      return;
    }
    pane.external();
  });

  window.vela.on('pane:nav', onNav);
  window.vela.on('pane:activity', () => { if (!open) setOpen(true); });
  // 交给用户登录 / 过验证：展开、提示条换成要他做的事，直到这一轮的确认卡有了结果（askDone）
  window.vela.on('pane:focus', () => {
    setOpen(true);
    $('#webPane').classList.add('wp-ask');
    const note = $('#wpNote');
    if (note) {
      note.hidden = false;
      note.textContent = '请直接在下面登录或完成验证，好了以后点对话里的「好了」。';
    }
    requestAnimationFrame(sync);
  });

  // 侧栏、主区或外框变化时 #wpBody 即使宽高没变、位置也可能移动，一并监听
  const ro = new ResizeObserver(sync);
  for (const sel of ['#wpBody', '#webPane', '#shell', '#sidebar', '#main']) {
    const el = $(sel);
    if (el) ro.observe(el);
  }
  window.addEventListener('resize', scheduleSync);
  window.visualViewport?.addEventListener('resize', scheduleSync);
  window.visualViewport?.addEventListener('scroll', scheduleSync);
  // 模态框开着时让开
  const coverIfDialog = () => pane.cover(!!document.querySelector('dialog[open]'));
  new MutationObserver(coverIfDialog).observe(document.body, { subtree: true, attributes: true, attributeFilter: ['open'] });
  pane.state().then(onNav).catch(() => {});
}

// 确认卡有了结果（用户点了「好了」/「不登了」，或关了窗口）：提示条恢复
export function paneAskDone() {
  $('#webPane')?.classList.remove('wp-ask');
  const n = $('#wpNote');
  if (n) {
    n.textContent = NOTE;
    n.hidden = !!currentLocal;
    requestAnimationFrame(sync);
  }
}
