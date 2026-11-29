// 对话右侧消息缩略导航 + 底部快速回底胶囊：
// 1. 右侧常态是贴右边缘的极简刻度轨道（青绿标出当前位置），悬停/聚焦展开目录，点击平滑跳转并轻闪高亮；
//    少于 2 条用户消息、或在欢迎页 / 设置页 / 记忆页时完全隐藏，不占正文空间。
// 2. 向上阅读历史消息超过大半屏后，在输入框正上方浮出精致的「回到底部」胶囊（运行中变为青绿「回到最新」），
//    点击平滑滚回最底并同步右侧刻度，快到底部时优雅收起。

const $ = (s, el = document) => el.querySelector(s);

let esc = (s) => String(s ?? '');
let navEl = null;
let scrollerEl = null;
let threadEl = null;
let scrollBtnEl = null;
let scrollBtnLabelEl = null;

let items = [];       // [{ el, text, attach, imgs }]
let activeIdx = -1;
let lockIdx = -1;     // 点击跳转平滑滚动期间短暂锁定高亮，防止路过中间消息时乱跳
let lockTimer = 0;
let closeTimer = 0;
let rafId = 0;
let isOpen = false;
let flashTimer = 0;
let lastFlashed = null;
let scrollBtnVisible = false;
let jumpingToBottom = false;
let jumpBottomTimer = 0;

export function initMsgNav(deps = {}) {
  if (deps.esc) esc = deps.esc;
  navEl = $('#msgNav');
  scrollerEl = $('#scroller');
  threadEl = $('#thread');
  scrollBtnEl = $('#scrollBottomBtn');
  scrollBtnLabelEl = scrollBtnEl ? $('.sb-label', scrollBtnEl) : null;
  if (!navEl || !scrollerEl || !threadEl) return;

  navEl.innerHTML = `
    <div class="mn-rail" aria-hidden="false"></div>
    <div class="mn-pop" role="region" aria-label="对话消息目录">
      <div class="mn-head">
        <span class="mn-title">对话目录</span>
        <span class="mn-count mono"></span>
      </div>
      <div class="mn-list" role="list"></div>
      <div class="mn-foot" hidden>
        <button type="button" class="mn-bottom">
          <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M6 13l6 6 6-6"/></svg>
          <span>回到最新位置</span>
        </button>
      </div>
    </div>`;

  // 鼠标移入轨道或浮层展开，移出后短延迟收起，防止移过缝隙闪烁
  navEl.addEventListener('mouseenter', openPop);
  navEl.addEventListener('mouseleave', scheduleClose);
  navEl.addEventListener('focusin', openPop);
  navEl.addEventListener('focusout', (e) => {
    if (!navEl.contains(e.relatedTarget)) scheduleClose();
  });

  navEl.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-mn-idx]');
    if (btn) {
      e.stopPropagation();
      jumpTo(Number(btn.dataset.mnIdx));
      return;
    }
    if (e.target.closest('.mn-bottom')) {
      e.stopPropagation();
      jumpToBottom();
    }
  });

  if (scrollBtnEl) {
    scrollBtnEl.addEventListener('click', () => {
      jumpToBottom();
      scrollBtnEl.blur();
    });
  }

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && isOpen) {
      closePop();
      if (navEl.contains(document.activeElement)) document.activeElement.blur();
    }
  });

  // 监听对话 DOM 变化：切对话、发新消息、编辑重发、清空全自动同步
  const mo = new MutationObserver(scheduleRebuild);
  mo.observe(threadEl, { childList: true, attributes: true, attributeFilter: ['hidden'] });

  // 监听 AI 运行态（body.running），同步回底按钮文案与青绿呼吸点
  if (scrollBtnEl) {
    const bodyMo = new MutationObserver(syncRunningState);
    bodyMo.observe(document.body, { attributes: true, attributeFilter: ['class'] });
    syncRunningState();
  }

  // 监听滚动与视口 / 内容尺寸变化，实时更新当前刻度与回底按钮
  scrollerEl.addEventListener('scroll', scheduleSync, { passive: true });
  scrollerEl.addEventListener('scrollend', () => finishBottomJump(true), { passive: true });
  // 用户在平滑回底途中主动向上滚轮或操作滚动条，立即交还控制权
  scrollerEl.addEventListener('wheel', (e) => {
    if (jumpingToBottom && e.deltaY < 0) cancelBottomJump();
  }, { passive: true });
  scrollerEl.addEventListener('touchstart', cancelBottomJump, { passive: true });
  scrollerEl.addEventListener('pointerdown', cancelBottomJump, { passive: true });

  if (typeof ResizeObserver !== 'undefined') {
    const ro = new ResizeObserver(scheduleSync);
    ro.observe(scrollerEl);
    ro.observe(threadEl);
  }

  rebuild();
}

