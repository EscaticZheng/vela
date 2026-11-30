// 两个嵌在主区域的管理页（共用 #memPage 容器，开着时对话区让位）：
// 1. 「例行任务」（page = 'routines'）：纯净单页，管定时 / 新文件触发的自动任务与开机自启；
//    由它在对话里提、用户在确认卡上点头（core/vela_core/routines.py），这里只看、暂停/恢复、现在做一次、删。
// 2. 「技能与记忆」（page = 'memory'）：三个独立签——
//    - 技能（skills）：装进来的能力包，支持在对话里 /名称 调用；
//    - 学会的做法（procs）：模型自己存的步骤和脚本（core/vela_core/procedures.py），只看和删；
//    - 记住的事（notes）：长期记忆与业务口径，可增删改查。
// 点侧栏的对话、新对话或按 Esc 就回到对话。

const $ = (s, el = document) => el.querySelector(s);

let m = null; // { api, toast, esc, icon, confirmInline, onToggle, useSkill, onSkillsChange }
let items = [];
let procs = [];
let rts = [];
let skills = [];
let personas = [];
let talkMemoryOn = true;
let noteFilter = 'all'; // 'all' | 'work' | 'talk' | 'talk:<pid>'
let login = null; // { supported, on, blocked }：开机自启
let closeText = ''; // 关掉窗口后还做不做（跟着设置「常规」里点关闭按钮时怎么办）
let editing = null; // 正在改的那条的 id；'new' = 新加
let page = 'routines'; // 'routines' | 'memory'
let tab = ''; // 'skills' | 'procs' | 'notes'（仅 page === 'memory' 时生效）
const TAB_KEY = 'vela.memTab';
const MEM_TABS = new Set(['skills', 'procs', 'notes']);

export function initMemoryPage(deps) {
  m = deps;
  try {
    const saved = localStorage.getItem(TAB_KEY) || '';
    if (MEM_TABS.has(saved)) tab = saved;
  } catch { /* 记不住就按有内容的签选 */ }
  $('#memoryClose').addEventListener('click', closeMemory);
  $('#memoryAdd').addEventListener('click', () => { editing = 'new'; render(); });
  $('#memorySearch').addEventListener('input', render);
  $('#memPage').addEventListener('click', onClick);
  $('#memTabs').addEventListener('click', (e) => {
    const b = e.target.closest('[data-tab]');
    if (b) setTab(b.dataset.tab);
  });
  $('#memPage').addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || e.target.closest('input, textarea')) return;
    e.preventDefault();
    closeMemory();
  });
}

export const isMemoryOpen = () => !$('#memPage').hidden;
export const currentMemoryPage = () => (isMemoryOpen() ? page : '');

function setTab(t) {
  if (!MEM_TABS.has(t) || t === tab) return;
  tab = t;
  editing = null;
  try { localStorage.setItem(TAB_KEY, t); } catch { /* 同上 */ }
  render();
  $('#memPage .mp-scroll').scrollTop = 0;
}

// to = 'routines' | 'memory' | 'skills' | 'procs' | 'notes'
export async function openMemory(to = 'memory') {
  editing = null;
  $('#memorySearch').value = '';
  if (to === 'routines') {
    page = 'routines';
  } else {
    page = 'memory';
    if (MEM_TABS.has(to)) {
      tab = to;
      try { localStorage.setItem(TAB_KEY, to); } catch { /* ignore */ }
    }
  }
  const was = isMemoryOpen();
  $('#memPage').hidden = false;
  document.body.classList.add('mem-open');
  m.onToggle?.(true);
  await load();
  if (page === 'memory' && !MEM_TABS.has(tab)) {
    tab = skills.length ? 'skills' : procs.length ? 'procs' : 'notes';
  }
  render();
  $('#memPage .mp-scroll').scrollTop = 0;
  if (page === 'memory') {
    $(`#memTabs [data-tab="${tab}"]`)?.focus({ preventScroll: true });
  } else if (!was) {
    $('#memoryClose')?.focus({ preventScroll: true });
  }
}

