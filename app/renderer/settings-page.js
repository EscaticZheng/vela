// 设置：嵌在主区域的一页（和「它记得的」一样，开着时对话区让位），三个签：模型 / 常规（只 Windows）/ 帮助与更新。
// 这里管页面开关、切签和「模型」那一签；「常规」「帮助与更新」里的东西还在 app.js（关闭按钮怎么办、检查更新）。
//
// 模型：支持用户添加多个 OpenAI 兼容模型服务（以及可选的 vela.json 预置模型，core/vela_core/config.py ConfigStore），
// 点「用这个」切换，下一句话起生效。预置项只读；用户添加的均可修改或删除。

const $ = (s, el = document) => el.querySelector(s);

let m = null; // { api, toast, esc, icon, confirmInline, onToggle, onModelChange }
let list = { active: '', items: [] };
let editing = null; // 正在改的那个的 id；'new' = 新加
let tab = 'model';
const msgs = {}; // 每张卡片「试一下」的结果：{ [id]: { ok, text } }

// 常用厂商快捷预设（按 2026 年现行公开 API 模型 ID 维护）：降低从网页版迁入本地配置 API 的门槛
const PRESETS = [
  { id: 'deepseek', label: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', model: 'deepseek-flash', models: ['deepseek-flash', 'deepseek-v4-pro'], needKey: true },
  { id: 'openai', label: 'OpenAI', base_url: 'https://api.openai.com/v1', model: 'gpt-6.2-sol', models: ['gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-terra', 'gpt-6-luna'], needKey: true },
  { id: 'kimi', label: 'Kimi', base_url: 'https://api.moonshot.cn/v1', model: 'kimi-k3.1-pro', models: ['kimi-k3.1-pro', 'kimi-k3.1-pro-highspeed', 'kimi-k3'], needKey: true },
  { id: 'qwen', label: '通义千问', base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen3.5-plus', models: ['qwen3.5-plus', 'qwen3.5-flash', 'qwen3.8-max', 'qwen4-max'], needKey: true },
  { id: 'glm', label: '智谱 GLM', base_url: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-5.4', models: ['glm-5.4', 'glm-5.3', 'glm-5'], needKey: true },
  { id: 'siliconflow', label: '硅基流动', base_url: 'https://api.siliconflow.cn/v1', model: 'deepseek-ai/DeepSeek-V4-Flash', models: ['deepseek-ai/DeepSeek-V4-Flash', 'deepseek-ai/DeepSeek-V4-Pro', 'Qwen/Qwen3.8-Max', 'zai-org/GLM-5.3'], needKey: true },
  { id: 'openrouter', label: 'OpenRouter', base_url: 'https://openrouter.ai/api/v1', model: 'deepseek/deepseek-v4.1-flash', models: ['deepseek/deepseek-v4.1-flash', 'deepseek/deepseek-v4-pro', 'openai/gpt-6.2-sol', 'anthropic/claude-sonnet-5.5'], needKey: true },
  { id: 'ollama', label: '本地 Ollama', base_url: 'http://127.0.0.1:11434/v1', model: 'qwen3.8', models: ['qwen3.8', 'qwen3.8:27b', 'qwen3.6', 'qwen3.6:35b'], needKey: false },
];

export function initSettingsPage(deps) {
  m = deps;
  $('#setPageClose').addEventListener('click', closeSettingsPage);
  $('#setTabs').addEventListener('click', (e) => {
    const b = e.target.closest('[data-set-tab]');
    if (b) setTab(b.dataset.setTab);
  });
  $('#modelAdd').addEventListener('click', () => {
    editing = 'new';
    renderModels();
    const f = $('#modelCards [data-form="new"]');
    f?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    f?.base_url.focus({ preventScroll: true });
  });
  $('#modelCards').addEventListener('click', onClick);
  $('#modelCards').addEventListener('submit', onSubmit);
  document.addEventListener('keydown', (e) => {
    if (!isSettingsOpen() || e.key !== 'Escape' || e.target.closest('input, textarea') || document.querySelector('dialog[open]')) return;
    e.preventDefault();
    if (editing) { editing = null; renderModels(); return; }
    closeSettingsPage();
  });
}

export const isSettingsOpen = () => !$('#setPage').hidden;
export const settingsTab = () => tab;

export function setTab(t) {
  if (!$(`#setTabs [data-set-tab="${t}"]`) || $(`#setTabs [data-set-tab="${t}"]`).hidden) t = 'model';
  tab = t;
  for (const b of document.querySelectorAll('#setTabs [data-set-tab]')) {
    b.setAttribute('aria-selected', String(b.dataset.setTab === t));
    b.tabIndex = b.dataset.setTab === t ? 0 : -1;
  }
  for (const p of document.querySelectorAll('#setPage [data-set-pane]')) p.hidden = p.dataset.setPane !== t;
  $('#setPage .mp-scroll').scrollTop = 0;
}

// why：为什么被带到这一页（还没连上模型、发送时被拦下），显示在模型签顶上
export async function openSettingsPage(to, why = '') {
  const was = isSettingsOpen();
  $('#setPage').hidden = false;
  document.body.classList.add('set-open');
  if (!was) m.onToggle?.(true);
  $('#setWhy').textContent = why;
  $('#setWhy').hidden = !why;
  editing = null;
  setTab(to || 'model');
  await loadModels();
}

export function closeSettingsPage() {
  if (!isSettingsOpen()) return;
  $('#setPage').hidden = true;
  document.body.classList.remove('set-open');
  m.onToggle?.(false);
}

async function loadModels() {
  try { list = await m.api('GET', '/api/models'); } catch (e) { m.toast(e.message); }
  if (!list.items.length && !editing) editing = 'new';
  renderModels();
}

function host(u) {
  try { return new URL(u).host; } catch { return u || ''; }
}

function card(it) {
  const { esc, icon } = m;
  const on = it.id === list.active;
  const msg = msgs[it.id];
  const sub = it.builtin ? `${esc(it.model)} · 预置模型服务` : `${esc(it.model)} · ${esc(host(it.base_url))}`;
  return `<article class="md-card${on ? ' on' : ''}" data-mid="${esc(it.id)}">
    <div class="md-top">
      <span class="md-badge" aria-hidden="true">${it.builtin ? BUILDING : PLUG}</span>
      <div class="md-titles"><b>${esc(it.name || it.model)}${it.builtin ? '<span class="pill md-tag">预置</span>' : ''}</b><span>${sub}</span></div>
      ${on ? `<span class="pill pill-ok">${icon('check')}正在用</span>` : `<button type="button" class="btn btn-sec btn-sm" data-use="${esc(it.id)}">用这个</button>`}
    </div>
    ${msg ? `<p class="md-msg${msg.ok ? ' ok' : ' bad'}" aria-live="polite">${esc(msg.text)}</p>` : ''}
    <div class="md-actions">
      <button type="button" class="btn btn-sec btn-sm" data-test="${esc(it.id)}">试一下</button>
      <span class="spacer"></span>
      ${it.builtin ? '<span class="md-note">由预置配置提供，无需填写地址与密钥</span>' : `
      <button type="button" class="icon-btn" data-edit="${esc(it.id)}" aria-label="修改" title="修改">${icon('edit')}</button>
      <button type="button" class="icon-btn" data-del="${esc(it.id)}" aria-label="删掉这个模型" title="删掉">${icon('trash')}</button>`}
    </div>
  </article>`;
}

function form(it) {
  const { esc } = m;
  const id = it ? it.id : 'new';
  const presetsHtml = !it ? `<div class="md-presets" aria-label="常用厂商快捷填充">
    <span class="md-presets-lbl">快速填充</span>
    ${PRESETS.map((p) => `<button type="button" class="btn btn-sec btn-sm md-preset" data-preset="${esc(p.id)}">${esc(p.label)}</button>`).join('')}
  </div>` : '';
  return `<form class="md-card md-form" data-form="${esc(id)}" autocomplete="off">
    <b class="md-form-t">${it ? `修改「${esc(it.name || it.model)}」` : '添加模型服务'}</b>
    <p class="muted md-lead">支持任意 OpenAI 兼容接口（DeepSeek、OpenAI、Ollama、vLLM、LM Studio 等）。选一个常用服务商或手动填好后点「试一下」。</p>
    ${presetsHtml}
    <label>服务地址<input name="base_url" value="${esc(it?.base_url || '')}" placeholder="如 https://api.deepseek.com/v1 或 http://127.0.0.1:11434/v1" required></label>
    <div class="md-two">
      <label>模型名<input name="model" value="${esc(it?.model || '')}" placeholder="如 deepseek-flash / gpt-6.2-sol / qwen3.5-plus" list="modelNames" required></label>
      <label>显示名称（可不填）<input name="name" value="${esc(it?.name || '')}" placeholder="自己认得出就行" maxlength="40"></label>
    </div>
    <div class="model-picks" hidden></div>
    <label>密钥（没有可不填）<input name="api_key" type="password" value="${esc(it?.api_key || '')}" placeholder="${it?.api_key ? '' : '没有就空着'}"></label>
    <p class="md-msg" aria-live="polite"></p>
    <div class="dlg-actions">
      <button type="button" class="btn btn-sec" data-form-test>试一下</button>
      <span class="spacer"></span>
      <button type="button" class="btn btn-sec" data-form-cancel>取消</button>
      <button type="submit" class="btn btn-pri">${it ? '保存' : '保存并使用'}</button>
    </div>
  </form>`;
}

function renderModels() {
  const box = $('#modelCards');
  const html = list.items.map((it) => (editing === it.id ? form(it) : card(it)));
  if (editing === 'new') html.push(form(null));
  box.innerHTML = html.join('');
  $('#modelAdd').hidden = editing === 'new';
}

const fields = (f) => ({ base_url: f.base_url.value.trim(), model: f.model.value.trim(), name: f.name.value.trim(), api_key: f.api_key.value });

async function onClick(e) {
  const b = e.target.closest('button');
  if (!b) return;
  const f = b.closest('form');
  try {
    if (b.dataset.use) {
      list = await m.api('PUT', '/api/models/active', { id: b.dataset.use });
      renderModels();
      const it = list.items.find((x) => x.id === list.active);
      m.toast(`好，接下来用「${it?.name || it?.model}」，下一句话起生效`);
      m.onModelChange?.();
    } else if (b.dataset.test) {
      const id = b.dataset.test;
      msgs[id] = { ok: true, text: '正在连接…' };
      renderModels();
      const r = await m.api('POST', '/api/models/test', { id });
      msgs[id] = { ok: r.ok, text: r.message };
      renderModels();
    } else if (b.dataset.edit) {
      editing = b.dataset.edit;
      delete msgs[editing];
      renderModels();
    } else if (b.dataset.del) {
      const it = list.items.find((x) => x.id === b.dataset.del);
      if (!m.confirmInline(`删掉「${it?.name || it?.model}」？${it?.id === list.active && list.items.length > 1 ? '删掉后会自动切到另一个可用模型。' : ''}`)) return;
      list = await m.api('DELETE', `/api/models/${encodeURIComponent(b.dataset.del)}`);
      renderModels();
      m.onModelChange?.();
    } else if (b.hasAttribute('data-form-cancel')) {
      editing = null;
      renderModels();
    } else if (b.hasAttribute('data-form-test')) {
      await testForm(f);
    } else if (b.dataset.preset) {
      const p = PRESETS.find((x) => x.id === b.dataset.preset);
      if (p && f) {
        f.base_url.value = p.base_url;
        f.model.value = p.model;
        f.name.value = p.label;
        const picks = $('.model-picks', f);
        if (picks && p.models?.length) {
          picks.hidden = false;
          picks.innerHTML = p.models.map((x) => `<button type="button" class="btn btn-sec btn-sm" data-preset-model="${m.esc(x)}">${m.esc(x)}</button>`).join('');
        }
        for (const btn of f.querySelectorAll('.md-preset')) btn.classList.toggle('is-on', btn === b);
        const msg = $('.md-msg', f);
        if (msg) {
          msg.className = 'md-msg';
          msg.textContent = p.needKey ? `已填入 ${p.label} 地址，贴上 API Key 后点「试一下」或直接保存。` : `已填入本地 ${p.label} 地址，可直接点「试一下」检查本机模型。`;
        }
        (p.needKey ? f.api_key : f.model).focus({ preventScroll: true });
      }
    } else if (b.dataset.presetModel) {
      if (f) {
        f.model.value = b.dataset.presetModel;
        const activePreset = PRESETS.find((x) => f.base_url.value.trim() === x.base_url);
        if (activePreset) f.name.value = `${activePreset.label} · ${b.dataset.presetModel}`;
      }
    } else if (b.dataset.pick) { // 模型名对不上：点服务上有的那个，填上再试
      f.model.value = b.dataset.pick;
      await testForm(f);
    }
  } catch (err) { m.toast(err.message); }
}

async function testForm(f) {
  const msg = $('.md-msg', f);
  msg.className = 'md-msg';
  msg.textContent = '正在连接…';
  const id = f.dataset.form === 'new' ? '' : f.dataset.form;
  const r = await m.api('POST', '/api/models/test', { ...fields(f), id });
  msg.textContent = r.message;
  msg.className = `md-msg ${r.ok ? 'ok' : 'bad'}`;
  if (r.base_url) f.base_url.value = r.base_url; // 核心把地址补全过（加了 http://、/v1），让人看到实际用的是哪个
  const picks = $('.model-picks', f);
  const models = r.models || [];
  picks.hidden = !models.length;
  picks.innerHTML = models.map((x) => `<button type="button" class="btn btn-sec btn-sm" data-pick="${m.esc(x)}">${m.esc(x)}</button>`).join('');
  $('#modelNames').innerHTML = models.map((x) => `<option value="${m.esc(x)}">`).join('');
}

async function onSubmit(e) {
  e.preventDefault();
  const f = e.target.closest('form');
  const v = fields(f);
  try {
    if (f.dataset.form === 'new') {
      list = await m.api('POST', '/api/models', { ...v, activate: true });
      m.toast(`已保存，接下来用「${v.name || v.model}」`);
    } else {
      list = await m.api('PUT', `/api/models/${encodeURIComponent(f.dataset.form)}`, v);
      m.toast('已保存');
    }
    editing = null;
    renderModels();
    m.onModelChange?.();
  } catch (err) {
    const msg = $('.md-msg', f);
    msg.textContent = err.message;
    msg.className = 'md-msg bad';
  }
}

const BUILDING = '<svg class="ic" viewBox="0 0 24 24"><path d="M4 20V6l8-3 8 3v14"/><path d="M2 20h20M9 20v-4h6v4M8 9h2M14 9h2M8 13h2M14 13h2"/></svg>';
const PLUG = '<svg class="ic" viewBox="0 0 24 24"><path d="M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4"/></svg>';