let rebuildQueued = false;
function scheduleRebuild() {
  if (rebuildQueued) return;
  rebuildQueued = true;
  queueMicrotask(() => {
    rebuildQueued = false;
    rebuild();
  });
}

function extractSummary(el) {
  const raw = ($('.u-text', el)?.textContent || '').replace(/\s+/g, ' ').trim();
  const attach = ($('.u-attach', el)?.textContent || '').replace(/\s+/g, ' ').trim();
  const imgs = el.querySelectorAll('.u-imgs img').length;
  let text = raw;
  if (!text || text === '（见图片）') {
    if (attach) text = attach;
    else if (imgs) text = imgs > 1 ? `（${imgs} 张图片）` : '（图片）';
    else text = '（空消息）';
  }
  return { el, text, attach, imgs };
}

function rebuild() {
  if (!navEl || !threadEl) return;
  if (threadEl.hidden) {
    items = [];
    activeIdx = -1;
    navEl.hidden = true;
    closePop();
    cancelBottomJump();
    setScrollBtnVisible(false);
    return;
  }
  const nodes = Array.from(threadEl.querySelectorAll(':scope > .u-msg'));
  items = nodes.map(extractSummary);

  // 少于 2 条用户消息时不显示右侧刻度导航，但单轮超长对话仍支持快速回底
  if (items.length < 2) {
    activeIdx = -1;
    navEl.hidden = true;
    closePop();
    syncScrollBtn();
    return;
  }

  navEl.hidden = false;
  const rail = $('.mn-rail', navEl);
  const list = $('.mn-list', navEl);
  const count = $('.mn-count', navEl);

  count.textContent = `${items.length} 条`;

  // 刻度密度自适应：消息很多时收紧间距，保持轨道精致
  rail.classList.toggle('dense', items.length > 16);

  rail.innerHTML = items.map((it, i) =>
    `<button type="button" class="mn-tick" data-mn-idx="${i}" aria-label="跳到第 ${i + 1} 条消息：${esc(it.text.slice(0, 40))}" title="${esc(it.text.slice(0, 80))}"><i></i></button>`
  ).join('');

  list.innerHTML = items.map((it, i) => {
    const short = it.text.length > 80 ? `${it.text.slice(0, 80)}…` : it.text;
    const tag = it.attach && it.text !== it.attach
      ? `<span class="mn-tag" title="${esc(it.attach)}">${esc(it.attach)}</span>`
      : (it.imgs && !/^（\d*\s*张?图片）$/.test(it.text) ? `<span class="mn-tag">图${it.imgs > 1 ? ` ×${it.imgs}` : ''}</span>` : '');
    return `<button type="button" class="mn-item" role="listitem" data-mn-idx="${i}" title="${esc(it.text.slice(0, 200))}">
      <span class="mn-num mono">${i + 1}</span>
      <span class="mn-body"><span class="mn-text">${esc(short)}</span>${tag}</span>
    </button>`;
  }).join('');

  activeIdx = -1;
  syncActive();
  syncScrollBtn();
}

function scheduleSync() {
  if (rafId) return;
  rafId = requestAnimationFrame(() => {
    rafId = 0;
    syncScrollBtn();
    syncActive();
  });
}

function setScrollBtnVisible(on) {
  if (!scrollBtnEl) return;
  scrollBtnVisible = on;
  scrollBtnEl.classList.toggle('visible', on);
  scrollBtnEl.setAttribute('aria-hidden', on ? 'false' : 'true');
  scrollBtnEl.tabIndex = on ? 0 : -1;
}

function syncRunningState() {
  if (!scrollBtnEl) return;
  const live = document.body.classList.contains('running');
  scrollBtnEl.classList.toggle('live', live);
  const text = live ? '回到最新' : '回到底部';
  if (scrollBtnLabelEl) scrollBtnLabelEl.textContent = text;
  scrollBtnEl.setAttribute('aria-label', text);
}

function syncScrollBtn() {
  if (!scrollBtnEl || !scrollerEl || !threadEl) return;
  if (threadEl.hidden || scrollerEl.clientHeight <= 0 || jumpingToBottom) {
    setScrollBtnVisible(false);
    return;
  }
  const viewH = scrollerEl.clientHeight;
  const distBottom = Math.max(0, scrollerEl.scrollHeight - scrollerEl.scrollTop - viewH);
  // 向上翻阅超过大半屏才出现，接近底部时优雅收起（带滞回区间避免临界点闪烁）
  const showThreshold = Math.max(280, Math.round(viewH * 0.55));
  const hideThreshold = 96;
  if (!scrollBtnVisible && distBottom >= showThreshold) {
    setScrollBtnVisible(true);
  } else if (scrollBtnVisible && distBottom <= hideThreshold) {
    setScrollBtnVisible(false);
  }
}