export function closeMemory() {
  if (!isMemoryOpen()) return;
  $('#memPage').hidden = true;
  document.body.classList.remove('mem-open');
  m.onToggle?.(false);
}

async function load() {
  try {
    let presets = null;
    let prefs = null;
    [items, procs, rts, skills, presets, prefs, login, closeText] = await Promise.all([
      m.api('GET', '/api/knowledge'),
      m.api('GET', '/api/procedures'),
      m.api('GET', '/api/routines'),
      m.api('GET', '/api/skills').catch(() => []),
      m.api('GET', '/api/talk/presets').catch(() => null),
      m.api('GET', '/api/prefs').catch(() => null),
      m.login ? m.login.get() : null,
      m.closeNote ? m.closeNote() : '',
    ]);
    personas = presets?.personas || [];
    talkMemoryOn = prefs?.talk_memory !== 'off';
    m.changed?.();
  } catch (e) { m.toast(e.message); items = []; procs = []; rts = []; skills = []; personas = []; }
  render();
}

const LAST = {
  done: '做完了', running: '正在做', ask: '在等你回答一个问题', denied: '你没同意，停下了', error: '没做成',
  missed: '错过了（当时 轻舟 没开）', interrupted: '中途被打断了', cancelled: '被停下了', step_cap: '没做完',
};
const day = (ts) => new Date(ts * 1000).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: 'numeric', minute: '2-digit' });
const dateOnly = (ts) => new Date(ts * 1000).toLocaleDateString('zh-CN');
const fileName = (f) => f.split(/[\\/]/).filter(Boolean).pop();
const isTalkScope = (sc) => sc === 'talk' || String(sc || '').startsWith('talk:');
const personaNameOf = (sc) => {
  if (!String(sc || '').startsWith('talk:')) return '';
  const pid = sc.slice(5);
  return personas.find((p) => p.id === pid)?.name || '已删角色';
};
const where = (scope) => {
  if (!scope) return '';
  if (scope === 'talk') return '对话 · 默认';
  if (scope.startsWith('talk:')) return `角色 · ${personaNameOf(scope)}`;
  return `仅限「${scope.split(/[\\/]/).filter(Boolean).pop()}」`;
};
const KIND_LABEL = { profile: '基础背景', milestone: '重要经历', preference: '偏好习惯', recent: '近期' };

function routineItem(r) {
  const e = m.esc;
  const bad = r.last_status === 'error' || r.last_status === 'denied' || r.last_status === 'step_cap';
  const last = r.last_at
    ? `${day(r.last_at)} · <span class="${bad ? 'rt-bad' : ''}">${LAST[r.last_status] || e(r.last_status)}</span>`
      + (r.last_status === 'error' && r.last_error ? `<span class="rt-err">${e(r.last_error)}</span>` : '')
      + (r.last_session && r.last_status !== 'missed' ? ` <button class="link-btn" data-ropen="${r.last_session}">看那次对话</button>` : '')
    : '还没做过';
  const next = !r.enabled ? '已暂停' : r.schedule.repeat === 'new_file' ? '来了新文件就做' : e(r.next_text);
  const state = !r.enabled ? '<span class="pill pill-off">已暂停</span>'
    : r.trial ? '<span class="pill pill-ok" title="前 3 次做完都提醒你看一眼">试运行</span>' : '<span class="pill pill-ok">运行中</span>';
  return `<article class="rt-card${r.enabled ? '' : ' paused'}">
    <div class="rt-top">
      <span class="rt-badge" aria-hidden="true">${m.icon('clock')}</span>
      <div class="rt-titles"><b>${e(r.title)}</b><span>${e(r.when)}</span></div>
      ${state}
    </div>
    <div class="rt-do"><span class="rt-lbl">每次做</span><span>${e(r.instruction)}</span></div>
    ${r.files.length ? `<div class="rt-files">${r.files.map((f) => `<span class="chip" title="${e(f)}">${m.icon('file')}<span class="n">${e(fileName(f))}</span></span>`).join('')}</div>` : ''}
    <dl class="rt-facts">
      <div><dt>下一次</dt><dd>${next}</dd></div>
      <div><dt>上一次</dt><dd>${last}</dd></div>
    </dl>
    ${r.calendar_note ? `<div class="rt-note">${e(r.calendar_note)}</div>` : ''}
    ${r.watch_error ? `<div class="rt-note rt-warn">${e(r.watch_error)}</div>` : ''}
    ${r.missed_at ? `<div class="rt-missed-in"><span>${r.pending?.length ? `有 ${r.pending.length} 份新文件还没做` : `${e(r.missed_text)} 那次没做`}（当时 轻舟 没开）</span>
      <button class="btn btn-pri btn-sm" data-rrun="${r.id}">现在补做</button></div>` : ''}
    <div class="rt-actions">
      <button class="btn btn-sec btn-sm" data-rrun="${r.id}">${m.icon('play')}现在做一次</button>
      <button class="btn btn-sec btn-sm" data-rtoggle="${r.id}">${m.icon(r.enabled ? 'pause' : 'redo')}${r.enabled ? '暂停' : '恢复'}</button>
      <span class="spacer"></span>
      <button class="icon-btn" data-rdel="${r.id}" aria-label="删掉这个例行任务" title="删掉">${m.icon('trash')}</button>
    </div>
  </article>`;
}

