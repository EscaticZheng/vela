// 界面能用的主进程能力，全部列在这里。界面拿不到 Node。
const { contextBridge, ipcRenderer, webFrame, webUtils } = require('electron');

contextBridge.exposeInMainWorld('vela', {
  coreInfo: () => ipcRenderer.invoke('core:info'),
  platform: () => ipcRenderer.invoke('app:platform'),
  version: () => ipcRenderer.invoke('app:version'),
  checkUpdate: () => ipcRenderer.invoke('update:check'),
  openUpdate: (url) => ipcRenderer.invoke('update:open', url),
  update: {
    state: () => ipcRenderer.invoke('update:state'),
    download: (f) => ipcRenderer.invoke('update:download', f),
    cancel: () => ipcRenderer.invoke('update:cancel'),
    install: () => ipcRenderer.invoke('update:install'),
  },
  pickSaveZip: (name) => ipcRenderer.invoke('dialog:saveZip', name),
  pickImport: (kind) => ipcRenderer.invoke('dialog:importPick', kind),
  pickFiles: () => ipcRenderer.invoke('dialog:files'),
  pickFolder: () => ipcRenderer.invoke('dialog:folder'),
  isDir: (p) => ipcRenderer.invoke('fs:isDir', p),
  openPath: (p) => ipcRenderer.invoke('shell:open', p),
  showInFolder: (p) => ipcRenderer.invoke('shell:show', p),
  copy: (text, html) => ipcRenderer.invoke('clip:write', { text, html }),
  // 拖进来的 File 拿真实路径（Electron 32 起 File.path 没了）
  pathForFile: (f) => { try { return webUtils.getPathForFile(f); } catch { return ''; } },
  win: {
    min: () => ipcRenderer.send('win:min'),
    max: () => ipcRenderer.send('win:max'),
    close: () => ipcRenderer.send('win:close'),
    // 操作桌面软件时 Vela 被压在后面：要弹确认卡、这一轮做完时拉回前面
    front: () => ipcRenderer.send('win:front'),
  },
  // 有轮次在跑时外壳才占用全局停止键（Ctrl+Alt+X / ⌘⌥X）
  turnRunning: (on) => ipcRenderer.send('turn:running', !!on),
  // 窗口不在前台时叫人回来（系统通知 + 角标 / 任务栏闪烁），点通知打开那个对话
  notify: (a) => ipcRenderer.send('attn:notify', a),
  clearNotify: () => ipcRenderer.send('attn:clear'),
  // 例行任务：有几个开着（关窗口时收到托盘还是退出）、开机自启
  routines: (s) => ipcRenderer.send('routines:state', s),
  login: {
    get: () => ipcRenderer.invoke('login:get'),
    set: (on) => ipcRenderer.invoke('login:set', !!on),
    asked: () => ipcRenderer.send('login:asked'),
  },
  // 点 X 时：'ask' 每次问 / 'tray' 收到托盘 / 'quit' 退出（只 Windows 用）
  closeAction: {
    answer: (choice, remember) => ipcRenderer.send('close:answer', { choice, remember: !!remember }),
    get: () => ipcRenderer.invoke('close:get'),
    set: (v) => ipcRenderer.invoke('close:set', v),
  },
  // 外观主题：'system' | 'light' | 'dark'
  theme: {
    get: () => ipcRenderer.invoke('theme:get'),
    set: (v) => ipcRenderer.invoke('theme:set', v),
  },
  // 浏览器窗格（pane.js）：占位块的位置、开关、被模态框盖住时让开；后退 / 刷新 / 用系统浏览器打开
  pane: {
    // 随矩形一起带上渲染进程此刻的页面缩放倍率（getBoundingClientRect 是 CSS 像素，原生视图 setBounds 要窗口 DIP）
    bounds: (b) => b && ipcRenderer.send('pane:bounds', {
      x: b.x, y: b.y, width: b.width, height: b.height, zoom: webFrame.getZoomFactor(),
    }),
    show: (on) => ipcRenderer.send('pane:show', !!on),
    cover: (on) => ipcRenderer.send('pane:cover', !!on),
    back: () => ipcRenderer.send('pane:back'),
    reload: () => ipcRenderer.send('pane:reload'),
    open: (url) => ipcRenderer.send('pane:open', url),
    external: () => ipcRenderer.send('pane:external'),
    state: () => ipcRenderer.invoke('pane:state'),
  },
  on: (ch, fn) => {
    const ok = ['core:down', 'core:up', 'win:state', 'hotkey:stop', 'attn:open', 'win:focus', 'update:progress',
      'pane:nav', 'pane:activity', 'pane:focus', 'close:ask', 'theme:change'];
    if (ok.includes(ch)) ipcRenderer.on(ch, (_e, data) => fn(data));
  },
});
