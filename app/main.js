// 外壳：拉起 Python 核心、开窗口、替界面做只有主进程能做的事（选文件、用 WPS 打开、窗口按钮）。
// agent 循环、工具、状态都在核心里；这里不碰业务。

const { app, BrowserWindow, ipcMain, dialog, shell, Menu, globalShortcut, Notification, clipboard, Tray, nativeImage, nativeTheme } = require('electron');
const { spawn } = require('node:child_process');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');
const updater = require('./updater');
const { createPane } = require('./pane');

const IS_WIN = process.platform === 'win32';
const IS_MAC = process.platform === 'darwin';

// 能直接用系统默认程序打开的文件类型。shell.openPath 对 .exe / .bat 就是运行它，所以只放行文档类
const OPENABLE = new Set(['.docx', '.doc', '.xlsx', '.xlsm', '.xls', '.csv', '.tsv', '.pptx', '.ppt', '.pdf', '.txt', '.md',
  '.markdown', '.log', '.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.svg', '.ico', '.wps', '.et', '.dps', '.ofd',
  '.html', '.htm', '.json', '.xml', '.yaml', '.yml', '.toml', '.ini', '.conf', '.cfg', '.rtf', '.odt', '.ods', '.odp']);

// 开发 / 自动化测试用：换一个干净的数据目录，不碰本机正在用的那份
if (process.env.VELA_USER_DATA) app.setPath('userData', process.env.VELA_USER_DATA);

let core = null; // { proc, port, token }
let coreProc = null; // 已拉起的核心子进程（就绪前就有值，退出时一并清理）
let win = null;
let pane = null; // 嵌在窗口里的浏览器窗格（pane.js），AI 用浏览器时就用它
let quitting = false;
let closeChosen = () => {}; // createWindow 里换成真的：点 X 时问过了，照答的办

// 例行任务（core/vela_core/routines.py）要 轻舟 开着才会按时做：关窗口不等于退出（Windows 收到托盘、第一次问；Mac 留在 Dock），
// 托盘菜单里退出才真退。开机自启时（--hidden / Mac 的登录项）不弹窗口，只在托盘里。
// Windows 上托盘图标一启动就常驻：系统通知常年弹不出来（见 notify），叫人全靠托盘气泡；Mac 仍是用得上才放进菜单栏
// 只许开一个：托盘里还待着时用户又双击了图标，两个核心会把同一个例行任务各做一遍
if (!app.requestSingleInstanceLock()) { app.quit(); process.exit(0); }
const START_HIDDEN = process.argv.includes('--hidden') || (IS_MAC && app.getLoginItemSettings().wasOpenedAtLogin);
let tray = null;
let routineState = { count: 0, next: '' }; // 界面同步过来：开着的例行任务有几个、下一次是哪个
const shellPrefsFile = () => path.join(app.getPath('userData'), 'shell.json');
function shellPrefs() { try { return JSON.parse(fs.readFileSync(shellPrefsFile(), 'utf8')); } catch { return {}; } }
function saveShellPrefs(patch) {
  try { fs.writeFileSync(shellPrefsFile(), JSON.stringify({ ...shellPrefs(), ...patch })); } catch { /* 存不下就下次再问 */ }
}
// 外观主题：'system' | 'light' | 'dark'。直接设 nativeTheme.themeSource，让启动页和主界面在第 0 帧就按对应主题渲染，避免白闪
const THEMES = new Set(['system', 'light', 'dark']);
const getTheme = () => { const t = shellPrefs().theme; return THEMES.has(t) ? t : 'system'; };
const themeBg = () => (nativeTheme.shouldUseDarkColors ? '#141413' : '#fefdfb');
const themePayload = () => ({ mode: getTheme(), dark: nativeTheme.shouldUseDarkColors });
function applyTheme(mode) {
  const m = THEMES.has(mode) ? mode : 'system';
  nativeTheme.themeSource = m;
  if (win && !win.isDestroyed()) {
    win.setBackgroundColor(themeBg());
    win.webContents.send('theme:change', { mode: m, dark: nativeTheme.shouldUseDarkColors });
  }
}
nativeTheme.on('updated', () => {
  if (win && !win.isDestroyed()) {
    win.setBackgroundColor(themeBg());
    win.webContents.send('theme:change', themePayload());
  }
});
// 开发时登记的会是 electron 本体，不登记；VELA_FAKE_LOGIN 给自动化测试，只记在 shell.json 里。
// VELA_FAKE_LOGIN=blocked 假装被安全软件拦下（测界面上的说法）
const loginSupported = () => app.isPackaged || !!process.env.VELA_FAKE_LOGIN;
// Windows 上开机自启有两条路：注册表 Run 项（Electron 的 setLoginItemSettings）、「启动」文件夹里放快捷方式。
// 某些终端安全软件会拦截这两条路径（注册表无权写入、快捷方式存不进去），
// 所以设完要读回来核对，没生效就照实告诉用户，不假装开了
const startupLnk = () => path.join(app.getPath('appData'), 'Microsoft', 'Windows', 'Start Menu', 'Programs', 'Startup', 'Vela.lnk');
function loginOn() {
  if (!app.isPackaged) return !!shellPrefs().fakeLogin;
  if (IS_WIN && fs.existsSync(startupLnk())) return true;
  return app.getLoginItemSettings(IS_WIN ? { args: ['--hidden'] } : undefined).openAtLogin;
}
function setLogin(on) {
  if (app.isPackaged) {
    try {
      app.setLoginItemSettings(IS_WIN ? { openAtLogin: !!on, path: process.execPath, args: ['--hidden'] } : { openAtLogin: !!on });
    } catch (e) { coreLog().write(`开机自启（登录项）设不上：${e?.message || e}\n`); }
    if (IS_WIN && on && !loginOn()) { // 注册表被拦：退一步放「启动」文件夹的快捷方式
      try {
        shell.writeShortcutLink(startupLnk(), 'create', { target: process.execPath, args: '--hidden', appUserModelId: 'com.vela.desktop' });
      } catch (e) { coreLog().write(`开机自启（启动文件夹）设不上：${e?.message || e}\n`); }
    }
    if (IS_WIN && !on) { try { fs.rmSync(startupLnk(), { force: true }); } catch { /* 删不掉下面读回来会报 */ } }
  } else if (loginSupported()) saveShellPrefs({ fakeLogin: !!on && process.env.VELA_FAKE_LOGIN !== 'blocked' });
  const now = loginOn();
  const blocked = !!on && !now;
  if (blocked) coreLog().write('开机自启没设上：注册表和「启动」文件夹都被拦了（多半是安全软件）\n');
  saveShellPrefs({ loginAsked: true, loginBlocked: blocked });
  updateTray();
  return { on: now, blocked };
}
function showWin() {
  if (!win) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}
