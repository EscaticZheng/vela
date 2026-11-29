// 应用内升级：把发布页上这台电脑对应的包下到临时目录、核对 SHA-256，人点「重启并更新」时交给系统装上再打开。
//
// - Windows：运行新版安装程序，带 /UPDATE 和 /D=<现在的安装目录>。安装程序在 /UPDATE 下等这个窗口和核心退干净、
//   跳过欢迎 / 选位置 / 完成页，只显示进度，装完自己打开新版（installer.nsi）。不用 /S 静默：装 40 秒什么都看不见，
//   人会以为没反应又去双击。
// - Mac：起一个脱离的 shell 脚本，等本进程退出 → 挂载 dmg → 新 .app 拷到旁边 → 换掉旧的 → 打开。
//   拷不进去（装在没权限的位置、直接从 dmg 里运行、被系统随机挪了位置）就不自动装，退回「打开下载好的安装包」。
// - 下载是人点了才开始的（内网带宽也是带宽，140–220 MB）；关掉设置页不打断，再打开能看到进度。
// - 校验对不上的包绝不交给系统运行。

const { app } = require('electron');
const { spawn } = require('node:child_process');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const IS_WIN = process.platform === 'win32';
const IS_MAC = process.platform === 'darwin';

// 状态：idle → downloading → ready | error。ready 时 file 是下好的包
let state = { phase: 'idle' };
let ctrl = null;
let notify = () => {};

const dir = () => path.join(app.getPath('temp'), 'Vela-update');
const publicState = () => ({ ...state, file: undefined, sha256: undefined, ready: state.phase === 'ready', canInstall: canInstall().ok, why: canInstall().why });

function setState(s) {
  state = s;
  notify(publicState());
}

// 这台机器能不能自己装：开发环境、Mac 上没写权限的位置都只能退回人工装
function macAppPath() {
  // …/Vela.app/Contents/MacOS/Vela
  return path.resolve(path.dirname(process.execPath), '..', '..');
}
function canInstall() {
  if (!app.isPackaged) return { ok: false, why: '开发环境不自动安装' };
  if (IS_WIN) {
    // 免安装版（解压出来的 zip）没有安装记录，安装程序会装到别处、留下两份
    if (!fs.existsSync(path.join(path.dirname(process.execPath), '卸载 Vela.exe'))) return { ok: false, why: '免安装版不能自动更新，请用浏览器下载新版' };
    return { ok: true };
  }
  if (IS_MAC) {
    const p = macAppPath();
    if (!p.endsWith('.app')) return { ok: false, why: '找不到程序位置' };
    if (p.includes('/AppTranslocation/') || p.startsWith('/Volumes/')) {
      return { ok: false, why: '现在是直接从安装包里运行的，先把 轻舟 拖进「应用程序」再打开' };
    }
    try { fs.accessSync(path.dirname(p), fs.constants.W_OK); fs.accessSync(p, fs.constants.W_OK); } catch {
      return { ok: false, why: `没有权限改 ${path.dirname(p)}` };
    }
    return { ok: true };
  }
  return { ok: false, why: '这个系统不支持' };
}

function sha256File(f) {
  return new Promise((resolve, reject) => {
    const h = crypto.createHash('sha256');
    fs.createReadStream(f).on('data', (b) => h.update(b)).on('end', () => resolve(h.digest('hex'))).on('error', reject);
  });
}