function skillItem(s) {
  const e = m.esc;
  return `<article class="sk-card">
    <div class="sk-top">
      <span class="sk-badge" aria-hidden="true">${m.icon('spark')}</span>
      <div class="sk-titles">
        <div class="sk-name-row"><b>${e(s.name)}</b><code class="sk-cmd">/${e(s.name)}</code></div>
        ${s.description ? `<p class="sk-desc">${e(s.description)}</p>` : ''}
      </div>
      <div class="sk-acts">
        <button type="button" class="btn btn-sec btn-sm" data-suse="${e(s.name)}">在对话里用</button>
        <button type="button" class="icon-btn" data-sdel="${e(s.path)}" aria-label="删掉这个技能" title="删掉">${m.icon('trash')}</button>
      </div>
    </div>
  </article>`;
}

function procItem(p) {
  const e = m.esc;
  const meta = `${p.uses ? `用过 ${p.uses} 次 · ` : ''}${dateOnly(p.updated_at)} 更新`;
  return `<article class="pr-card">
    <div class="pr-top">
      <span class="pr-badge" aria-hidden="true">${m.icon('list')}</span>
      <div class="pr-titles"><b>${e(p.title)}</b><span>${meta}</span></div>
      <button type="button" class="icon-btn" data-pdel="${p.id}" aria-label="删掉这个做法" title="删掉">${m.icon('trash')}</button>
    </div>
    <div class="rt-do"><span class="rt-lbl">什么时候用</span><span>${e(p.when_text)}</span></div>
    <details class="mem-more">
      <summary>查看步骤${p.script ? '和脚本' : ''}</summary>
      <div class="mem-more-body">
        <div class="mem-body">${e(p.steps)}</div>
        ${p.script ? `<pre class="mem-script">${e(p.script)}</pre>` : ''}
      </div>
    </details>
  </article>`;
}

