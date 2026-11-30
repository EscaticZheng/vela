// 代码模式输入框底下的「并行调查」：要查好几处时，要不要同时派几个只读子任务去查（core 里是 prefs.explore）。
//   自动 auto    模型按任务判断：查的拆、改的尽量自己来
//   总是 always  要查的先拆开同时查，改代码前的定位也一样
//   从不 never   不派子任务
// 和「手动 / 自动」并排放：两个都是「这活怎么干」，不是连接配置，放设置页里没人找得到（11-01 用户反馈）。
// 全局一个值，不分对话；改了下一句话起生效。

const $ = (s, el = document) => el.querySelector(s);

const MODES = [
  { id: 'auto', name: '自动', desc: '要查好几处时同时派子任务去查，改代码时自己来' },
  { id: 'always', name: '总是', desc: '要查的都先拆开，同时派子任务去查' },
  { id: 'never', name: '从不', desc: '不派子任务，自己一步步查' },
];
const LABEL = { auto: '并行 · 自动', always: '并行 · 总是', never: '不并行' };

let m = null; // { api, toast, esc }
let cur = 'auto';

export function initExplorePicker(deps) {
  m = deps;
  $('#exploreBtn').addEventListener('click', (e) => { e.stopPropagation(); toggle(); });
  $('#exploreMenu').addEventListener('click', onClick);
  document.addEventListener('click', (e) => { if (!e.target.closest('#exploreWrap')) close(); });
  document.addEventListener('keydown', onKey, true);
  m.api('GET', '/api/prefs').then((p) => { cur = p.explore || 'auto'; render(); }).catch(() => {});
}

function render() {
  $('#exploreLabel').textContent = LABEL[cur];
  $('#exploreBtn').title = `并行调查：${MODES.find((x) => x.id === cur).desc}`;
  if (!$('#exploreMenu').hidden) paint();
}

function paint() {
  const check = '<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg>';
  const rows = MODES.map((x, i) => `<button type="button" class="pm-item" role="menuitemradio" aria-checked="${cur === x.id}" data-explore="${x.id}">
      <span class="pm-text"><span class="pm-name">${x.name}</span><span class="pm-desc">${m.esc(x.desc)}</span></span>
      <span class="pm-check">${cur === x.id ? check : ''}</span><span class="pm-key">${i + 1}</span></button>`).join('');
  $('#exploreMenu').innerHTML = `<div class="pm-h">并行调查</div>${rows}<div class="pm-sep"></div>
    <p class="pm-note">子任务只读不改，交回结论和行号；开始改文件后不再派。</p>`;
}

function toggle() {
  if ($('#exploreMenu').hidden) open(); else close();
}

function open() {
  paint();
  const menu = $('#exploreMenu');
  const r = $('#exploreBtn').getBoundingClientRect();
  const topEdge = ($('#titlebar')?.getBoundingClientRect().bottom || 44) + 10;
  const availAbove = Math.floor(r.top - topEdge - 8);
  const availBelow = Math.floor(window.innerHeight - 12 - r.bottom - 8);
  menu.classList.remove('is-down');
  menu.style.maxHeight = '';
  menu.style.left = '';
  menu.hidden = false;
  if (menu.scrollHeight > availAbove && availBelow > availAbove) {
    menu.classList.add('is-down');
    menu.style.maxHeight = `${Math.max(140, availBelow)}px`;
  } else {
    menu.style.maxHeight = `${Math.max(140, availAbove)}px`;
  }
  const bound = ($('#composer') || $('#main'))?.getBoundingClientRect();
  if (bound) {
    const mr = menu.getBoundingClientRect();
    let dx = 0;
    if (mr.right > bound.right) dx = bound.right - mr.right;
    if (mr.left + dx < bound.left) dx = bound.left - mr.left;
    if (dx) menu.style.left = `${Math.round(dx)}px`;
  }
  $('#exploreBtn').setAttribute('aria-expanded', 'true');
  $('.pm-item[aria-checked="true"]', menu)?.focus({ preventScroll: true });
}

function close() {
  if ($('#exploreMenu').hidden) return;
  $('#exploreMenu').hidden = true;
  $('#exploreBtn').setAttribute('aria-expanded', 'false');
}

function onKey(e) {
  if ($('#exploreMenu').hidden) return;
  if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); $('#exploreBtn').focus(); return; }
  const n = Number(e.key);
  if (n >= 1 && n <= MODES.length && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    e.stopPropagation();
    choose(MODES[n - 1].id);
  }
}

function onClick(e) {
  e.stopPropagation();
  const it = e.target.closest('[data-explore]');
  if (it) choose(it.dataset.explore);
}

async function choose(v) {
  try {
    await m.api('PUT', '/api/prefs', { explore: v });
    cur = v;
  } catch (err) { m.toast(err.message); return; }
  close();
  render();
  $('#input').focus({ preventScroll: true });
}