function syncActive() {
  if (!items.length || navEl.hidden) return;
  const scRect = scrollerEl.getBoundingClientRect();
  const distBottom = scrollerEl.scrollHeight - scrollerEl.scrollTop - scrollerEl.clientHeight;
  const foot = $('.mn-foot', navEl);
  if (foot) foot.hidden = distBottom < 140;

  let idx = lockIdx;
  if (idx < 0 || idx >= items.length) {
    idx = 0;
    const threshold = Math.min(140, scRect.height * 0.28);
    for (let i = 0; i < items.length; i++) {
      const top = items[i].el.getBoundingClientRect().top - scRect.top;
      if (top <= threshold) idx = i;
      else break;
    }
    // 如果已滚到最底且最后一条用户消息在视口内，则高亮最后一条
    if (distBottom <= 24) {
      const lastTop = items[items.length - 1].el.getBoundingClientRect().top - scRect.top;
      if (lastTop < scRect.height - 20) idx = items.length - 1;
    }
  }

  if (idx === activeIdx) return;
  activeIdx = idx;

  const ticks = navEl.querySelectorAll('.mn-tick');
  const rows = navEl.querySelectorAll('.mn-item');
  ticks.forEach((t, i) => t.classList.toggle('active', i === idx));
  rows.forEach((r, i) => {
    const on = i === idx;
    r.classList.toggle('active', on);
    if (on) r.setAttribute('aria-current', 'true');
    else r.removeAttribute('aria-current');
  });

  if (isOpen && rows[idx]) {
    rows[idx].scrollIntoView({ block: 'nearest' });
  }
}

function jumpTo(idx) {
  const it = items[idx];
  if (!it || !scrollerEl) return;
  cancelBottomJump();

  // 锁定高亮直到平滑滚动大致完成
  lockIdx = idx;
  clearTimeout(lockTimer);
  lockTimer = setTimeout(() => {
    lockIdx = -1;
    syncActive();
  }, 560);
  syncActive();

  const scRect = scrollerEl.getBoundingClientRect();
  const elRect = it.el.getBoundingClientRect();
  const targetTop = Math.max(0, scrollerEl.scrollTop + (elRect.top - scRect.top) - 24);
  scrollerEl.scrollTo({ top: targetTop, behavior: 'smooth' });

  // 目标用户气泡轻闪青绿微光，帮助视线瞬间定位
  if (lastFlashed) lastFlashed.classList.remove('nav-hit');
  clearTimeout(flashTimer);
  // 强制重排以支持连续点同一条也能重新触发动画
  void it.el.offsetWidth;
  it.el.classList.add('nav-hit');
  lastFlashed = it.el;
  flashTimer = setTimeout(() => {
    it.el.classList.remove('nav-hit');
    if (lastFlashed === it.el) lastFlashed = null;
  }, 1150);
}

function jumpToBottom() {
  if (!scrollerEl) return;
  if (items.length) {
    lockIdx = items.length - 1;
    clearTimeout(lockTimer);
    lockTimer = setTimeout(() => {
      lockIdx = -1;
      syncActive();
    }, 560);
    syncActive();
  }
  jumpingToBottom = true;
  setScrollBtnVisible(false);
  clearTimeout(jumpBottomTimer);
  const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches;
  if (reduced) {
    scrollerEl.scrollTop = scrollerEl.scrollHeight;
    finishBottomJump(false);
    return;
  }
  scrollerEl.scrollTo({ top: scrollerEl.scrollHeight, behavior: 'smooth' });
  // 兜底：平滑滚动结束或流式输出把总高拉长时，确保彻底贴紧最底
  jumpBottomTimer = setTimeout(() => finishBottomJump(true), 620);
}

function finishBottomJump(snap) {
  if (!jumpingToBottom) return;
  clearTimeout(jumpBottomTimer);
  jumpBottomTimer = 0;
  jumpingToBottom = false;
  if (snap && scrollerEl && !threadEl?.hidden) {
    const dist = scrollerEl.scrollHeight - scrollerEl.scrollTop - scrollerEl.clientHeight;
    if (dist > 2) scrollerEl.scrollTop = scrollerEl.scrollHeight;
  }
  syncScrollBtn();
}

function cancelBottomJump() {
  if (!jumpingToBottom) return;
  clearTimeout(jumpBottomTimer);
  jumpBottomTimer = 0;
  jumpingToBottom = false;
}

function openPop() {
  clearTimeout(closeTimer);
  if (isOpen || navEl.hidden) return;
  isOpen = true;
  navEl.classList.add('open');
  syncActive();
  const cur = $('.mn-item.active', navEl);
  if (cur) cur.scrollIntoView({ block: 'nearest' });
}

function scheduleClose() {
  clearTimeout(closeTimer);
  closeTimer = setTimeout(closePop, 160);
}

function closePop() {
  clearTimeout(closeTimer);
  if (!isOpen) return;
  isOpen = false;
  navEl.classList.remove('open');
}