function noteItem(it) {
  const e = m.esc;
  const sc = where(it.scope);
  const talk = isTalkScope(it.scope);
  const imp = Number(it.importance ?? 3);
  const pinned = imp >= 5;
  const tier = talk
    ? (pinned ? '<span class="nt-badge is-core" title="核心记忆，永不淡忘">核心</span>'
      : imp <= 2 ? '<span class="nt-badge is-recent" title="近期小细节，过一阵未再提起会自然淡忘">近期</span>'
        : '')
    : '';
  const kLabel = talk && KIND_LABEL[it.kind] && !(it.kind === 'recent' && imp <= 2)
    ? `<span class="nt-badge">${e(KIND_LABEL[it.kind])}</span>` : '';
  return `<article class="nt-card">
    <div class="nt-top">
      <div class="nt-title-row">
        <b>${e(it.title)}</b>
        ${sc ? `<span class="nt-scope${talk ? ' is-talk' : ''}">${e(sc)}</span>` : ''}
        ${tier}${kLabel}
      </div>
      <div class="nt-acts">
        ${talk ? `<button type="button" class="icon-btn nt-star${pinned ? ' is-on' : ''}" data-star="${it.id}" aria-label="${pinned ? '取消永不忘' : '设为永不忘'}" title="${pinned ? '已设为核心记忆（永不淡忘），点一下取消' : '设为核心记忆（永不淡忘）'}">${m.icon('star')}</button>` : ''}
        <button type="button" class="icon-btn" data-edit="${it.id}" aria-label="改这一条" title="改">${m.icon('edit')}</button>
        <button type="button" class="icon-btn" data-del="${it.id}" aria-label="删掉这一条" title="删掉">${m.icon('trash')}</button>
      </div>
    </div>
    <div class="mem-body">${e(it.content)}</div>
    <div class="mem-meta">
      <span class="nt-src">${it.source === 'user' ? '你写的' : 'AI 记的'}</span>
      <span aria-hidden="true">·</span>
      <span>${dateOnly(it.updated_at)}</span>
      ${it.keywords ? `<span aria-hidden="true">·</span><span>也叫：${e(it.keywords)}</span>` : ''}
    </div>
  </article>`;
}

const INTRO = {
  routines: '到点或来了新文件就自动做；关掉窗口后它留在后台照样做。要改时间或做什么，在对话里跟它说一声。',
  skills: '安装的能力包。在对话里输入 /技能名，或直接点右侧「在对话里用」即可调用。',
  procs: 'AI 做成过的一类重复工作，自己记下了步骤和脚本，下次遇到同类事会自动照着做；要改跟它说一声。',
  notes: 'AI 在对话里记下的口径、偏好与常用信息，每次对话都会参考。不对的随时改掉或删掉。',
};
const EMPTY = {
  routines: '还没有例行任务。在对话里说「每个工作日早上 9 点把……整理一份」或「这个文件夹来了新文件就……」，它会帮你设好。',
  skills: '还没有安装技能。把技能包放到助手目录里，或让 AI 帮你下载安装，就会出现在这里。',
  procs: '还没有学会的做法。同一类事做成一次，它会自己记下步骤和脚本。',
  notes: '还没有记住什么。对话里说到单位、格式要求、常用文件在哪，它会自己记下来；也可以点右上角「添加一条」。',
};
const PLACEHOLDER = {
  routines: '搜索例行任务',
  skills: '搜索技能',
  procs: '搜索学会的做法',
  notes: '搜索记住的事',
};

function renderBootBar() {
  const box = $('#memBoot');
  if (page !== 'routines' || !login?.supported) {
    box.hidden = true;
    box.innerHTML = '';
    return;
  }
  box.hidden = false;
  if (login.blocked) {
    box.innerHTML = '<div class="rt-boot rt-boot-warn"><span>开机自启被这台电脑的安全软件拦了，每天开机后打开一次 轻舟 就行。</span></div>';
    return;
  }
  box.innerHTML = `<div class="rt-boot">
    <span class="rt-boot-dot${login.on ? ' on' : ''}" aria-hidden="true"></span>
    <span class="rt-boot-text"><b>开机时自动打开</b> · ${login.on ? '已开启，开机后在后台待命' : '未开启，开机后需手动打开一次'}</span>
    <button type="button" class="btn btn-sec btn-sm" data-login="${login.on ? 0 : 1}">${login.on ? '关闭' : '开启'}</button>
  </div>`;
}

