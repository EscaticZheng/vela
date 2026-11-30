// 侧栏对话的上下文菜单（点条目右侧「···」或右键打开）以及轻量的「移到分组」子菜单。

const $ = (s, el = document) => el.querySelector(s);

let deps = null;
let openFor = null; // { kind: 'session'|'group', id?, session?, rowEl?, triggerEl?, x?, y?, picker? }

export function initSessionMenu(d) {
  deps = d;
  const menu = $('#sessionMenu');
  menu.addEventListener('click', onMenuClick);
  menu.addEventListener('submit', onMenuSubmit);
  document.addEventListener('click', (e) => {
    if (!menu.hidden && !e.target.closest('#sessionMenu') && !e.target.closest('[data-more]') && !e.target.closest('[data-batch-act="group"]')) {
      closeSessionMenu();
    }
  });
  document.addEventListener('keydown', onKey, true);
  window.addEventListener('resize', closeSessionMenu);
  $('#threadList').addEventListener('scroll', closeSessionMenu, { passive: true });
}

export function isSessionMenuOpen() {
  return !$('#sessionMenu').hidden;
}

function placeMenu(menu, { triggerEl, x, y, preferAbove = false } = {}) {
  const mw = menu.offsetWidth;
  const mh = menu.offsetHeight;
  const pad = 8;
  let left;
  let top;
  if (typeof x === 'number' && typeof y === 'number') {
    left = x;
    top = y;
  } else if (triggerEl) {
    const r = triggerEl.getBoundingClientRect();
    left = r.right - mw;
    top = preferAbove ? (r.top - mh - 4) : (r.bottom + 4);
    if (left < pad) left = r.left;
    if (!preferAbove && top + mh > window.innerHeight - pad) top = r.top - mh - 4;
    if (preferAbove && top < pad) top = r.bottom + 4;
  } else {
    left = pad;
    top = pad;
  }
  if (left + mw > window.innerWidth - pad) left = Math.max(pad, window.innerWidth - mw - pad);
  if (top + mh > window.innerHeight - pad) top = Math.max(pad, window.innerHeight - mh - pad);
  if (top < pad) top = pad;
  if (left < pad) left = pad;
  menu.style.left = `${Math.round(left)}px`;
  menu.style.top = `${Math.round(top)}px`;
}

function renderSessionMain(session) {
  const menu = $('#sessionMenu');
  const archived = (session.archived_at || 0) > 0;
  const pinned = (session.pinned_at || 0) > 0;
  const running = !!session.running;
  const isChat = session.mode === 'chat';
  const isTalk = session.mode === 'talk';
  const { icon } = deps;

  const item = (act, ic, label, { danger = false, disabled = false, title = '', tail = '' } = {}) =>
    `<button type="button" class="ctx-item${danger ? ' is-danger' : ''}" role="menuitem" data-act="${act}"${disabled ? ' disabled' : ''}${title ? ` title="${title}"` : ''}>${icon(ic)}<span>${label}</span>${tail}</button>`;

  const parts = [];
  if (!archived) {
    parts.push(item(pinned ? 'unpin' : 'pin', 'pin', pinned ? '取消置顶' : '置顶'));
    parts.push(item('rename', 'edit', '重命名'));
    if (isChat) {
      parts.push(item('open-group', 'folder', '移到分组', { tail: `<span class="ctx-tail">${icon('right')}</span>` }));
    }
    if (isTalk) {
      parts.push('<div class="ctx-sep" role="separator"></div>');
      parts.push(item('handoff-chat', 'grid', '带入通用模式', { disabled: running, title: running ? '正在回复中，稍后再转' : '把这段聊天带到通用模式继续处理' }));
      parts.push(item('handoff-code', 'code', '带入代码模式', { disabled: running, title: running ? '正在回复中，稍后再转' : '选一个项目文件夹，把这段讨论带到代码模式' }));
      parts.push('<div class="ctx-sep" role="separator"></div>');
    }
    parts.push(item('archive', 'archive', '归档', { disabled: running, title: running ? '正在进行中，先停下再归档' : '' }));
  } else {
    parts.push(item('unarchive', 'unarchive', '取消归档'));
    parts.push(item('rename', 'edit', '重命名'));
  }
  parts.push('<div class="ctx-sep" role="separator"></div>');
  parts.push(item('batch', 'checkSq', '批量管理'));
  parts.push('<div class="ctx-sep" role="separator"></div>');
  parts.push(item('delete', 'trash', '删除', { danger: true, disabled: running, title: running ? '正在进行中，先停下再删' : '' }));

  menu.innerHTML = parts.join('');
}

