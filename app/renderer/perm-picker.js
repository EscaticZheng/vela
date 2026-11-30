// 输入框底下的「模式」：这个对话改东西之前问不问（core 里是 store.PERMS）。
//   手动  ask     改文件、运行命令之前都问
//   自动  auto    撤得回的直接做，撤不回的（删文件夹外的东西、推送、网页上的提交…）才问
//   跳过权限确认 bypass  都不问。单列在最底下，要点「启用」再确认一次
// 选哪个就用在当前对话（轮次跑着也能切，下一步就按新的），新对话默认用上次选的。
// 原来是代码模式一个开关 + 设置页一个「全程放权」开关，两处管同一件事、范围还不一样，读不懂。

const $ = (s, el = document) => el.querySelector(s);

const MODES = [
  { id: 'ask', name: '手动', desc: '改文件、运行命令之前都先问你' },
  { id: 'auto', name: '自动', desc: '撤得回的直接做；删除撤不回的东西、推送、网页上的提交这类才问' },
];
const LABEL = { ask: '手动', auto: '自动', bypass: '跳过权限确认' };

let m = null; // { api, toast, esc, session: () => state.current }
let draft = 'ask'; // 还没有对话时显示的（= 上次选的，核心里记着）
let arming = false; // 底下那行正在问「确定启用？」

export function initPermPicker(deps) {
  m = deps;
  $('#permBtn').addEventListener('click', (e) => { e.stopPropagation(); toggle(); });
  $('#permMenu').addEventListener('click', onClick);
  document.addEventListener('click', (e) => { if (!e.target.closest('#permWrap')) close(); });
  document.addEventListener('keydown', onKey, true);
  m.api('GET', '/api/prefs').then((p) => { draft = p.perm || 'ask'; renderPerm(); }).catch(() => {});
}

export function currentPerm() {
  return m?.session()?.perm || draft;
}

export function renderPerm() {
  const p = currentPerm();
  const b = $('#permBtn');
  $('#permLabel').textContent = LABEL[p];
  b.classList.toggle('is-bypass', p === 'bypass');
  b.title = p === 'bypass' ? '跳过权限确认：什么都不问，撤不回的也直接做' : `模式：${LABEL[p]}（${MODES.find((x) => x.id === p).desc}）`;
  if (!$('#permMenu').hidden) paint();
}

function paint() {
  const p = currentPerm();
  const check = '<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg>';
  const rows = MODES.map((x, i) => `<button type="button" class="pm-item" role="menuitemradio" aria-checked="${p === x.id}" data-perm="${x.id}">
      <span class="pm-text"><span class="pm-name">${x.name}</span><span class="pm-desc">${m.esc(x.desc)}</span></span>
      <span class="pm-check">${p === x.id ? check : ''}</span><span class="pm-key" title="快捷键：菜单开着时按 ${i + 1}">${i + 1}</span></button>`).join('');
  let foot;
  if (p === 'bypass') {
    foot = `<div class="pm-foot is-on"><span class="pm-name">跳过权限确认</span><span class="pm-state">${check}已启用</span></div>
      <p class="pm-note">什么都不问，撤不回的也直接做。选上面的手动或自动就关掉。</p>`;
  } else if (arming) {
    foot = `<div class="pm-arm"><p>启用后什么都不问：删掉文件夹以外的东西、推送到远端、网页上的提交和发送也会直接做，撤不回。</p>
      <div class="pm-arm-acts"><button type="button" class="btn btn-sec btn-sm" data-arm-no>取消</button>
      <button type="button" class="btn btn-pri btn-sm pm-danger" data-arm-yes>确定启用</button></div></div>`;
  } else {
    foot = '<div class="pm-foot"><span class="pm-name">跳过权限确认</span><button type="button" class="link-btn" data-arm>启用</button></div>';
  }
  $('#permMenu').innerHTML = `<div class="pm-h">改文件、运行之前要不要先问你</div>${rows}<div class="pm-sep"></div>${foot}`;
}

function toggle() {
  if ($('#permMenu').hidden) open(); else close();
}

function open() {
  arming = false;
  paint();
  const menu = $('#permMenu');
  const r = $('#permBtn').getBoundingClientRect();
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
  $('#permBtn').setAttribute('aria-expanded', 'true');
  $(`.pm-item[aria-checked="true"]`, menu)?.focus({ preventScroll: true });
}

function close() {
  if ($('#permMenu').hidden) return;
  $('#permMenu').hidden = true;
  $('#permBtn').setAttribute('aria-expanded', 'false');
  arming = false;
}

function onKey(e) {
  if ($('#permMenu').hidden) return;
  if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); $('#permBtn').focus(); return; }
  const n = Number(e.key);
  if (!arming && n >= 1 && n <= MODES.length && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    e.stopPropagation();
    choose(MODES[n - 1].id);
  }
}

function onClick(e) {
  e.stopPropagation();
  const it = e.target.closest('[data-perm]');
  if (it) return choose(it.dataset.perm);
  if (e.target.closest('[data-arm]')) { arming = true; paint(); $('[data-arm-no]', $('#permMenu')).focus(); return; }
  if (e.target.closest('[data-arm-no]')) { arming = false; paint(); return; }
  if (e.target.closest('[data-arm-yes]')) choose('bypass');
}

async function choose(p) {
  const s = m.session();
  try {
    if (s) {
      await m.api('PATCH', `/api/sessions/${s.id}`, { perm: p }); // 核心顺手记成新对话的默认
      s.perm = p;
    } else {
      await m.api('PUT', '/api/prefs', { perm: p });
    }
    draft = p;
  } catch (err) { m.toast(err.message); return; }
  close();
  renderPerm();
  $('#input').focus({ preventScroll: true });
}