function renderNoteFilter() {
  const box = $('#memFilter');
  if (!box) return;
  if (page !== 'memory' || tab !== 'notes') {
    box.hidden = true;
    box.innerHTML = '';
    return;
  }
  box.hidden = false;
  const e = m.esc;
  const count = (fn) => items.filter(fn).length;
  const pills = [
    { id: 'all', label: '全部', n: items.length },
    { id: 'talk', label: '对话 · 默认', n: count((x) => x.scope === 'talk') },
    ...personas.map((p) => ({ id: `talk:${p.id}`, label: `角色 · ${p.name}`, n: count((x) => x.scope === `talk:${p.id}`) })),
    { id: 'work', label: '工作与项目', n: count((x) => !isTalkScope(x.scope)) },
  ];
  if (!pills.some((p) => p.id === noteFilter)) noteFilter = 'all';
  box.innerHTML = `<div class="mem-talk-bar">
      <span class="rt-boot-dot${talkMemoryOn ? ' on' : ''}" aria-hidden="true"></span>
      <span class="rt-boot-text"><b>对话长期记忆</b> · ${talkMemoryOn ? '已开启，自动记住重要经历与偏好，细枝末节会自然淡忘' : '已暂停，对话模式不再读取或沉淀记忆'}</span>
      <button type="button" class="btn btn-sec btn-sm" data-talk-mem="${talkMemoryOn ? 0 : 1}">${talkMemoryOn ? '暂停' : '开启'}</button>
    </div>
    <div class="mem-pills" role="tablist" aria-label="按来源筛选">
      ${pills.map((p) => `<button type="button" class="mem-pill${noteFilter === p.id ? ' is-on' : ''}" data-nfilter="${e(p.id)}">${e(p.label)}${p.n ? `<span class="n">${p.n}</span>` : ''}</button>`).join('')}
    </div>`;
}

