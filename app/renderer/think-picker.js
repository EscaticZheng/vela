// 输入框底下的「思考」：模型每一步动手前想多少（core 里是 prefs.think_chat / think_code，发给接口的 reasoning_effort）。
//   关 off / 低 low / 高 high / 最高 max
// 两个模式各记各的，默认对话关、代码高。11-04 评测两类任务正好相反：
//   代码任务开 high 步数减半（157 秒 49 步 → 102 秒 22 步）；
//   对话 / 网页 / 桌面短任务开 high 不减步数、平均慢约 45%，通过率一样。
// 和「手动 / 自动」「并行」并排放：都是「这活怎么干」。在哪个模式里调就只改那个模式；改了下一句话起生效。

const $ = (s, el = document) => el.querySelector(s);

const MODES = [
  { id: 'off', name: '关', desc: '不想直接做，最快；查资料、整理、填表够用' },
  { id: 'low', name: '低', desc: '稍微想一下再做' },
  { id: 'high', name: '高', desc: '想清楚再做，写代码这类的活返工少' },
  { id: 'max', name: '最高', desc: '想得最多，也最慢，留给难题' },
];
const LABEL = { off: '思考 · 关', low: '思考 · 低', high: '思考 · 高', max: '思考 · 最高' };

const DEFAULT = { chat: 'off', code: 'high' };

let m = null; // { api, toast, esc }
const cur = { ...DEFAULT };
const mode = () => (document.body.classList.contains('code') ? 'code' : 'chat');

export function initThinkPicker(deps) {
  m = deps;
  $('#thinkBtn').addEventListener('click', (e) => { e.stopPropagation(); toggle(); });
  $('#thinkMenu').addEventListener('click', onClick);
  document.addEventListener('click', (e) => { if (!e.target.closest('#thinkWrap')) close(); });
  document.addEventListener('keydown', onKey, true);
  m.api('GET', '/api/prefs').then((p) => {
    for (const k of ['chat', 'code']) if (LABEL[p[`think_${k}`]]) cur[k] = p[`think_${k}`];
    render();
  }).catch(() => {});
  // 切到另一个模式：按钮换成那个模式的档位
  new MutationObserver(render).observe(document.body, { attributes: true, attributeFilter: ['class'] });
}

function render() {
  const v = cur[mode()];
  if ($('#thinkLabel').textContent !== LABEL[v]) $('#thinkLabel').textContent = LABEL[v];
  $('#thinkBtn').title = `思考：${MODES.find((x) => x.id === v).desc}`;
  if (!$('#thinkMenu').hidden) paint();
}

function paint() {
  const check = '<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg>';
  const md = mode();
  const v = cur[md];
  const name = md === 'code' ? '代码' : '对话';
  const rows = MODES.map((x, i) => `<button type="button" class="pm-item" role="menuitemradio" aria-checked="${v === x.id}" data-think="${x.id}">
      <span class="pm-text"><span class="pm-name">${x.name}${DEFAULT[md] === x.id ? `<span class="pm-def">${name}模式默认</span>` : ''}</span><span class="pm-desc">${m.esc(x.desc)}</span></span>
      <span class="pm-check">${v === x.id ? check : ''}</span><span class="pm-key">${i + 1}</span></button>`).join('');
  $('#thinkMenu').innerHTML = `<div class="pm-h">动手前想多少 · ${name}模式</div>${rows}<div class="pm-sep"></div>
    <p class="pm-note">两个模式各记各的，下一句话起生效。</p>`;
}

function toggle() {
  if ($('#thinkMenu').hidden) open(); else close();
}

function open() {
  paint();
  // 菜单往上弹：欢迎页上输入框靠上，按按钮上方实际剩下的地方限高，放不下就在菜单里滚，不让顶上被窗口裁掉
  $('#thinkMenu').style.maxHeight = `${Math.max(160, $('#thinkBtn').getBoundingClientRect().top - 16)}px`;
  $('#thinkMenu').hidden = false;
  $('#thinkBtn').setAttribute('aria-expanded', 'true');
  $('.pm-item[aria-checked="true"]', $('#thinkMenu'))?.focus();
}

function close() {
  if ($('#thinkMenu').hidden) return;
  $('#thinkMenu').hidden = true;
  $('#thinkBtn').setAttribute('aria-expanded', 'false');
}

function onKey(e) {
  if ($('#thinkMenu').hidden) return;
  if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); $('#thinkBtn').focus(); return; }
  const n = Number(e.key);
  if (n >= 1 && n <= MODES.length && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    e.stopPropagation();
    choose(MODES[n - 1].id);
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
