// 输入框底下的「思考」：模型每一步动手前想多少（core 里是 prefs.think_chat / think_code，发给接口的 reasoning_effort）。
//   关 off / 低 low / 高 high / 最高 max
// 两个模式各记各的，默认对话关、代码高。11-04 评测两类任务正好相反：
//   代码任务开 high 步数减半（157 秒 49 步 → 102 秒 22 步）；
//   对话 / 网页 / 桌面短任务开 high 不减步数、平均慢约 45%，通过率一样。
// 和「手动 / 自动」「并行」并排放：都是「这活怎么干」。在哪个模式里调就只改那个模式；改了下一句话起生效。

const $ = (s, el = document) => el.querySelector(s);

const MODES_BY_MODE = {
  talk: [
    { id: 'off', name: '关', desc: '直接回答，最快；日常闲聊、问常识、翻译润色够用' },
    { id: 'low', name: '低', desc: '简单理清思路再答，兼顾速度与条理' },
    { id: 'high', name: '高', desc: '充分推理后再答，适合分析问题、梳理方案与推导' },
    { id: 'max', name: '最高', desc: '反复推敲后再答，最慢，留给复杂难题' },
  ],
  chat: [
    { id: 'off', name: '关', desc: '不想直接做，最快；查资料、整理、填表够用' },
    { id: 'low', name: '低', desc: '稍微想一下再做' },
    { id: 'high', name: '高', desc: '想清楚再做，复杂汇总和多步任务返工少' },
    { id: 'max', name: '最高', desc: '想得最多，也最慢，留给难题' },
  ],
  code: [
    { id: 'off', name: '关', desc: '不想直接改，最快；小改动和简单问答够用' },
    { id: 'low', name: '低', desc: '稍微想一下再改' },
    { id: 'high', name: '高', desc: '想清楚再动手，改代码、修 bug 返工少' },
    { id: 'max', name: '最高', desc: '想得最多，也最慢，留给棘手的架构或疑难 bug' },
  ],
};
const HEAD_BY_MODE = { talk: '回复前想多少 · 对话模式', chat: '动手前想多少 · 通用模式', code: '动手前想多少 · 代码模式' };
const LABEL = { off: '思考 · 关', low: '思考 · 低', high: '思考 · 高', max: '思考 · 最高' };

const DEFAULT = { talk: 'off', chat: 'off', code: 'high' };
const MODE_NAME = { talk: '对话', chat: '通用', code: '代码' };

let m = null; // { api, toast, esc }
const cur = { ...DEFAULT };
const mode = () => (document.body.classList.contains('code') ? 'code' : document.body.classList.contains('talk') ? 'talk' : 'chat');
const modesFor = (md) => MODES_BY_MODE[md] || MODES_BY_MODE.chat;

export function initThinkPicker(deps) {
  m = deps;
  $('#thinkBtn').addEventListener('click', (e) => { e.stopPropagation(); toggle(); });
  $('#thinkMenu').addEventListener('click', onClick);
  document.addEventListener('click', (e) => { if (!e.target.closest('#thinkWrap')) close(); });
  document.addEventListener('keydown', onKey, true);
  m.api('GET', '/api/prefs').then((p) => {
    for (const k of ['talk', 'chat', 'code']) if (LABEL[p[`think_${k}`]]) cur[k] = p[`think_${k}`];
    render();
  }).catch(() => {});
  // 切到另一个模式：按钮换成那个模式的档位
  new MutationObserver(render).observe(document.body, { attributes: true, attributeFilter: ['class'] });
}

function render() {
  const md = mode();
  const v = cur[md];
  const list = modesFor(md);
  if ($('#thinkLabel').textContent !== LABEL[v]) $('#thinkLabel').textContent = LABEL[v];
  $('#thinkBtn').title = `思考：${list.find((x) => x.id === v).desc}`;
  if (!$('#thinkMenu').hidden) paint();
}

function paint() {
  const check = '<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg>';
  const md = mode();
  const v = cur[md];
  const name = MODE_NAME[md] || '通用';
  const list = modesFor(md);
  const rows = list.map((x, i) => `<button type="button" class="pm-item" role="menuitemradio" aria-checked="${v === x.id}" data-think="${x.id}">
      <span class="pm-text"><span class="pm-name">${x.name}${DEFAULT[md] === x.id ? `<span class="pm-def">${name}模式默认</span>` : ''}</span><span class="pm-desc">${m.esc(x.desc)}</span></span>
      <span class="pm-check">${v === x.id ? check : ''}</span><span class="pm-key">${i + 1}</span></button>`).join('');
  $('#thinkMenu').innerHTML = `<div class="pm-h">${HEAD_BY_MODE[md] || `动手前想多少 · ${name}模式`}</div>${rows}<div class="pm-sep"></div>
    <p class="pm-note">三种模式各记各的，下一句话起生效。</p>`;
}

function toggle() {
  if ($('#thinkMenu').hidden) open(); else close();
}

function open() {
  paint();
  const menu = $('#thinkMenu');
  const r = $('#thinkBtn').getBoundingClientRect();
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
  $('#thinkBtn').setAttribute('aria-expanded', 'true');
  $('.pm-item[aria-checked="true"]', menu)?.focus({ preventScroll: true });
}

function close() {
  if ($('#thinkMenu').hidden) return;
  $('#thinkMenu').hidden = true;
  $('#thinkBtn').setAttribute('aria-expanded', 'false');
}

function onKey(e) {
  if ($('#thinkMenu').hidden) return;
  if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); $('#thinkBtn').focus(); return; }
  const list = modesFor(mode());
  const n = Number(e.key);
  if (n >= 1 && n <= list.length && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    e.stopPropagation();
    choose(list[n - 1].id);
  }
}

function onClick(e) {
  e.stopPropagation();
  const it = e.target.closest('[data-think]');
  if (it) choose(it.dataset.think);
}

async function choose(v) {
  try {
    const md = mode();
    await m.api('PUT', '/api/prefs', { [`think_${md}`]: v });
    cur[md] = v;
  } catch (err) { m.toast(err.message); return; }
  close();
  render();
  $('#input').focus({ preventScroll: true });
}