function render() {
  const isRoutines = page === 'routines';
  if (!isRoutines && !MEM_TABS.has(tab)) {
    tab = skills.length ? 'skills' : procs.length ? 'procs' : 'notes';
  }
  const activeKey = isRoutines ? 'routines' : tab;
  const q = $('#memorySearch').value.trim().toLowerCase();
  const hit = (str) => !q || str.toLowerCase().includes(q);

  $('#memTitle').textContent = isRoutines ? '例行任务' : '技能与记忆';
  $('#memTabs').hidden = isRoutines;
  $('#memorySearch').placeholder = PLACEHOLDER[activeKey];

  if (!isRoutines) {
    for (const b of document.querySelectorAll('#memTabs [data-tab]')) {
      b.setAttribute('aria-selected', String(b.dataset.tab === tab));
      b.tabIndex = b.dataset.tab === tab ? 0 : -1;
      const n = { skills: skills.length, procs: procs.length, notes: items.length }[b.dataset.tab];
      $('.n', b).textContent = n || '';
    }
  }

  $('#memoryAdd').hidden = isRoutines || tab !== 'notes' || editing === 'new';
  let intro = INTRO[activeKey];
  if (isRoutines && closeText) intro = intro.replace('关掉窗口后它留在后台照样做', closeText);
  $('#memIntro').textContent = intro;
  renderBootBar();
  renderNoteFilter();

  const scopeOpts = (cur) => {
    const opts = [
      { v: '', l: '工作与通用' },
      { v: 'talk', l: '对话 · 默认角色' },
      ...personas.map((p) => ({ v: `talk:${p.id}`, l: `角色 · ${p.name}` })),
    ];
    if (cur && !opts.some((o) => o.v === cur)) opts.push({ v: cur, l: where(cur) || cur });
    return opts.map((o) => `<option value="${m.esc(o.v)}"${o.v === cur ? ' selected' : ''}>${m.esc(o.l)}</option>`).join('');
  };
  const defScope = (noteFilter === 'talk' || noteFilter.startsWith('talk:'))
    ? noteFilter
    : (noteFilter === 'all' && document.body.classList.contains('talk') ? 'talk' : '');
  const form = (e) => {
    const sc = e ? (e.scope || '') : defScope;
    const isCore = e ? Number(e.importance ?? 3) >= 5 : isTalkScope(sc);
    const kVal = e?.kind || (isTalkScope(sc) ? 'profile' : 'fact');
    return `<form class="nt-card mem-edit" data-form="${e ? e.id : 'new'}">
      <label>标题<input name="title" value="${m.esc(e?.title || '')}" maxlength="60" required></label>
      <label>内容<textarea name="content" rows="3" maxlength="600" required>${m.esc(e?.content || '')}</textarea></label>
      <div class="mem-edit-row">
        <label>归属<select name="scope">${scopeOpts(sc)}</select></label>
        <label>分类<select name="kind">
          <option value="profile"${kVal === 'profile' ? ' selected' : ''}>基础背景（跨模式了解）</option>
          <option value="milestone"${kVal === 'milestone' ? ' selected' : ''}>重要经历</option>
          <option value="preference"${kVal === 'preference' ? ' selected' : ''}>偏好与习惯</option>
          <option value="recent"${kVal === 'recent' ? ' selected' : ''}>近期近况</option>
          <option value="fact"${kVal === 'fact' ? ' selected' : ''}>常规条目</option>
        </select></label>
      </div>
      <label>别的叫法（可不填，空格隔开）<input name="keywords" value="${m.esc(e?.keywords || '')}"></label>
      <label class="mem-core-chk"><input type="checkbox" class="vela-chk" name="core"${isCore ? ' checked' : ''}><span>设为核心记忆（永不淡忘）</span></label>
      <div class="dlg-actions"><span class="spacer"></span><button type="button" class="btn btn-sec btn-sm" data-cancel>取消</button>
      <button type="submit" class="btn btn-pri btn-sm">保存</button></div></form>`;
  };

  let list = [];
  let html = '';
  if (isRoutines) {
    list = rts.filter((r) => hit(`${r.title} ${r.instruction} ${r.when}`));
    html = list.map(routineItem).join('');
  } else if (tab === 'skills') {
    list = skills.filter((s) => hit(`${s.name} ${s.description || ''}`));
    html = list.map(skillItem).join('');
  } else if (tab === 'procs') {
    list = procs.filter((p) => hit(`${p.title} ${p.when_text} ${p.steps}`));
    html = list.map(procItem).join('');
  } else {
    const byFilter = (x) => (noteFilter === 'all' ? true
      : noteFilter === 'work' ? !isTalkScope(x.scope)
        : x.scope === noteFilter);
    list = items.filter((e) => byFilter(e) && hit(`${e.title} ${e.content} ${e.keywords}`));
    html = (editing === 'new' ? form(null) : '') + list.map((e) => (editing === e.id ? form(e) : noteItem(e))).join('');
  }

  if (!list.length && editing !== 'new') {
    const total = { routines: rts.length, skills: skills.length, procs: procs.length, notes: items.length }[activeKey];
    html = `<div class="mp-empty">${total ? '没有找到相关条目。' : EMPTY[activeKey]}</div>`;
  }
  $('#memoryList').innerHTML = html;
  const f = $('#memoryList [data-form]');
  if (f) {
    f.addEventListener('submit', onSave);
    f.elements.title.focus(); // f.title 是表单自己的 title 属性，不是那个输入框
  }
}