function renderGroupPicker({ groups, currentGroupId = '', allowClear = false, showBack = false, title = '移到分组' }) {
  const menu = $('#sessionMenu');
  const { icon, esc } = deps;
  const head = showBack
    ? `<div class="ctx-subhead"><button type="button" class="icon-btn" data-sub-back aria-label="返回">${icon('left')}</button><span>${esc(title)}</span></div>`
    : `<div class="ctx-title">${esc(title)}</div>`;
  const rows = groups.map((g) => {
    const on = currentGroupId && g.id === currentGroupId;
    return `<button type="button" class="ctx-item${on ? ' is-on' : ''}" role="menuitemradio" aria-checked="${on}" data-pick-group="${esc(g.id)}">
      ${icon('folder')}<span class="ctx-gname">${esc(g.name)}</span><span class="ctx-chk">${on ? icon('check') : ''}</span></button>`;
  }).join('');
  const listHtml = groups.length
    ? `<div class="ctx-glist">${rows}</div>`
    : '<div class="ctx-empty">还没有分组，在下面新建一个</div>';
  const clearHtml = allowClear
    ? `<button type="button" class="ctx-item" role="menuitem" data-pick-group="">${icon('x')}<span>移出分组</span></button>`
    : '';
  const formHtml = `<form class="ctx-newgrp" data-newgrp-form>
    <input type="text" name="gname" placeholder="输入新分组名…" maxlength="40" aria-label="新分组名称" autocomplete="off">
    <button type="submit" class="btn btn-pri btn-sm">新建</button>
  </form>`;
  menu.innerHTML = `${head}${listHtml}${clearHtml}<div class="ctx-sep" role="separator"></div>${formHtml}`;
}

export function openSessionMenu(session, { rowEl, triggerEl, x, y } = {}) {
  if (!session) return;
  const menu = $('#sessionMenu');
  if (!menu.hidden && openFor?.kind === 'session' && openFor?.id === session.id && triggerEl && openFor?.triggerEl === triggerEl) {
    closeSessionMenu();
    return;
  }
  closeSessionMenu();
  openFor = { kind: 'session', id: session.id, session, rowEl, triggerEl, x, y, sub: false };
  rowEl?.classList.add('menu-open');
  triggerEl?.setAttribute('aria-expanded', 'true');

  renderSessionMain(session);
  menu.hidden = false;
  placeMenu(menu, { triggerEl, x, y });
  menu.querySelector('.ctx-item:not(:disabled)')?.focus({ preventScroll: true });
}

export function openGroupPicker({ triggerEl, groups, currentGroupId = '', allowClear = false, title = '移到分组', onPick, onCreate } = {}) {
  const menu = $('#sessionMenu');
  if (!menu.hidden && openFor?.kind === 'group' && triggerEl && openFor?.triggerEl === triggerEl) {
    closeSessionMenu();
    return;
  }
  closeSessionMenu();
  openFor = { kind: 'group', triggerEl, picker: { groups, currentGroupId, allowClear, title, onPick, onCreate } };
  triggerEl?.setAttribute('aria-expanded', 'true');

  renderGroupPicker({ groups, currentGroupId, allowClear, showBack: false, title });
  menu.hidden = false;
  placeMenu(menu, { triggerEl, preferAbove: true });
  const focusEl = groups.length ? menu.querySelector('.ctx-item') : menu.querySelector('input[name="gname"]');
  focusEl?.focus({ preventScroll: true });
}

