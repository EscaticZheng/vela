// 对话模式输入框底下的「语气与角色」选择器：
// 上半区为 5 种内置说话语气（自然 / 利落 / 温暖 / 直率 / 专业），下半区为用户自定义角色预设（新建 / 编辑 / 删除 / 一键切换）。
// 仅在对话（talk）模式显示，下一句话起生效。

const $ = (s, el = document) => el.querySelector(s);

const IDEAS = [
  {
    label: '嘴毒老友',
    name: '嘴毒老友',
    prompt: '你是我认识十几年的损友，平时互怼惯了。说话带点吐槽和幽默，绝不端着，也不会顺着我瞎夸。我犯糊涂或者钻牛角尖时直接点醒我，该帮拿主意时又特别靠谱。',
  },
  {
    label: '深夜树洞',
    name: '深夜树洞',
    prompt: '像深夜在便利店门口陪朋友吹风聊天一样。话不用太多，先听我说完、接住我的情绪，不急着分析对错，也不急着列建议清单；聊着聊着顺其自然给点温暖实在的回应。',
  },
  {
    label: '杠精辩友',
    name: '杠精辩友',
    prompt: '你喜欢跟我对着干，专门从反面挑刺。我说什么观点，你都先试着找反例、问倒我、帮我把漏洞暴露出来，像酒吧里较真辩论的朋友一样过招，但别真吵架，也别说教。',
  },
];

let m = null; // { api, toast, esc, icon, confirmInline }
let data = { tones: [], personas: [], active_tone: 'natural', active_persona: '' };
let editingId = ''; // '' = 新建；非空 = 修改已有角色 id

export function initPersonaPicker(deps) {
  m = deps;
  $('#personaBtn').addEventListener('click', (e) => { e.stopPropagation(); toggle(); });
  $('#personaMenu').addEventListener('click', onMenuClick);
  document.addEventListener('click', (e) => { if (!e.target.closest('#personaWrap')) close(); });
  document.addEventListener('keydown', onKey, true);

  $('#personaCancel').addEventListener('click', () => $('#personaDlg').close());
  $('#personaIdeas').innerHTML = IDEAS.map((x, i) =>
    `<button type="button" class="btn btn-sec btn-sm per-idea" data-idea="${i}">${m.esc(x.label)}</button>`).join('');
  $('#personaIdeas').addEventListener('click', (e) => {
    const b = e.target.closest('[data-idea]');
    if (!b) return;
    const idea = IDEAS[Number(b.dataset.idea)];
    if (!idea) return;
    const f = $('#personaForm');
    f.pname.value = idea.name;
    f.pprompt.value = idea.prompt;
    $('#personaMsg').textContent = '';
    f.pprompt.focus();
  });
  $('#personaForm').addEventListener('submit', onFormSubmit);

  refresh();
}

async function refresh() {
  if (!m) return;
  try {
    data = await m.api('GET', '/api/talk/presets');
  } catch { return; }
  render();
}

function activePersona() {
  return data.active_persona ? data.personas.find((x) => x.id === data.active_persona) || null : null;
}

function activeTone() {
  return data.tones.find((x) => x.id === data.active_tone) || data.tones[0] || { id: 'natural', name: '自然', desc: '' };
}

function render() {
  const btn = $('#personaBtn');
  const lbl = $('#personaLabel');
  if (!btn || !lbl) return;
  const per = activePersona();
  if (per) {
    lbl.textContent = `角色 · ${per.name}`;
    btn.classList.add('is-custom');
    btn.title = `当前自定义角色：${per.name}\n${per.prompt.slice(0, 120)}${per.prompt.length > 120 ? '…' : ''}`;
  } else {
    const t = activeTone();
    lbl.textContent = `语气 · ${t.name}`;
    btn.classList.remove('is-custom');
    btn.title = `说话语气：${t.name}${t.desc ? `（${t.desc}）` : ''}`;
  }
  if (!$('#personaMenu').hidden) paint();
}