async function onClick(e) {
  const nf = e.target.closest('[data-nfilter]');
  if (nf) { noteFilter = nf.dataset.nfilter; editing = null; return render(); }
  const tm = e.target.closest('[data-talk-mem]');
  if (tm) {
    const next = tm.dataset.talkMem === '1';
    try {
      await m.api('PUT', '/api/prefs', { talk_memory: next ? 'on' : 'off' });
      talkMemoryOn = next;
      render();
      m.toast(next ? '已开启对话长期记忆' : '已暂停对话长期记忆');
    } catch (err) { m.toast(err.message); }
    return;
  }
  const st = e.target.closest('[data-star]');
  if (st) {
    const it = items.find((x) => x.id === st.dataset.star);
    if (!it) return;
    const nextImp = Number(it.importance ?? 3) >= 5 ? 3 : 5;
    try {
      await m.api('PATCH', `/api/knowledge/${it.id}`, { importance: nextImp });
      m.toast(nextImp === 5 ? `已将「${it.title}」设为永不忘` : `已取消「${it.title}」的核心锁定`);
      return load();
    } catch (err) { return m.toast(err.message); }
  }
  const ed = e.target.closest('[data-edit]');
  if (ed) { editing = ed.dataset.edit; return render(); }
  if (e.target.closest('[data-cancel]')) { editing = null; return render(); }
  const lg = e.target.closest('[data-login]');
  if (lg) {
    const r = await m.login.set(lg.dataset.login === '1');
    if (r.blocked) m.toast('没设上：这台电脑的安全软件拦下了开机启动', 6000);
    return load();
  }
  const ropen = e.target.closest('[data-ropen]');
  if (ropen) return m.openSession(ropen.dataset.ropen);
  const rrun = e.target.closest('[data-rrun]');
  if (rrun) {
    rrun.disabled = true;
    try {
      const { session_id: sid } = await m.api('POST', `/api/routines/${rrun.dataset.rrun}/run`);
      return m.openSession(sid);
    } catch (err) { rrun.disabled = false; return m.toast(err.message); }
  }
  const rtog = e.target.closest('[data-rtoggle]');
  if (rtog) {
    const r = rts.find((x) => x.id === rtog.dataset.rtoggle);
    try { await m.api('PATCH', `/api/routines/${r.id}`, { enabled: !r.enabled }); } catch (err) { return m.toast(err.message); }
    return load();
  }
  const rdel = e.target.closest('[data-rdel]');
  if (rdel) {
    const r = rts.find((x) => x.id === rdel.dataset.rdel);
    if (!m.confirmInline(`删掉例行任务「${r?.title}」？以后不再自动做，学会的做法还留着。`)) return;
    try { await m.api('DELETE', `/api/routines/${r.id}`); } catch (err) { return m.toast(err.message); }
    return load();
  }
  const pdel = e.target.closest('[data-pdel]');
  if (pdel) {
    const p = procs.find((x) => x.id === pdel.dataset.pdel);
    if (!m.confirmInline(`删掉做法「${p?.title}」？下次做这类事会从头来。`)) return;
    try { await m.api('DELETE', `/api/procedures/${pdel.dataset.pdel}`); } catch (err) { return m.toast(err.message); }
    return load();
  }
  const suse = e.target.closest('[data-suse]');
  if (suse) return m.useSkill?.(suse.dataset.suse);
  const sdel = e.target.closest('[data-sdel]');
  if (sdel) {
    const s = skills.find((x) => x.path === sdel.dataset.sdel);
    if (!m.confirmInline(`删掉技能「${s?.name || ''}」？`)) return;
    try {
      await m.api('DELETE', `/api/skills?path=${encodeURIComponent(sdel.dataset.sdel)}`);
      m.onSkillsChange?.();
    } catch (err) { return m.toast(err.message); }
    return load();
  }
  const del = e.target.closest('[data-del]');
  if (del) {
    const it = items.find((x) => x.id === del.dataset.del);
    if (!m.confirmInline(`删掉「${it?.title}」？`)) return;
    try { await m.api('DELETE', `/api/knowledge/${del.dataset.del}`); } catch (err) { return m.toast(err.message); }
    load();
  }
}

async function onSave(e) {
  e.preventDefault();
  const f = e.target;
  const el = f.elements;
  const body = {
    title: el.title.value,
    content: el.content.value,
    keywords: el.keywords.value,
    scope: el.scope.value,
    kind: el.kind?.value || 'fact',
    importance: el.core?.checked ? 5 : 3,
  };
  try {
    if (f.dataset.form === 'new') await m.api('POST', '/api/knowledge', body);
    else await m.api('PUT', `/api/knowledge/${f.dataset.form}`, body);
  } catch (err) { return m.toast(err.message); }
  editing = null;
  load();
}
