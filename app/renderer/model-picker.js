// 输入框底下的「模型」快捷切换器：列出设置页已配好的全部模型，点一下切换，下一句话起生效。
// 特别面向从 DeepSeek / ChatGPT 网页版迁来的高频对话用户：不必每次进设置页切模型（例如 deepseek-flash / deepseek-v4-pro）。

const $ = (s, el = document) => el.querySelector(s);

let m = null; // { api, toast, esc, onModelChange, openSettings }
let list = { active: '', items: [] };

export function initModelPicker(deps) {
  m = deps;
  $('#modelBtn').addEventListener('click', (e) => { e.stopPropagation(); toggle(); });
  $('#modelMenu').addEventListener('click', onClick);
  document.addEventListener('click', (e) => { if (!e.target.closest('#modelWrap')) close(); });
  document.addEventListener('keydown', onKey, true);
  refreshModelPicker();
}

export async function refreshModelPicker() {
  if (!m) return;
  try {
    list = await m.api('GET', '/api/models');
  } catch { return; }
  render();
}

function host(u) {
  try { return new URL(u).host; } catch { return u || ''; }
}

function render() {
  const wrap = $('#modelWrap');
  const btn = $('#modelBtn');
  const lbl = $('#modelBtnLabel');
  if (!wrap || !btn || !lbl) return;
  const cur = list.items.find((x) => x.id === list.active) || list.items[0];
  if (!cur) {
    lbl.textContent = '配置模型';
    btn.title = '添加一个 OpenAI 兼容模型服务';
  } else {
    lbl.textContent = cur.name || cur.model;
    btn.title = cur.builtin
      ? `当前模型：${cur.model}（预置）`
      : `当前模型：${cur.name || cur.model}\n${cur.model}${cur.base_url ? ` · ${host(cur.base_url)}` : ''}`;
  }
  if (!$('#modelMenu').hidden) paint();
}

function paint() {
  const check = '<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg>';
  const rows = list.items.length
    ? list.items.map((it, i) => {
      const on = it.id === list.active;
      const sub = it.builtin ? `${it.model} · 预置` : `${it.model}${it.base_url ? ` · ${host(it.base_url)}` : ''}`;
      return `<button type="button" class="pm-item" role="menuitemradio" aria-checked="${on}" data-mid="${m.esc(it.id)}">
        <span class="pm-text"><span class="pm-name">${m.esc(it.name || it.model)}</span><span class="pm-desc">${m.esc(sub)}</span></span>
        <span class="pm-check">${on ? check : ''}</span>${i < 9 ? `<span class="pm-key">${i + 1}</span>` : ''}</button>`;
    }).join('')
    : '<p class="pm-note">还没有配置模型服务，点下方添加一个即可开始。</p>';
  $('#modelMenu').innerHTML = `<div class="pm-h">切换模型（下一句话起生效）</div>${rows}<div class="pm-sep"></div>
    <div class="pm-foot"><span class="pm-desc">添加或修改服务地址与密钥</span><button type="button" class="link-btn" data-manage-models>管理模型…</button></div>`;
}

function toggle() {
  if ($('#modelMenu').hidden) open(); else close();
}

async function open() {
  await refreshModelPicker();
  paint();
  const menu = $('#modelMenu');
  const r = $('#modelBtn').getBoundingClientRect();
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
  $('#modelBtn').setAttribute('aria-expanded', 'true');
  ($('.pm-item[aria-checked="true"]', menu) || $('.pm-item', menu))?.focus({ preventScroll: true });
}

function close() {
  if ($('#modelMenu').hidden) return;
  $('#modelMenu').hidden = true;
  $('#modelBtn').setAttribute('aria-expanded', 'false');
}

function onKey(e) {
  if ($('#modelMenu').hidden) return;
  if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); $('#modelBtn').focus(); return; }
  const n = Number(e.key);
  if (n >= 1 && n <= Math.min(9, list.items.length) && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    e.stopPropagation();
    choose(list.items[n - 1].id);
  }
}

function onClick(e) {
  e.stopPropagation();
  if (e.target.closest('[data-manage-models]')) {
    close();
    m.openSettings?.('model');
    return;
  }
  const it = e.target.closest('[data-mid]');
  if (it) choose(it.dataset.mid);
}

async function choose(id) {
  if (id === list.active) { close(); return; }
  try {
    list = await m.api('PUT', '/api/models/active', { id });
  } catch (err) { m.toast(err.message); return; }
  close();
  render();
  const it = list.items.find((x) => x.id === list.active);
  if (it) m.toast(`已切换模型：${it.name || it.model}`);
  m.onModelChange?.();
  $('#input').focus({ preventScroll: true });
}
