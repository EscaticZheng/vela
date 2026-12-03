// 嵌在应用里的浏览器窗格：AI 用浏览器时就是这个窗格，用户看得见、随时能自己点（登录、过人机验证都直接在这里做）。
//
// 核心（Python）用 Playwright 驱动它。不给 Electron 开 --remote-debugging-port：那个端口没有鉴权，还会把应用自己的
// 界面一起交出去（界面能拿到核心的令牌）。这里把窗格这一个 webContents 的 debugger 包成一个「只有这一页的浏览器」
// 的 CDP 端点，地址里带随机令牌、只听 127.0.0.1，经环境变量 VELA_PANE 交给核心。
//
// 浏览器级的命令（Browser.* / Target.*）由这里应付：Playwright 连上来时要的那几条答一个合理的值，其余回空结果；
// 带 sessionId 的页面命令原样转给 debugger。⚠️ Playwright 把 targetId 当主框架 id 用（Chromium 里两者相同），
// 所以 targetId 必须是 Page.getFrameTree 里主框架的 id，随便起一个名字的话第一次 goto 就报「Frame has been detached」。
//
// 下载：Playwright 的下载事件要浏览器级的 Browser.downloadWillBegin，这里没有。改由 session 的 will-download
// 存进「下载」文件夹（重名加序号），核心通过 GET /<令牌>/downloads 取。

const { WebContentsView, shell, screen } = require('electron');
const http = require('node:http');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const PARTITION = 'persist:vela-browser'; // 登录状态记在这里，和应用界面、用户平时的浏览器都分开
const SID = 'vela-page';

