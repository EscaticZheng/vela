// 左侧对话列表、右侧改动面板的宽度：拖两边的分隔线调，记在本机。
// 双击分隔线回到默认；焦点在分隔线上时左右方向键每次 16px（Shift 64px）。
// 宽度写进 #shell 上的 CSS 变量（--side-w / --changes-w），没拖过就不写，走 style.css 里的默认值
// （窄窗口的 210px、改动面板的 40% 都还是 CSS 说了算）。
// 对话区至少留 MAIN_MIN：窗口变窄时按这条往回收显示宽度，存下的偏好不动，窗口拉宽又回来。

const $ = (s, el = document) => el.querySelector(s);
const MAIN_MIN = 440;

const SIDES = {
  side: { el: '#sidebar', key: 'vela-side-w', varName: '--side-w', min: 180, max: 480, edge: 'right', label: '调整对话列表宽度' },
  changes: { el: '#changes', key: 'vela-changes-w', varName: '--changes-w', min: 360, max: 1000, edge: 'left', label: '调整改动面板宽度' },
  web: { el: '#webPane', key: 'vela-web-w', varName: '--web-w', min: 340, max: 1400, edge: 'left', label: '调整浏览器宽度' },
};

const saved = {};

function load(k) {
  try { const v = Number(localStorage.getItem(SIDES[k].key)); return v > 0 ? v : null; } catch { return null; }
}
function store(k, v) {
  try { if (v) localStorage.setItem(SIDES[k].key, String(Math.round(v))); else localStorage.removeItem(SIDES[k].key); } catch { /* 记不住就每次默认 */ }
}

// 另一侧此刻实际占的宽度（收起 / 隐藏 / 浮在上面时不占）
function otherWidth(k) {
  let w = 0;
  for (const other of Object.keys(SIDES)) {
    if (other === k) continue;
    const o = $(SIDES[other].el);
    if (!o || o.hidden || o.offsetParent === null) continue;
    if (getComputedStyle(o).position === 'absolute') continue;
    w += o.getBoundingClientRect().width;
  }
  return w;
}

function maxFor(k) {
  const shell = $('#shell').getBoundingClientRect().width || window.innerWidth;
  const s = SIDES[k];
  // 改动面板在窄窗口里浮在对话上面，只要左边留出 120px 能点回对话
  const floating = k !== 'side' && getComputedStyle($(s.el)).position === 'absolute';
  const room = floating ? shell - 120 : shell - otherWidth(k) - MAIN_MIN;
  return Math.max(s.min, Math.min(s.max, room));
}

function apply(k) {
  const target = k === 'side' ? document.documentElement : $('#shell');
  const v = saved[k];
  if (!v) { target.style.removeProperty(SIDES[k].varName); return; }
  target.style.setProperty(SIDES[k].varName, `${Math.round(Math.max(SIDES[k].min, Math.min(v, maxFor(k))))}px`);
}

function current(k) {
  return $(SIDES[k].el).getBoundingClientRect().width;
}

function set(k, v, persist = true) {
  const s = SIDES[k];
  saved[k] = v == null ? null : Math.max(s.min, Math.min(maxFor(k), v));
  apply(k);
  syncAria(k);
  if (persist) store(k, saved[k]);
}

function syncAria(k) {
  const h = $(`.resizer[data-side="${k}"]`);
  if (!h) return;
  h.setAttribute('aria-valuemin', String(SIDES[k].min));
  h.setAttribute('aria-valuemax', String(Math.round(maxFor(k))));
  const w = current(k);
  if (w) h.setAttribute('aria-valuenow', String(Math.round(w)));
}

function mount(k) {
  const s = SIDES[k];
  const host = $(s.el);
  const h = document.createElement('div');
  h.className = `resizer resizer-${s.edge}`;
  h.dataset.side = k;
  h.tabIndex = 0;
  h.setAttribute('role', 'separator');
  h.setAttribute('aria-orientation', 'vertical');
  h.setAttribute('aria-label', s.label);
  h.title = '拖动调整宽度，双击恢复默认';
  host.appendChild(h);

  h.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    if (k === 'changes' && host.classList.contains('pn-wide')) {
      host.classList.remove('pn-wide');
      const wt = $('#wideToggle');
      if (wt) wt.setAttribute('aria-pressed', 'false');
    }
    const startX = e.clientX;
    const startW = current(k);
    const dir = s.edge === 'right' ? 1 : -1;
    h.setPointerCapture(e.pointerId);
    document.body.classList.add('resizing');
    const move = (ev) => set(k, startW + dir * (ev.clientX - startX), false);
    const up = () => {
      h.removeEventListener('pointermove', move);
      h.removeEventListener('pointerup', up);
      h.removeEventListener('pointercancel', up);
      document.body.classList.remove('resizing');
      store(k, saved[k]);
    };
    h.addEventListener('pointermove', move);
    h.addEventListener('pointerup', up);
    h.addEventListener('pointercancel', up);
  });
  h.addEventListener('mousedown', (e) => e.preventDefault()); // 双击不选中旁边的字
  h.addEventListener('dblclick', () => { window.getSelection()?.removeAllRanges(); set(k, null); });
  h.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    e.preventDefault();
    const step = e.shiftKey ? 64 : 16;
    const grow = (e.key === 'ArrowRight') === (s.edge === 'right');
    set(k, current(k) + (grow ? step : -step));
  });
  h.addEventListener('focus', () => syncAria(k));
}

export function initResizers() {
  for (const k of Object.keys(SIDES)) {
    saved[k] = load(k);
    mount(k);
    apply(k);
  }
  // 窗口变了、侧栏收起展开、改动面板开关：重新按可用宽度收一下
  let raf = 0;
  const refit = () => { cancelAnimationFrame(raf); raf = requestAnimationFrame(() => { for (const k of Object.keys(SIDES)) apply(k); }); };
  window.addEventListener('resize', refit);
  new MutationObserver(refit).observe($('#changes'), { attributes: true, attributeFilter: ['hidden'] });
  new MutationObserver(refit).observe($('#webPane'), { attributes: true, attributeFilter: ['hidden'] });
  new MutationObserver(refit).observe(document.body, { attributes: true, attributeFilter: ['class'] });
}