export function closeSessionMenu({ restoreFocus = false } = {}) {
  const menu = $('#sessionMenu');
  if (menu.hidden) return;
  menu.hidden = true;
  openFor?.rowEl?.classList.remove('menu-open');
  openFor?.triggerEl?.setAttribute('aria-expanded', 'false');
  const back = restoreFocus ? (openFor?.triggerEl || openFor?.rowEl) : null;
  openFor = null;
  back?.focus?.({ preventScroll: true });
}

async function onMenuClick(e) {
  if (!openFor) return;
  const back = e.target.closest('[data-sub-back]');
  if (back && openFor.kind === 'session') {
    e.stopPropagation();
    openFor.sub = false;
    renderSessionMain(openFor.session);
    placeMenu($('#sessionMenu'), { triggerEl: openFor.triggerEl, x: openFor.x, y: openFor.y });
    $('#sessionMenu').querySelector('.ctx-item:not(:disabled)')?.focus({ preventScroll: true });
    return;
  }
  const pick = e.target.closest('[data-pick-group]');
  if (pick) {
    e.stopPropagation();
    const gid = pick.dataset.pickGroup;
    if (openFor.kind === 'group') {
      const fn = openFor.picker?.onPick;
      closeSessionMenu();
      fn?.(gid);
    } else {
      const { id } = openFor;
      closeSessionMenu();
      deps.onMoveGroup(id, gid);
    }
    return;
  }
  const btn = e.target.closest('[data-act]');
  if (!btn || btn.disabled) return;
  e.stopPropagation();
  const act = btn.dataset.act;
  if (act === 'open-group' && openFor.kind === 'session') {
    openFor.sub = true;
    const groups = deps.getGroups();
    const cur = openFor.session.group_id || '';
    renderGroupPicker({ groups, currentGroupId: cur, allowClear: !!cur, showBack: true, title: '移到分组' });
    placeMenu($('#sessionMenu'), { triggerEl: openFor.triggerEl, x: openFor.x, y: openFor.y });
    const focusEl = groups.length ? $('#sessionMenu').querySelector('.ctx-item') : $('#sessionMenu').querySelector('input[name="gname"]');
    focusEl?.focus({ preventScroll: true });
    return;
  }
  const { id, rowEl } = openFor;
  closeSessionMenu();
  deps.onAction(act, id, rowEl);
}

async function onMenuSubmit(e) {
  const form = e.target.closest('[data-newgrp-form]');
  if (!form || !openFor) return;
  e.preventDefault();
  e.stopPropagation();
  const inp = form.querySelector('input[name="gname"]');
  const name = inp.value.trim();
  if (!name) { inp.focus(); return; }
  const btn = form.querySelector('button[type="submit"]');
  btn.disabled = true;
  try {
    if (openFor.kind === 'group') {
      const fn = openFor.picker?.onCreate;
      closeSessionMenu();
      await fn?.(name);
    } else {
      const { id } = openFor;
      closeSessionMenu();
      await deps.onCreateGroupAndMove(id, name);
    }
  } catch {
    btn.disabled = false;
  }
}

function onKey(e) {
  const menu = $('#sessionMenu');
  if (menu.hidden) return;
  if (e.key === 'Escape') {
    e.preventDefault();
    e.stopPropagation();
    closeSessionMenu({ restoreFocus: true });
    return;
  }
  if (document.activeElement?.tagName === 'INPUT') return;
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
    e.preventDefault();
    e.stopPropagation();
    const items = [...menu.querySelectorAll('.ctx-item:not(:disabled)')];
    if (!items.length) return;
    const i = items.indexOf(document.activeElement);
    const next = e.key === 'ArrowDown' ? (i + 1) % items.length : (i - 1 + items.length) % items.length;
    items[next].focus();
  }
}