function ensureTray() {
  if (tray) return;
  // Mac 菜单栏用单色 template 图（scripts/tray-icon.py 生成）：系统按菜单栏深浅染色，和别的图标一个样子；
  // Windows 托盘照常用彩色图标
  const img = nativeImage.createFromPath(path.join(__dirname, 'assets', IS_MAC ? 'trayTemplate.png' : 'tray.png'));
  if (IS_MAC) img.setTemplateImage(true);
  // Windows：固定 GUID，用户把图标从「^」里拖出来以后系统记得住（不给 GUID 每次启动都当新图标，又塞回溢出区）
  tray = IS_WIN ? new Tray(img, TRAY_GUID) : new Tray(img);
  coreLog().write(`托盘图标已建（${START_HIDDEN ? '开机自启 / --hidden' : IS_WIN ? 'Windows 启动就放' : '有例行任务'}，图标${img.isEmpty() ? '是空的！' : '正常'}）\n`);
  tray.setToolTip('轻舟');
  tray.on('click', showWin); // Windows 上左键点托盘就打开；Mac 点了弹菜单
  tray.on('balloon-click', () => {
    showWin();
    if (balloonSession) win?.webContents.send('attn:open', balloonSession);
  });
  updateTray();
}
// Windows 的系统通知（Notification）要开始菜单快捷方式带同一个 AppUserModelID 才弹得出来，绿色版、老安装包都没有。
// 有托盘图标时改用托盘气泡：不靠快捷方式，11-04 Win11 实机上收在托盘里的例行任务就靠它叫人
// GUID 按 exe 路径算：Windows 把托盘图标的 GUID 绑在第一次用它的 exe 路径上，换了路径再用同一个 GUID 会被静默拒绝、
// 图标就不出来（11-05 实机：0.6.4 从测试文件夹跑过，装到 Programs 下的 0.7.0 托盘就没了；免安装版每次解压到新文件夹也一样）。
// 同一个位置每次算出来一样，用户拖出来常驻的位置照样记得住
const TRAY_GUID = (() => {
  const h = crypto.createHash('sha1').update(`vela-tray:${process.execPath.toLowerCase()}`).digest('hex');
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-5${h.slice(13, 16)}-${((parseInt(h[16], 16) & 3) | 8).toString(16)}${h.slice(17, 20)}-${h.slice(20, 32)}`;
})();
let balloonSession = '';
function notify({ title, body, session = '' }) {
  if (IS_WIN && tray) {
    balloonSession = session;
    tray.displayBalloon({ title, content: String(body || '').slice(0, 200), iconType: 'info', respectQuietTime: true });
    return;
  }
  if (!Notification.isSupported()) return;
  const n = new Notification({ title, body: String(body || '').slice(0, 200) });
  liveNotes.add(n);
  const drop = () => liveNotes.delete(n);
  n.on('click', () => {
    drop();
    showWin();
    if (session) win?.webContents.send('attn:open', session);
  });
  n.on('close', drop);
  n.show();
}
function updateTray() {
  if (!tray) return;
  const n = routineState.count;
  tray.setToolTip(n ? `轻舟 · ${n} 个例行任务${routineState.next ? `，下一次 ${routineState.next}` : ''}` : '轻舟');
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: '打开 轻舟', click: showWin },
    { type: 'separator' },
    { label: n ? `${n} 个例行任务在等着到点` : '没有开着的例行任务', enabled: false },
    ...(routineState.next ? [{ label: `下一次：${routineState.next}`, enabled: false }] : []),
    ...(!loginSupported() ? [] : shellPrefs().loginBlocked && !loginOn()
      ? [{ label: '开机自启被这台电脑的安全软件拦了', enabled: false }]
      : [{ label: '开机时自动打开（在后台）', type: 'checkbox', checked: loginOn(), click: (it) => setLogin(it.checked) }]),
    { type: 'separator' },
    { label: '退出 轻舟', click: () => app.quit() },
  ]));
}
app.on('second-instance', showWin);

function pythonPaths() {
  if (app.isPackaged) {
    const res = process.resourcesPath;
    return {
      exe: IS_WIN ? path.join(res, 'python', 'python.exe') : path.join(res, 'python', 'bin', 'python3'),
      cwd: path.join(res, 'core'),
    };
  }
  const coreDir = path.resolve(__dirname, '..', 'core');
  return {
    exe: IS_WIN ? path.join(coreDir, '.venv', 'Scripts', 'python.exe') : path.join(coreDir, '.venv', 'bin', 'python'),
    cwd: coreDir,
  };
}

function presetPath() {
  // IT 随安装包下发的预置配置：放在程序目录旁边
  const p = path.join(path.dirname(app.getPath('exe')), 'vela.json');
  return fs.existsSync(p) ? p : null;
}

// 核心的 stderr（各阶段耗时、报错）写进日志：客户机上起不来时，用户把这个文件发回来就能看出慢在哪 / 错在哪
const START_TIMEOUT_MS = 120000; // 首次启动杀软要逐个扫描导入的文件，30 秒在实机上不够
let logStream = null;
function coreLog() {
  if (logStream) return logStream;
  const dir = path.join(app.getPath('userData'), 'logs');
  fs.mkdirSync(dir, { recursive: true });
  const f = path.join(dir, 'core.log');
  try { if (fs.statSync(f).size > 2 * 1024 * 1024) fs.renameSync(f, f + '.old'); } catch { /* 没有旧日志 */ }
  logStream = fs.createWriteStream(f, { flags: 'a' });
  logStream.path_ = f;
  return logStream;
}

let paneUrl = '';
function killCoreForce(proc) {
  if (!proc || proc.exitCode !== null || proc.signalCode !== null) return;
  if (IS_WIN && proc.pid) {
    try { spawn('taskkill', ['/T', '/F', '/PID', String(proc.pid)], { windowsHide: true, stdio: 'ignore' }); } catch { /* 已经不在了 */ }
    try { proc.kill(); } catch { /* 已经不在了 */ }
  } else {
    try { proc.kill('SIGKILL'); } catch { /* 已经不在了 */ }
  }
}

function stopCore(proc, timeoutMs = 4000) {
  if (!proc || proc.exitCode !== null || proc.signalCode !== null) return Promise.resolve();
  return new Promise((resolve) => {
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      clearTimeout(t);
      resolve();
    };
    proc.once('exit', finish);
    // 关掉 stdin 触发核心的 --watch-stdin 优雅退出（Windows 上 proc.kill() 会直接 TerminateProcess，跳过清理且不杀子进程树）；
    // 非 Windows 同时发 SIGTERM，覆盖核心还在启动阶段尚未读 stdin 的窗口
    try { proc.stdin?.end(); } catch { /* 管道已关 */ }
    if (!IS_WIN) {
      try { proc.kill('SIGTERM'); } catch { /* 已经退了 */ }
    }
    const t = setTimeout(() => {
      killCoreForce(proc);
      setTimeout(finish, 300);
    }, timeoutMs);
  });
}

function startCore() {
  return new Promise((resolve, reject) => {
    const { exe, cwd } = pythonPaths();
    const token = crypto.randomBytes(24).toString('hex');
    const args = ['-m', 'vela_core', '--data', path.join(app.getPath('userData'), 'core'), '--watch-stdin'];
    const preset = presetPath();
    if (preset) args.push('--preset', preset);
    // VELA_NODE：浏览器通道的 Playwright 驱动用外壳自己当 Node 跑（ELECTRON_RUN_AS_NODE），安装包里不另带一份 node
    const env = { ...process.env, VELA_TOKEN: token, PYTHONUTF8: '1', PYTHONPATH: cwd, VELA_NODE: process.execPath };
    if (paneUrl) env.VELA_PANE = paneUrl; // 浏览器窗格的 CDP 地址（带令牌），核心的浏览器通道优先用它
    for (const k of Object.keys(env)) if (/proxy/i.test(k)) delete env[k];
    const log = coreLog();
    log.write(`\n==== ${new Date().toISOString()} 启动核心：${exe}\n`);
    const started = Date.now();
    const proc = spawn(exe, args, { cwd, env, windowsHide: true });
    coreProc = proc;
    let settled = false;
    let errTail = '';
    const fail = (msg) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      log.write(`==== 失败：${msg}\n`);
      reject(new Error(`${msg}\n\n最后的输出：\n${errTail.slice(-1500) || '（没有）'}\n\n完整日志：${log.path_}`));
    };
    const timer = setTimeout(() => { fail(`核心 ${START_TIMEOUT_MS / 1000} 秒内没起来`); killCoreForce(proc); }, START_TIMEOUT_MS);
    proc.on('error', (e) => {
      if (coreProc === proc) coreProc = null;
      fail(`核心起不来：${e.message}`);
    });
    readline.createInterface({ input: proc.stdout }).on('line', (line) => {
      const m = /^VELA_READY (\d+)/.exec(line);
      if (m && !settled) {
        settled = true;
        clearTimeout(timer);
        log.write(`==== 就绪，用时 ${((Date.now() - started) / 1000).toFixed(1)} 秒\n`);
        core = { proc, port: Number(m[1]), token };
        resolve(core);
      } else if (line.trim()) log.write(line + '\n');
    });
    proc.stderr.on('data', (d) => { const t = d.toString(); log.write(t); errTail = (errTail + t).slice(-4000); });
    proc.on('exit', (code) => {
      log.write(`==== 核心退出（${code}）\n`);
      if (coreProc === proc) coreProc = null;
      if (!settled) { fail(`核心启动失败（退出码 ${code}）`); return; }
      if (quitting) return;
      core = null;
      win?.webContents.send('core:down');
      startCore().then((c) => win?.webContents.send('core:up', coreInfo(c))).catch((e) => console.error(e));
    });
  });
}

function coreInfo(c = core) {
  return c ? { base: `http://127.0.0.1:${c.port}`, token: c.token } : null;
}

function createWindow() {
  win = new BrowserWindow({
    width: 1280, height: 820, minWidth: 880, minHeight: 600,
    backgroundColor: themeBg(),
    show: false,
    frame: IS_MAC, // Windows 上自己画标题栏（设计稿里的最小化 / 最大化 / 关闭）
    titleBarStyle: IS_MAC ? 'hiddenInset' : undefined,
    trafficLightPosition: { x: 14, y: 14 },
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
    },
  });
  win.once('ready-to-show', () => { if (!START_HIDDEN) win.show(); });
  if (START_HIDDEN || IS_WIN) ensureTray();
  // 关窗口。Windows 照常见软件（微信 / QQ / 网易云）的做法：第一次点 X 问一声收到托盘还是退出，
  // 记住了以后就照办，设置「常规」里能改（shell.json 的 closeAction：'tray' / 'quit'，没有 = 问）。
  // Mac 照系统惯例：点红色关闭只是把窗口收起来，程序留在 Dock 里（点 Dock 图标再打开，见 activate），⌘Q 才退；
  // 有开着的例行任务时菜单栏里另有图标
  let asking = false;
  win.on('close', (e) => {
    if (quitting) return;
    if (IS_MAC) {
      e.preventDefault();
      if (win.isFullScreen()) { win.once('leave-full-screen', () => win.hide()); win.setFullScreen(false); } else win.hide();
      if (routineState.count) toTray();
      return;
    }
    const act = shellPrefs().closeAction;
    if (act === 'quit') return;
    e.preventDefault();
    if (act === 'tray') { toTray(); return; }
    if (asking) return;
    asking = true;
    const n = routineState.count;
    // 主界面开着就在界面里问（和应用一个样子）；还在启动页时界面没起来，退回系统对话框
    if (/index\.html$/.test(win.webContents.getURL())) {
      if (win.isMinimized()) win.restore();
      win.webContents.send('close:ask', { routines: n });
      return;
    }
    dialog.showMessageBox(win, {
      type: 'question',
      title: '轻舟',
      message: '关闭窗口时：',
      detail: n ? `你有 ${n} 个例行任务，退出后到点就不会做了。` : '收到托盘后，点右下角的 N 图标就能打开。',
      buttons: ['收到托盘', '退出 轻舟', '取消'],
      defaultId: 0, cancelId: 2, noLink: true,
      checkboxLabel: '记住我的选择（以后在设置里能改）', checkboxChecked: true,
    }).then(({ response, checkboxChecked }) => {
      closeChosen(response === 2 ? '' : response === 0 ? 'tray' : 'quit', checkboxChecked);
    });
  });
  win.webContents.on('did-start-loading', () => { asking = false; }); // 问到一半界面重载了：下次点 X 重新问
  // 界面里的「关闭窗口时」对话框答了：choice 为空 = 取消
  closeChosen = (choice, remember) => {
    asking = false;
    if (!choice) return;
    if (remember) saveShellPrefs({ closeAction: choice });
    if (choice === 'tray') toTray(); else app.quit();
  };
  const toTray = () => {
    if (!IS_MAC) win.hide();
    ensureTray();
    if (!shellPrefs().trayExplained) {
      saveShellPrefs({ trayExplained: true });
      const n = routineState.count;
      notify({
        title: '轻舟 还在后台',
        body: IS_MAC ? `有 ${n} 个例行任务，到点照常做。点 Dock 或屏幕顶上菜单栏里的图标打开，按 ⌘Q 彻底退出。`
          : `${n ? `有 ${n} 个例行任务，到点照常做。` : ''}点右下角托盘里的 N 图标打开（看不到就点「^」展开，可以把它拖出来常驻），要彻底退出在图标的菜单里选「退出」。`,
      });
    }
  };
  // 关机 / 注销：别让上面的「收到托盘」挡着系统关机
  win.on('session-end', () => { quitting = true; app.quit(); });
  win.loadFile(path.join(__dirname, 'renderer', 'loading.html')); // 核心就绪后换成主界面
  // 页面里的外链一律交给系统浏览器，不在应用窗口里打开
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:/i.test(url)) shell.openExternal(url);
    return { action: 'deny' };
  });
  win.webContents.on('will-navigate', (e, url) => {
    if (!url.startsWith('file:')) { e.preventDefault(); if (/^https?:/i.test(url)) shell.openExternal(url); }
  });
  // 界面要知道窗口在不在前台（决定发系统通知还是界面里提示）：document.hasFocus() 在被调试 / 自动化时恒为真，以外壳为准
  win.on('focus', () => {
    clearAttention();
    win.webContents.send('win:focus', true);
    // 收在托盘里时为了叫人摆到任务栏上的：人点开了就直接打开那个在等人的对话
    if (pendingSession) { win.webContents.send('attn:open', pendingSession); pendingSession = ''; }
  });
  win.on('blur', () => win.webContents.send('win:focus', false));
  win.on('maximize', () => win.webContents.send('win:state', { maximized: true }));
  pane = createPane({ win, send: (ch, d) => win?.webContents.send(ch, d), downloadsDir: app.getPath('downloads'), log: (m) => coreLog().write(m) });
  win.on('unmaximize', () => win.webContents.send('win:state', { maximized: false }));
}