function paint() {
  const check = '<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg>';
  const hasPer = !!activePersona();
  const toneRows = data.tones.map((t, i) => {
    const on = !hasPer && t.id === data.active_tone;
    return `<button type="button" class="pm-item" role="menuitemradio" aria-checked="${on}" data-tone="${m.esc(t.id)}">
      <span class="pm-text"><span class="pm-name">${m.esc(t.name)}${t.id === 'natural' ? '<span class="pm-def">默认</span>' : ''}</span><span class="pm-desc">${m.esc(t.desc)}</span></span>
      <span class="pm-check">${on ? check : ''}</span><span class="pm-key">${i + 1}</span></button>`;
  }).join('');

  const perRows = data.personas.length
    ? data.personas.map((p) => {
      const on = data.active_persona === p.id;
      const preview = p.prompt.replace(/\s+/g, ' ').slice(0, 48) + (p.prompt.length > 48 ? '…' : '');
      const memTag = p.share_profile === false ? '白纸' : '知背景';
      return `<div class="per-row${on ? ' is-on' : ''}">
        <button type="button" class="pm-item per-pick" role="menuitemradio" aria-checked="${on}" data-persona="${m.esc(p.id)}" title="拥有独立专属记忆 · ${p.share_profile === false ? '不读取基础个人背景' : '了解你的基础背景'}">
          <span class="pm-text"><span class="pm-name">${m.esc(p.name)}<span class="pm-def">${memTag}</span></span><span class="pm-desc">${m.esc(preview)}</span></span>
          <span class="pm-check">${on ? check : ''}</span>
        </button>
        <div class="per-acts">
          <button type="button" class="icon-btn" data-per-edit="${m.esc(p.id)}" aria-label="编辑角色" title="编辑">${m.icon('edit')}</button>
          <button type="button" class="icon-btn" data-per-del="${m.esc(p.id)}" aria-label="删除角色" title="删除">${m.icon('trash')}</button>
        </div>
      </div>`;
    }).join('')
    : '<p class="pm-note">还没有自己的角色，可以捏一个顺手聊得来的。</p>';

  $('#personaMenu').innerHTML = `
    <div class="pm-h">说话语气 <span class="per-sub">共用默认记忆</span></div>
    ${toneRows}
    <div class="pm-sep"></div>
    <div class="pm-h per-h"><span>自定义角色 <span class="per-sub">各自独立记忆</span></span><button type="button" class="link-btn" data-per-new>+ 新建角色</button></div>
    ${perRows}
    <div class="pm-sep"></div>
    <p class="pm-note">仅作用于对话模式，下一句话起生效。</p>`;
}

function toggle() {
  if ($('#personaMenu').hidden) open(); else close();
}

function placeMenu(menu, btn) {
  const r = btn.getBoundingClientRect();
  const topEdge = ($('#titlebar')?.getBoundingClientRect().bottom || 44) + 10;
  const botEdge = window.innerHeight - 12;
  const availAbove = Math.floor(r.top - topEdge - 8);
  const availBelow = Math.floor(botEdge - r.bottom - 8);
  menu.classList.remove('is-down');
  menu.style.maxHeight = '';
  menu.style.left = '';
  const need = menu.scrollHeight;
  if (need > availAbove && availBelow > availAbove) {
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
}

async function open() {
  await refresh();
  paint();
  const menu = $('#personaMenu');
  menu.hidden = false;
  placeMenu(menu, $('#personaBtn'));
  $('#personaBtn').setAttribute('aria-expanded', 'true');
  ($('.pm-item[aria-checked="true"]', menu) || $('.pm-item', menu))?.focus({ preventScroll: true });
}

function close() {
  if ($('#personaMenu').hidden) return;
  $('#personaMenu').hidden = true;
  $('#personaBtn').setAttribute('aria-expanded', 'false');
}

function onKey(e) {
  if ($('#personaMenu').hidden) return;
  if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); $('#personaBtn').focus(); return; }
  const n = Number(e.key);
  if (n >= 1 && n <= data.tones.length && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    e.stopPropagation();
    chooseTone(data.tones[n - 1].id);
  }
}