// ---- 最小的 WebSocket 服务端（只收发文本帧，够 CDP 用）----
function wsAccept(key) { return crypto.createHash('sha1').update(key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64'); }
function wsFrame(str) {
  const p = Buffer.from(str, 'utf8');
  const n = p.length;
  let h;
  if (n < 126) h = Buffer.from([0x81, n]);
  else if (n < 65536) { h = Buffer.alloc(4); h[0] = 0x81; h[1] = 126; h.writeUInt16BE(n, 2); }
  else { h = Buffer.alloc(10); h[0] = 0x81; h[1] = 127; h.writeBigUInt64BE(BigInt(n), 2); }
  return Buffer.concat([h, p]);
}
function wsParser(onText, onClose) {
  let buf = Buffer.alloc(0);
  let parts = [];
  return (chunk) => {
    buf = Buffer.concat([buf, chunk]);
    for (;;) {
      if (buf.length < 2) return;
      const fin = buf[0] & 0x80, op = buf[0] & 0x0f, masked = buf[1] & 0x80;
      let len = buf[1] & 0x7f, off = 2;
      if (len === 126) { if (buf.length < 4) return; len = buf.readUInt16BE(2); off = 4; }
      else if (len === 127) { if (buf.length < 10) return; len = Number(buf.readBigUInt64BE(2)); off = 10; }
      const mOff = off;
      if (masked) off += 4;
      if (buf.length < off + len) return;
      let p = buf.subarray(off, off + len);
      if (masked) { const m = buf.subarray(mOff, mOff + 4); p = Buffer.from(p.map((b, i) => b ^ m[i & 3])); }
      buf = buf.subarray(off + len);
      if (op === 8) { onClose(); return; }
      if (op === 1 || op === 0) {
        parts.push(p);
        if (fin) { onText(Buffer.concat(parts).toString('utf8')); parts = []; }
      }
    }
  };
}

function uniquePath(dir, name) {
  const ext = path.extname(name);
  const stem = path.basename(name, ext) || '下载的文件';
  let p = path.join(dir, stem + ext);
  for (let i = 1; fs.existsSync(p); i++) p = path.join(dir, `${stem} (${i})${ext}`);
  return p;
}

// win：主窗口；send(channel, data)：发给界面；downloadsDir：存下载的地方；log：写进 core.log
function createPane({ win, send, downloadsDir, log = () => {} }) {
  const view = new WebContentsView({
    webPreferences: { partition: PARTITION, sandbox: true, contextIsolation: true, nodeIntegration: false, backgroundThrottling: false },
  });
  const wc = view.webContents;
  view.setVisible(false);
  win.contentView.addChildView(view);
  wc.loadURL('about:blank');

  let want = false; // 界面说窗格开着
  let covered = false; // 界面上有模态对话框，窗格得让开（原生视图压在网页内容上面，对话框会被它挡住）
  let bounds = null;
  // getBoundingClientRect 返回的是主窗口缩放后的 CSS 像素，而 WebContentsView.setBounds 要的是窗口 DIP 坐标；
  // 主窗口缩放（如 ⌘/Ctrl + +/-）时不乘回 zoomFactor，窗格就会偏移、盖住聊天区或顶部提示条。
  // 用左右/上下边界各自换算再相减避免宽高亚像素误差，并钳在窗口内容区内兜底。
  const toDipBounds = (b) => {
    const z = Number.isFinite(b.zoom) && b.zoom > 0 ? b.zoom : (win.webContents.getZoomFactor() || 1);
    const rawX = Number(b.x) || 0;
    const rawY = Number(b.y) || 0;
    const rawW = Math.max(0, Number(b.width) || 0);
    const rawH = Math.max(0, Number(b.height) || 0);
    let x = Math.round(rawX * z);
    let y = Math.round(rawY * z);
    let right = Math.round((rawX + rawW) * z);
    let bottom = Math.round((rawY + rawH) * z);
    const [cw, ch] = win.isDestroyed() ? [0, 0] : win.getContentSize();
    if (cw > 0 && ch > 0) {
      x = Math.max(0, Math.min(cw, x));
      y = Math.max(0, Math.min(ch, y));
      right = Math.max(x, Math.min(cw, right));
      bottom = Math.max(y, Math.min(ch, bottom));
    }
    return { x, y, width: Math.max(0, right - x), height: Math.max(0, bottom - y) };
  };
  // 窗格窄（常见 500–700px），部分响应式网页在 767px 以下会把侧栏/工作区切成抽屉，
  // AI 点被盖住的按钮一律超时，用户看到的也不是平时的样子（11-03 实测 588px）。所以窄的时候把网页缩小，
  // 让它的 CSS 视口至少有 DESKTOP_W 宽、拿到桌面布局。用户自己缩放过（Ctrl/⌘ + 滚轮、+/-）就以用户的为准，
  // 换到别的网站再接着自动。⚠️ Chromium 的缩放按站点记，换站点后会回到那个站点自己的值，所以导航完要重设。
  const DESKTOP_W = 1024;
  const MIN_ZOOM = 0.5;
  let autoZoom = 1;
  let userZoomed = false;
  // 本机预览包装页和 PDF 自带响应式排版/查看器，按 100% 原比例展示，不按桌面网页宽度缩小
  const isAdaptiveLocal = (u) => /^http:\/\/127\.0\.0\.1:\d+\/[^/]+\/__preview__\//i.test(u)
    || /^http:\/\/127\.0\.0\.1:\d+\/.*\.pdf(?:[?#]|$)/i.test(u);
  const fitZoom = () => {
    const url = wc.getURL();
    if (userZoomed || !bounds || bounds.width <= 0 || !/^https?:/i.test(url)) return;
    const z = isAdaptiveLocal(url) ? 1 : Math.max(MIN_ZOOM, Math.min(1, bounds.width / DESKTOP_W));
    autoZoom = Math.round(z * 100) / 100;
    if (Math.abs(wc.getZoomFactor() - autoZoom) > 0.005) wc.setZoomFactor(autoZoom);
  };
  const apply = () => {
    if (win.isDestroyed()) return;
    const on = want && !covered && !!bounds && bounds.width > 0 && bounds.height > 0;
    if (on) view.setBounds(bounds);
    view.setVisible(on);
    fitZoom();
  };
  // 跨不同缩放比的显示器移动窗口时 DIP 尺寸可能没变、渲染进程不会触发 resize，重设一次让原生视图重新对齐
  let lastScale = 0;
  const checkScale = () => {
    if (win.isDestroyed()) return;
    const sf = screen.getDisplayMatching(win.getBounds()).scaleFactor;
    if (sf !== lastScale) {
      lastScale = sf;
      if (want && !covered && bounds) apply();
    }
  };
  win.on('moved', checkScale);
  screen.on('display-metrics-changed', checkScale);
  // 用户缩放：Electron 只报事件不自己缩，照浏览器的习惯做。0 = 回到自动
  const userZoom = (dir) => {
    userZoomed = true;
    const cur = wc.getZoomFactor();
    wc.setZoomFactor(Math.max(0.3, Math.min(3, Math.round((cur + (dir < 0 ? -0.1 : 0.1)) * 10) / 10)));
  };
  wc.on('zoom-changed', (_e, dir) => userZoom(dir === 'out' ? -1 : 1)); // Ctrl/⌘ + 滚轮、触控板捏合
  wc.on('before-input-event', (e, input) => {
    if (input.type !== 'keyDown' || !(input.control || input.meta) || input.alt) return;
    const k = input.key;
    if (k !== '=' && k !== '+' && k !== '-' && k !== '0') return;
    e.preventDefault(); // 不再交给菜单的缩放项，免得缩两次
    if (k === '0') { userZoomed = false; fitZoom(); } else userZoom(k === '-' ? -1 : 1);
  });
  let lastSiteKey = '';
  wc.on('did-navigate', (_e, url) => {
    let host = '';
    try { host = new URL(url).host; } catch { /* about:blank */ }
    const key = host + (isAdaptiveLocal(url) ? '#preview' : '');
    if (key !== lastSiteKey) userZoomed = false;
    lastSiteKey = key;
    fitZoom();
  });

  // 页面里新开窗口（target=_blank、window.open）：在窗格里打开，不另弹窗口
  wc.setWindowOpenHandler(({ url }) => {
    if (/^https?:/i.test(url)) wc.loadURL(url);
    return { action: 'deny' };
  });
  // 只开网页：file: / chrome: 之类一律不让进（窗格不在核心的文件范围管控里）
  wc.on('will-navigate', (e, url) => { if (!/^(https?:|about:blank)/i.test(url)) e.preventDefault(); });
  const nav = () => send('pane:nav', { url: wc.getURL(), title: wc.getTitle(), loading: wc.isLoading(), canBack: wc.navigationHistory.canGoBack() });
  for (const ev of ['did-start-loading', 'did-stop-loading', 'did-navigate', 'did-navigate-in-page', 'page-title-updated']) wc.on(ev, nav);
  wc.on('did-start-navigation', (_e, url, inPage, isMain) => { if (isMain && !inPage && /^https?:/i.test(url)) send('pane:activity', { url }); });

  // 下载：存进「下载」文件夹，等核心来取
  const downloads = []; // { seq, name, path, state, bytes }
  let seq = 0;
  wc.session.on('will-download', (_e, item) => {
    const dest = uniquePath(downloadsDir, item.getFilename());
    item.setSavePath(dest);
    const rec = { seq: ++seq, name: path.basename(dest), path: dest, state: 'progressing', bytes: 0 };
    downloads.push(rec);
    item.on('updated', () => { rec.bytes = item.getReceivedBytes(); });
    item.once('done', (_ev, state) => { rec.state = state; rec.bytes = item.getReceivedBytes(); });
  });

  // ---- CDP 端点 ----
  const token = crypto.randomBytes(24).toString('hex');
  let client = null; // 同一时间只服务一个连接（核心只有一个）；新来的顶掉旧的
  const server = http.createServer((req, res) => {
    const u = new URL(req.url, 'http://x');
    const json = (o) => { res.setHeader('content-type', 'application/json'); res.end(JSON.stringify(o)); };
    if (u.pathname === `/${token}/downloads`) {
      const since = Number(u.searchParams.get('since')) || 0;
      return json({ downloads: downloads.filter((d) => d.seq > since) });
    }
    if (u.pathname === `/${token}/release` && req.method === 'POST') {
      // 交给用户登录 / 验证：先把调试器整个松开、再重新载入这一页。调试器挂着时网页看得出来（爱企查这类会弹
      // 「请关闭浏览器调试窗口」，验证也过不去）；松开后用户面对的就是一个普通浏览器。核心之后再连上来时重新挂。
      if (client) { const c = client; client = null; c.end(); }
      try { if (wc.debugger.isAttached()) wc.debugger.detach(); } catch { /* 已经断了 */ }
      if (/^https?:/i.test(wc.getURL())) wc.reload();
      focus();
      return json({ ok: true });
    }
    if (u.pathname === `/${token}/focus` && req.method === 'POST') { // 把窗格亮出来、窗口拉到前面
      focus();
      return json({ ok: true });
    }
    res.statusCode = 404;
    res.end();
  });
  function focus() {
    send('pane:focus', {});
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
    wc.focus();
  }

  server.on('upgrade', async (req, sock) => {
    if (req.url !== `/${token}/devtools/browser` || !req.headers['sec-websocket-key']) { sock.destroy(); return; }
    sock.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${wsAccept(req.headers['sec-websocket-key'])}\r\n\r\n`);
    if (client) client.end();
    const me = { sock, end: () => sock.destroy() };
    client = me;
    const dbg = wc.debugger;
    try {
      if (!dbg.isAttached()) dbg.attach('1.3');
    } catch (e) {
      log(`浏览器窗格：接不上调试器：${e.message}\n`);
      sock.destroy();
      return;
    }
    const mainId = (await dbg.sendCommand('Page.getFrameTree')).frameTree.frame.id;
    const wsSend = (o) => { if (!sock.destroyed) sock.write(wsFrame(JSON.stringify(o))); };
    const targetInfo = () => ({ targetId: mainId, type: 'page', title: wc.getTitle(), url: wc.getURL(), attached: true, canAccessOpener: false, browserContextId: 'vela-ctx' });
    const onMsg = (_e, method, params, sessionId) => wsSend({ method, params, sessionId: sessionId || SID });
    dbg.on('message', onMsg);
    let announced = false;
    const browserCmd = (m) => {
      switch (m) {
        case 'Browser.getVersion':
          return { protocolVersion: '1.3', product: `Chrome/${process.versions.chrome}`, revision: '', userAgent: wc.getUserAgent(), jsVersion: process.versions.v8 };
        case 'Target.setAutoAttach':
          if (!announced) {
            announced = true;
            setImmediate(() => wsSend({ method: 'Target.attachedToTarget', params: { sessionId: SID, targetInfo: targetInfo(), waitingForDebugger: false } }));
          }
          return {};
        case 'Target.getTargetInfo': return { targetInfo: targetInfo() };
        case 'Target.getTargets': return { targetInfos: [targetInfo()] };
        case 'Target.getBrowserContexts': return { browserContextIds: [] };
        default: return {}; // setDownloadBehavior / grantPermissions / Browser.close …：窗格归外壳管，这里不照做
      }
    };
    sock.on('data', wsParser(async (text) => {
      let msg;
      try { msg = JSON.parse(text); } catch { return; }
      const { id, method, params, sessionId } = msg;
      const tail = sessionId ? { sessionId } : {};
      try {
        const result = sessionId
          ? await dbg.sendCommand(method, params || {}, sessionId === SID ? undefined : sessionId)
          : browserCmd(method);
        wsSend({ id, result: result || {}, ...tail });
      } catch (e) {
        wsSend({ id, error: { code: -32000, message: String(e.message || e) }, ...tail });
      }
    }, () => sock.end()));
    sock.on('close', () => {
      dbg.removeListener('message', onMsg);
      if (client === me) {
        client = null;
        try { dbg.detach(); } catch { /* 已经断了 */ }
      }
    });
    sock.on('error', () => {});
  });

  const ready = new Promise((resolve) => server.listen(0, '127.0.0.1', () => resolve(`ws://127.0.0.1:${server.address().port}/${token}`)));

  return {
    ready, // 解析成给核心的地址（VELA_PANE）：ws://…/<令牌>，devtools/browser 由核心拼
    setBounds(b) {
      if (!b) return;
      bounds = toDipBounds(b);
      apply();
    },
    show(on) { want = !!on; apply(); },
    cover(on) { covered = !!on; apply(); },
    back() { if (wc.navigationHistory.canGoBack()) wc.navigationHistory.goBack(); },
    reload() { wc.reload(); },
    // 用户点了对话里的网页文件 / 「运行中」的「在浏览器打开」：在这个窗格里开（不弹系统浏览器）。
    // 不走 focus()：那是交给用户登录用的，会挂上「请直接在下面登录」的提示条；导航一开始 pane:activity 就让窗格展开
    open(url) { if (/^https?:/i.test(String(url || ''))) wc.loadURL(url); },
    openExternal() { const u = wc.getURL(); if (/^https?:/i.test(u)) shell.openExternal(u); },
    state() { return { url: wc.getURL(), title: wc.getTitle(), loading: wc.isLoading(), canBack: wc.navigationHistory.canGoBack() }; },
    close() {
      screen.removeListener('display-metrics-changed', checkScale);
      server.close();
    },
  };
}

module.exports = { createPane };