ipcMain.handle('core:info', () => coreInfo());
// 例行任务：界面告诉外壳有几个开着（决定关窗口是退出还是收到托盘），开机自启问过没有、开没开
ipcMain.on('routines:state', (_e, s) => {
  routineState = { count: Number(s?.count) || 0, next: String(s?.next || '').slice(0, 60) };
  if (routineState.count) ensureTray();
  updateTray();
});
ipcMain.handle('login:get', () => {
  const on = loginSupported() && loginOn();
  return { supported: loginSupported(), on, asked: !!shellPrefs().loginAsked, blocked: !on && !!shellPrefs().loginBlocked };
});
ipcMain.handle('login:set', (_e, on) => setLogin(!!on));
ipcMain.on('login:asked', () => saveShellPrefs({ loginAsked: true }));
// 点 X 时收到托盘还是退出（只 Windows 问；设置「常规」里改）：'ask' / 'tray' / 'quit'
ipcMain.handle('close:get', () => shellPrefs().closeAction || 'ask');
ipcMain.on('close:answer', (_e, a) => closeChosen(a?.choice === 'tray' || a?.choice === 'quit' ? a.choice : '', !!a?.remember));
ipcMain.handle('close:set', (_e, v) => {
  saveShellPrefs({ closeAction: v === 'tray' || v === 'quit' ? v : undefined });
  return shellPrefs().closeAction || 'ask';
});
// 浏览器窗格：界面告诉外壳窗格开没开、占哪块地方（窗格是压在网页上面的原生视图，位置得跟着界面的占位块走）
ipcMain.on('pane:bounds', (_e, b) => pane?.setBounds(b));
ipcMain.on('pane:show', (_e, on) => pane?.show(on));
ipcMain.on('pane:cover', (_e, on) => pane?.cover(on));
ipcMain.on('pane:back', () => pane?.back());
ipcMain.on('pane:reload', () => pane?.reload());
ipcMain.on('pane:open', (_e, url) => (pane ? pane.open(url) : /^https?:/i.test(String(url)) && shell.openExternal(url)));
ipcMain.on('pane:external', () => pane?.openExternal());
ipcMain.handle('pane:state', () => pane?.state() || null);
ipcMain.handle('app:platform', () => process.platform);
ipcMain.handle('app:version', () => app.getVersion());
ipcMain.handle('theme:get', () => themePayload());
ipcMain.handle('theme:set', (_e, mode) => {
  const m = THEMES.has(mode) ? mode : 'system';
  saveShellPrefs({ theme: m });
  applyTheme(m);
  return { mode: m, dark: nativeTheme.shouldUseDarkColors };
});