// info: { version, name, url, size, sha256 }
async function download(info, log) {
  if (state.phase === 'downloading') return publicState();
  if (state.phase === 'ready' && state.version === info.version) return publicState();
  if (!info?.url || !/^[0-9a-f]{64}$/i.test(info.sha256 || '')) {
    setState({ phase: 'error', error: '发布页上这一版没有校验值，不能自动安装，请用浏览器下载' });
    return publicState();
  }
  fs.mkdirSync(dir(), { recursive: true });
  // 清掉以前下过的包：只留这一次的
  for (const f of fs.readdirSync(dir())) { try { fs.rmSync(path.join(dir(), f), { recursive: true, force: true }); } catch { /* 占用就算了 */ } }
  const safe = String(info.name).replace(/[\\/:*?"<>|]/g, '_');
  const dest = path.join(dir(), safe);
  const part = dest + '.part';
  ctrl = new AbortController();
  const total = info.size || 0;
  setState({ phase: 'downloading', version: info.version, name: info.name, got: 0, total });
  try {
    // Node 自带的 fetch 不走系统代理：发布页在内网
    const r = await fetch(info.url, { signal: ctrl.signal, cache: 'no-store' });
    if (!r.ok) throw new Error(`发布页返回 ${r.status}`);
    const len = Number(r.headers.get('content-length')) || total;
    const out = fs.createWriteStream(part);
    let got = 0, last = 0;
    for await (const chunk of r.body) {
      got += chunk.length;
      if (!out.write(chunk)) await new Promise((res) => out.once('drain', res));
      if (Date.now() - last > 250) { last = Date.now(); setState({ ...state, got, total: len }); }
    }
    await new Promise((res, rej) => out.end((e) => (e ? rej(e) : res())));
    if (total && got !== total) throw new Error(`大小不对：下到 ${got} 字节，应为 ${total}`);
    const h = await sha256File(part);
    if (h.toLowerCase() !== info.sha256.toLowerCase()) {
      fs.rmSync(part, { force: true });
      log?.(`更新包校验不符 ${info.name}：${h} ≠ ${info.sha256}\n`);
      throw new Error('下载的文件和发布页上的校验值对不上，可能没下完整，请重试');
    }
    fs.renameSync(part, dest);
    setState({ phase: 'ready', version: info.version, name: info.name, got, total: got, file: dest, sha256: h.toLowerCase() });
  } catch (e) {
    try { fs.rmSync(part, { force: true }); } catch { /* 没有就算了 */ }
    if (e?.name === 'AbortError') { setState({ phase: 'idle' }); return publicState(); }
    log?.(`下载更新失败 ${info.url}：${e?.name} ${e?.cause?.code || e?.message || e}\n`);
    const msg = /校验|大小不对|发布页返回/.test(String(e?.message)) ? e.message : '下载中断了，可能是网络断开，请重试';
    setState({ phase: 'error', version: info.version, error: msg });
  } finally {
    ctrl = null;
  }
  return publicState();
}

function cancel() {
  ctrl?.abort();
  return publicState();
}

// 交给系统装：成功起了安装进程就返回 true，调用方随后退出应用
async function install(log) {
  const ci = canInstall();
  if (state.phase !== 'ready' || !state.file || !fs.existsSync(state.file)) return { ok: false, error: '还没下载好' };
  if (!ci.ok) return { ok: false, error: ci.why };
  // 下好到现在可能被动过（杀软隔离、手动删了半截）：交给系统运行前再核一次
  const file = state.file;
  if ((await sha256File(file).catch(() => '')) !== state.sha256) {
    setState({ phase: 'error', version: state.version, error: '下载好的安装包被改动或删掉了，请重新下载' });
    return { ok: false, error: '下载好的安装包被改动或删掉了，请重新下载' };
  }
  try {
    if (IS_WIN) {
      const instDir = path.dirname(process.execPath);
      // /D= 必须是最后一个参数、不能带引号（NSIS 的规定），所以原样拼命令行；程序名自己加引号（用户名里可能有空格）
      const p = spawn(file, ['/UPDATE', `/D=${instDir}`], { detached: true, stdio: 'ignore', windowsVerbatimArguments: true, argv0: `"${file}"` });
      p.on('error', (e) => log?.(`启动安装程序失败：${e.message}\n`));
      p.unref();
      return { ok: true };
    }
    if (IS_MAC) {
      const script = path.join(dir(), 'apply-update.sh');
      fs.writeFileSync(script, MAC_SCRIPT, { mode: 0o755 });
      const logf = path.join(app.getPath('userData'), 'logs', 'update.log');
      const out = fs.openSync(logf, 'a');
      const p = spawn('/bin/bash', [script, String(process.pid), file, macAppPath()], { detached: true, stdio: ['ignore', out, out] });
      p.unref();
      return { ok: true };
    }
  } catch (e) {
    log?.(`启动更新失败：${e?.message || e}\n`);
    return { ok: false, error: '没能启动安装，请用浏览器下载新版手动安装' };
  }
  return { ok: false, error: '这个系统不支持' };
}

// 参数：$1 旧进程 pid，$2 dmg，$3 现在的 .app 路径。任何一步失败都把 dmg 在访达里打开，让人自己拖
const MAC_SCRIPT = `#!/bin/bash
PID="$1"; DMG="$2"; APP="$3"
echo "[$(date '+%F %T')] 开始更新 $APP ← $DMG"
fail() { echo "失败：$1"; [ -n "$MNT" ] && hdiutil detach "$MNT" -quiet -force; open "$DMG"; exit 1; }
for i in $(seq 1 120); do kill -0 "$PID" 2>/dev/null || break; sleep 0.5; done
kill -0 "$PID" 2>/dev/null && fail "旧程序 60 秒没退出"
MNT="$(mktemp -d /tmp/vela-update.XXXXXX)" || fail "建临时目录"
hdiutil attach "$DMG" -nobrowse -readonly -noautoopen -mountpoint "$MNT" -quiet || { MNT=""; fail "挂载安装包"; }
SRC="$(find "$MNT" -maxdepth 1 -name '*.app' -type d | head -n 1)"
[ -n "$SRC" ] || fail "安装包里没有程序"
NEW="$APP.new-$$"; OLD="$APP.old-$$"
rm -rf "$NEW"
ditto "$SRC" "$NEW" || { rm -rf "$NEW"; fail "拷贝新版本"; }
xattr -dr com.apple.quarantine "$NEW" 2>/dev/null
mv "$APP" "$OLD" || { rm -rf "$NEW"; fail "挪开旧版本"; }
if ! mv "$NEW" "$APP"; then mv "$OLD" "$APP"; rm -rf "$NEW"; fail "放入新版本"; fi
rm -rf "$OLD"
hdiutil detach "$MNT" -quiet || hdiutil detach "$MNT" -quiet -force
rmdir "$MNT" 2>/dev/null
rm -f "$DMG"
echo "完成，打开新版"
open "$APP"
`;

// 启动时清掉上次留下的：装成功的那份安装包（Windows 安装程序没法删自己）、没下完的、Mac 的更新脚本
// 同时开着的另一个 Vela 正在下载（.part 一分钟内还在写）就不动
function cleanup() {
  try {
    const busy = fs.readdirSync(dir()).some((f) => f.endsWith('.part') && Date.now() - fs.statSync(path.join(dir(), f)).mtimeMs < 60000);
    if (!busy) fs.rmSync(dir(), { recursive: true, force: true });
  } catch { /* 没有这个目录 / 被占用就下次再清 */ }
}

module.exports = {
  init: (fn) => { notify = fn; cleanup(); },
  state: publicState,
  download,
  cancel,
  install,
};