async function onMenuClick(e) {
  e.stopPropagation();
  const toneBtn = e.target.closest('[data-tone]');
  if (toneBtn) return chooseTone(toneBtn.dataset.tone);
  const perBtn = e.target.closest('[data-persona]');
  if (perBtn) return choosePersona(perBtn.dataset.persona);
  if (e.target.closest('[data-per-new]')) { close(); return openDialog(null); }
  const ed = e.target.closest('[data-per-edit]');
  if (ed) {
    const it = data.personas.find((x) => x.id === ed.dataset.perEdit);
    close();
    if (it) openDialog(it);
    return;
  }
  const del = e.target.closest('[data-per-del]');
  if (del) {
    const it = data.personas.find((x) => x.id === del.dataset.perDel);
    if (!it) return;
    if (!m.confirmInline(`删掉角色「${it.name}」？ta 的专属记忆也会一起清除。`)) return;
    try {
      const r = await m.api('DELETE', `/api/talk/personas/${encodeURIComponent(it.id)}`);
      data = { tones: r.tones, personas: r.personas, active_tone: r.active_tone, active_persona: r.active_persona };
      render();
      m.toast(`已删除角色「${it.name}」`);
    } catch (err) { m.toast(err.message); }
  }
}

async function chooseTone(id) {
  try {
    await m.api('PUT', '/api/prefs', { talk_tone: id, talk_persona: '' });
    data.active_tone = id;
    data.active_persona = '';
  } catch (err) { m.toast(err.message); return; }
  close();
  render();
  const t = activeTone();
  m.toast(`已切到「${t.name}」语气，下一句话起生效`);
  $('#input').focus({ preventScroll: true });
}

async function choosePersona(pid) {
  try {
    await m.api('PUT', '/api/prefs', { talk_persona: pid });
    data.active_persona = pid;
  } catch (err) { m.toast(err.message); return; }
  close();
  render();
  const per = activePersona();
  if (per) m.toast(`已启用角色「${per.name}」，下一句话起生效`);
  $('#input').focus({ preventScroll: true });
}

function openDialog(it) {
  editingId = it ? it.id : '';
  const dlg = $('#personaDlg');
  const f = $('#personaForm');
  $('#personaDlgTitle').textContent = it ? `改一下「${it.name}」` : '新建角色';
  $('#personaSubmit').textContent = it ? '保存' : '保存并开聊';
  $('#personaIdeasWrap').hidden = !!it;
  f.pname.value = it ? it.name : '';
  f.pprompt.value = it ? it.prompt : '';
  if (f.share_profile) f.share_profile.checked = it ? (it.share_profile !== false) : true;
  $('#personaMsg').textContent = '';
  $('#personaSubmit').disabled = false;
  dlg.showModal();
  f.pname.focus();
}

async function onFormSubmit(e) {
  e.preventDefault();
  const f = $('#personaForm');
  const name = f.pname.value.trim();
  const prompt = f.pprompt.value.trim();
  const shareProfile = f.share_profile ? !!f.share_profile.checked : true;
  if (!name || !prompt) {
    $('#personaMsg').textContent = '角色名称和设定都要填';
    return;
  }
  $('#personaSubmit').disabled = true;
  try {
    const r = editingId
      ? await m.api('PUT', `/api/talk/personas/${encodeURIComponent(editingId)}`, { name, prompt, share_profile: shareProfile })
      : await m.api('POST', '/api/talk/personas', { name, prompt, share_profile: shareProfile, activate: true });
    data = { tones: r.tones, personas: r.personas, active_tone: r.active_tone, active_persona: r.active_persona };
    $('#personaDlg').close();
    render();
    m.toast(editingId ? `已更新角色「${name}」` : `已保存并启用「${name}」`);
    $('#input').focus({ preventScroll: true });
  } catch (err) {
    $('#personaMsg').textContent = err.message;
  }
  $('#personaSubmit').disabled = false;
}