// 检查更新：读自建发布页的 releases.json（可选配置），只告诉人有新版、给下载链接，不自动下载安装。
// 发布页地址可在 vela.json 里用 update_url 配置，或通过环境变量 VELA_UPDATE_URL 指定
const DEFAULT_UPDATE_URL = '';
function updateBase() {
  let u = process.env.VELA_UPDATE_URL || '';
  if (!u) {
    try { const p = presetPath(); if (p) u = JSON.parse(fs.readFileSync(p, 'utf8')).update_url || ''; } catch { /* 预置文件坏了就跳过 */ }
  }
  u = String(u || DEFAULT_UPDATE_URL).trim();
  if (!u) return '';
  return u.endsWith('/') ? u : u + '/';
}
function versionParts(v) { return String(v || '').replace(/^v/i, '').split('.').map((x) => parseInt(x, 10) || 0); }
function newerThan(a, b) {
  const x = versionParts(a), y = versionParts(b);
  for (let i = 0; i < Math.max(x.length, y.length); i++) if ((x[i] || 0) !== (y[i] || 0)) return (x[i] || 0) > (y[i] || 0);
  return false;
}
// 这台机器该下哪个包：Mac 按芯片，Windows 给安装程序
function pickFile(files) {
  const list = Array.isArray(files) ? files : [];
  if (IS_MAC) return list.find((f) => f.platform === 'mac' && String(f.name).includes(`mac-${process.arch}`)) || list.find((f) => f.platform === 'mac');
  if (IS_WIN) return list.find((f) => f.platform === 'windows' && f.recommended) || list.find((f) => f.platform === 'windows');
  return null;
}
ipcMain.handle('update:check', async () => {
  const base = updateBase();
  const current = app.getVersion();
  if (!base) return { ok: false, unconfigured: true, current, error: '当前未配置自动更新源，请前往 GitHub Releases 查看新版本。' };
  try {
    const r = await fetch(new URL('releases.json', base), { signal: AbortSignal.timeout(8000), cache: 'no-store' });
    if (!r.ok) throw new Error(`发布页返回 ${r.status}`);
    const rel = (await r.json()).releases || [];
    const latest = rel.reduce((a, b) => (!a || newerThan(b.version, a.version) ? b : a), null);
    if (!latest) return { ok: true, current, newer: false, page: base };
    const file = pickFile(latest.files);
    // 跳过的几版的说明也给人看：当前版之后到最新版，新的在前
    const notes = rel.filter((x) => newerThan(x.version, current)).sort((a, b) => (newerThan(a.version, b.version) ? -1 : 1))
      .map((x) => `## v${x.version}（${x.date || ''}）\n\n${x.notes || ''}`).join('\n\n');
    return {
      ok: true, current, page: base, latest: latest.version, date: latest.date || '',
      newer: newerThan(latest.version, current), notes,
      file: file ? { name: file.name, label: file.label, size: file.size, sha256: file.sha256 || '', url: new URL(`v${latest.version}/${encodeURIComponent(file.name)}`, base).href } : null,
    };
  } catch (e) {
    // 原始错误码（ECONNREFUSED 这类）留给日志，给人看的只说连不上、去哪连
    coreLog().write(`检查更新失败 ${base}：${e?.name} ${e?.cause?.code || e?.message || e}\n`);
    return { ok: false, current, page: base, error: `连不上发布页 ${base}` };
  }
});
// 只放行发布页下的地址，交给系统浏览器去下载
ipcMain.handle('update:open', (_e, url) => {
  const base = updateBase();
  if (base && typeof url === 'string' && url.startsWith(base)) shell.openExternal(url);
});
// 应用内下载 + 安装（updater.js）。地址同样只放行发布页下的
updater.init((st) => win?.webContents.send('update:progress', st));
ipcMain.handle('update:state', () => updater.state());
ipcMain.handle('update:download', (_e, f) => {
  const base = updateBase();
  if (!base || !f || typeof f.url !== 'string' || !f.url.startsWith(base)) return updater.state();
  updater.download({ version: String(f.version || ''), name: String(f.name || ''), url: f.url, size: Number(f.size) || 0, sha256: String(f.sha256 || '') },
    (m) => coreLog().write(m));
  return updater.state();
});
ipcMain.handle('update:cancel', () => updater.cancel());
ipcMain.handle('update:install', async () => {
  const r = await updater.install((m) => coreLog().write(m));
  if (r.ok) setTimeout(() => app.quit(), 300); // 让界面先把「正在重启」画出来
  return r;
});
// 导出操作记录：选存到哪（默认桌面），真正写 zip 的是核心
ipcMain.handle('dialog:saveZip', async (_e, name) => {
  const file = String(name || 'Vela操作记录.zip').replace(/[\\/:*?"<>|]/g, '_');
  if (process.env.VELA_USER_DATA && process.env.VELA_TEST_PICK) return path.join(process.env.VELA_TEST_PICK, file);
  const r = await dialog.showSaveDialog(win, {
    defaultPath: path.join(app.getPath('desktop'), file),
    filters: [{ name: '压缩包', extensions: ['zip'] }],
  });
  return r.canceled ? '' : r.filePath;
});
// 自动化测试没法点系统的选文件对话框：给了 VELA_TEST_PICK 就直接返回这些路径（只在测试数据目录下生效）
const testPick = () => (process.env.VELA_USER_DATA && process.env.VELA_TEST_PICK ? process.env.VELA_TEST_PICK.split('|') : null);
ipcMain.handle('dialog:files', async () => {
  if (testPick()) return testPick();
  const r = await dialog.showOpenDialog(win, { properties: ['openFile', 'multiSelections'] });
  return r.canceled ? [] : r.filePaths;
});
ipcMain.handle('dialog:folder', async () => {
  if (testPick()) return testPick();
  const r = await dialog.showOpenDialog(win, { properties: ['openDirectory'] });
  return r.canceled ? [] : r.filePaths;
});
ipcMain.handle('dialog:importPick', async (_e, kind) => {
  if (testPick()) return testPick()[0] || '';
  const defaultPath = app.getPath('downloads');
  const opts = kind === 'folder'
    ? { defaultPath, properties: ['openDirectory'] }
    : {
      defaultPath,
      properties: ['openFile'],
      filters: [{ name: 'DeepSeek 导出包 (ZIP / JSON)', extensions: ['zip', 'json'] }],
    };
  const r = await dialog.showOpenDialog(win, opts);
  return r.canceled ? '' : (r.filePaths[0] || '');
});
ipcMain.handle('shell:open', async (_e, p) => {
  if (typeof p !== 'string' || !OPENABLE.has(path.extname(p).toLowerCase())) return '这类文件不能直接打开';
  return shell.openPath(p); // 成功返回空串
});
ipcMain.handle('shell:show', (_e, p) => {
  if (typeof p !== 'string' || !fs.existsSync(p)) return false;
  shell.showItemInFolder(p);
  return true;
});
ipcMain.handle('fs:isDir', (_e, p) => { try { return typeof p === 'string' && fs.statSync(p).isDirectory(); } catch { return false; } });
// 复制回复：纯文字 + HTML 一起放，表格粘进 Excel / WPS 表格是一格一格的，粘进 Word 是表格
ipcMain.handle('clip:write', (_e, a) => {
  if (!a || typeof a.text !== 'string') return false;
  clipboard.write({ text: a.text, html: typeof a.html === 'string' ? a.html : undefined });
  return true;
});
ipcMain.on('win:min', () => win?.minimize());
ipcMain.on('win:max', () => (win?.isMaximized() ? win.unmaximize() : win?.maximize()));
ipcMain.on('win:close', () => win?.close());
ipcMain.on('win:front', () => {
  if (!win) return;
  if (win.isMinimized()) win.restore();
  // Windows 不让后台程序直接抢前台：临时置顶再取消是常用的绕法；还不行就闪任务栏
  win.setAlwaysOnTop(true);
  win.show();
  win.focus();
  win.setAlwaysOnTop(false);
  if (!win.isFocused()) win.flashFrame(true);
});

// 叫人回来：一轮常跑几分钟，人早切去别的软件了。确认卡、要问的问题、做完、出错都在等他，
// 窗口在前台时什么都不做（界面自己会显示）。系统通知 + Mac 的 Dock 角标 / Windows 的任务栏闪烁，回到窗口就清掉。
// Windows 的系统通知要开始菜单快捷方式带同一个 AppUserModelID 才弹得出来，没有时只剩任务栏闪烁
if (IS_WIN) app.setAppUserModelId('com.vela.desktop');
const liveNotes = new Set(); // 不留引用的通知会被回收，点击就没反应了
function clearAttention() {
  if (IS_MAC) app.dock?.setBadge('');
  win?.flashFrame(false);
}
// 收在托盘里、又得有人来（等确认、要问、出错、错过了）：Windows 上把窗口最小化摆回任务栏、按钮闪橙色。
// 不抢焦点、不盖住人正在用的东西；不靠系统通知——11-04 Win11 实机上系统通知整个是关的（ToastEnabled=0，
// 系统自己的气泡也不弹），单位电脑常这样。只是做完了的（done）不摆出来，托盘里静静待着
const NEEDS_PERSON = new Set(['confirm', 'ask', 'error', 'missed']);
let pendingSession = '';
ipcMain.on('attn:notify', (_e, a) => {
  if (!win || (win.isFocused() && win.isVisible()) || !a || typeof a.title !== 'string') return;
  if (IS_WIN && !win.isVisible() && NEEDS_PERSON.has(a.kind)) {
    win.minimize();
    pendingSession = typeof a.session === 'string' ? a.session : '';
  }
  if (IS_MAC) app.dock?.setBadge('●');
  else win.flashFrame(true);
  notify({ title: a.title, body: a.body, session: typeof a.session === 'string' ? a.session : '' });
});
ipcMain.on('attn:clear', clearAttention);

// 全局停止键：操作桌面软件时 轻舟 常被压在后面，「停止」按钮够不着。只在有轮次在跑时占用这个组合键，
// 平时不抢别的程序的快捷键。核心那边不许模型按它（desktop/tools.py 的 STOP_KEY_LABEL），两边要一起改
const STOP_ACCELERATOR = 'CommandOrControl+Alt+X';
ipcMain.on('turn:running', (_e, on) => {
  if (!on) { globalShortcut.unregister(STOP_ACCELERATOR); return; }
  if (globalShortcut.isRegistered(STOP_ACCELERATOR)) return;
  globalShortcut.register(STOP_ACCELERATOR, () => win?.webContents.send('hotkey:stop'));
});

app.whenReady().then(async () => {
  nativeTheme.themeSource = getTheme();
  if (!IS_MAC) Menu.setApplicationMenu(null);
  createWindow(); // 先把窗口开出来：核心首次启动可能要几十秒，不能让人对着空白干等
  paneUrl = await pane.ready;
  try {
    await startCore();
  } catch (e) {
    dialog.showErrorBox('轻舟 启动失败', String(e.message || e));
    app.quit();
    return;
  }
  win?.loadFile(path.join(__dirname, 'renderer', 'index.html'));
});

app.on('window-all-closed', () => app.quit());
app.on('activate', showWin); // Mac：收进后台后点 Dock 图标
app.on('will-quit', () => globalShortcut.unregisterAll());
let quitReady = false;
let quitStopping = false;
app.on('before-quit', (e) => {
  quitting = true;
  if (quitReady) {
    pane?.close();
    return;
  }
  const proc = coreProc;
  if (!proc || proc.exitCode !== null || proc.signalCode !== null) {
    quitReady = true;
    pane?.close();
    return;
  }
  e.preventDefault();
  if (quitStopping) return;
  quitStopping = true;
  try { if (win && !win.isDestroyed()) win.hide(); } catch { /* 窗口已经关了 */ }
  stopCore(proc).finally(() => {
    quitReady = true;
    pane?.close();
    app.quit();
  });
});
