#!/usr/bin/env bash
# 在 Mac / Linux 上打 Windows x64 绿色包：Electron + python-build-standalone + agent 核心。
# 产物：app/dist/Vela-win32-x64.zip，解压后双击 Vela.exe。
#   - Python 使用 python-build-standalone，依赖用 uv 按 Windows 平台交叉安装
#   - 核心放在 resources/core、Python 放在 resources/python，外壳按 app.isPackaged 去找（main.js pythonPaths）
#   - 浏览器通道用本机已安装的 Edge / Chrome，不打包 Chromium；Playwright 的 node 驱动在它的 wheel 里
set -euo pipefail

PBS_TAG=20261009
PY_VER=3.12.15
ASSET="cpython-${PY_VER}+${PBS_TAG}-x86_64-pc-windows-msvc-install_only.tar.gz"
BASE="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}"

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/.." && pwd)"
cache="$here/.cache"
stage="$here/dist/stage"
noproxy_upper=(env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY)
dl() { "${noproxy_upper[@]}" curl -fL --retry 3 -o "$2" "$1"; }

mkdir -p "$cache"
[ -f "$cache/$ASSET" ] || dl "$BASE/${ASSET//+/%2B}" "$cache/$ASSET"
[ -f "$cache/SHA256SUMS" ] || dl "$BASE/SHA256SUMS" "$cache/SHA256SUMS"
want="$(grep " ${ASSET}\$" "$cache/SHA256SUMS" | awk '{print $1}')"
got="$(shasum -a 256 "$cache/$ASSET" | awk '{print $1}')"
[ -n "$want" ] && [ "$want" = "$got" ] || { echo "校验失败：$ASSET" >&2; exit 1; }

# 只清 Windows 自己的产物：dist/ 里还放着刚打好的 Mac 包（发版时三个包依次打）
rm -rf "$stage" "$here/dist/Vela-win32-x64" "$here/dist/Vela-win32-x64.zip" "$here/dist/installer" "$here/dist/filelist.nsh"
mkdir -p "$stage"

echo "== Python"
tar -xzf "$cache/$ASSET" -C "$stage"   # 解出 python/
find "$stage/python" -name "*.pdb" -delete
rm -rf "$stage/python/include" "$stage/python/libs" "$stage/python/Lib/test" "$stage/python/Lib/idlelib" \
       "$stage/python/Lib/tkinter" "$stage/python/tcl" "$stage/python/Lib/ensurepip"
grep -v '^pytest' "$root/core/requirements.txt" > "$stage/requirements.txt"
"${noproxy_upper[@]}" uv pip install --quiet --target "$stage/python/Lib/site-packages" \
  --python-platform x86_64-pc-windows-msvc --python-version 3.12 --only-binary :all: -r "$stage/requirements.txt"
rm "$stage/requirements.txt"
find "$stage/python/Lib/site-packages" -type d \( -name tests -o -name __pycache__ \) -prune -exec rm -rf {} +

echo "== 核心"
mkdir -p "$stage/core"
rsync -a --exclude __pycache__ "$root/core/vela_core" "$stage/core/"

rm -f "$stage/python/Lib/site-packages/playwright/driver/node.exe"   # 浏览器驱动用外壳自己的 Node，见 core/vela_core/pwnode.py
echo "== 收文件：标准库与纯 Python 包进 zip，其余只留 .pyc"
# Windows 自带的解压对上万个小文件极慢（i5 + 普通 SSD 实测 10 分钟）。详见 pack_python.py。
# 用 3.12 编 pyc（只认小版本），在 Mac 上编出来 Windows 照样用。
"$root/core/.venv/bin/python" "$here/pack_python.py" "$stage/python" --windows
"$root/core/.venv/bin/python" -m compileall -q --invalidation-mode unchecked-hash "$stage/core" >/dev/null

echo "== Electron"
cd "$here"
"${noproxy_upper[@]}" ELECTRON_MIRROR="${ELECTRON_MIRROR:-https://npmmirror.com/mirrors/electron/}" \
  npx --no-install electron-packager . Vela --platform=win32 --arch=x64 --out=dist --overwrite \
  --extra-resource="$stage/python" --extra-resource="$stage/core" \
  --ignore='^/dist' --ignore='^/\.cache' --ignore='^/__pycache__' --ignore='^/\.DS_Store' --ignore='^/package-lock\.json' --ignore='^/build-.*\.sh' --ignore='^/pack_python\.py' --ignore='^/builder\.yml' --ignore='^/build($|/)' --ignore='^/scripts($|/)' --ignore='^/installer\.nsi' --ignore='^/node_modules' --ignore='node_modules/electron($|/)' --ignore='node_modules/@electron' \
  --prune=true --asar=false

# 起不来时让用户双击它：在黑窗口里直接跑核心，各阶段耗时和报错都看得见
# Electron 自带 55 种界面语言（约 44 MB），只留中文和英文
find "$here/dist/Vela-win32-x64/locales" -name '*.pak' ! -name 'zh-CN.pak' ! -name 'en-US.pak' -delete
cat > "$here/dist/Vela-win32-x64/debug-core.bat" <<'BAT'
@echo off
chcp 65001 >nul
set VELA_TOKEN=debug-debug-debug-debug-debug
set PYTHONUTF8=1
cd /d "%~dp0resources\core"
echo 正在直接启动核心，看到「就绪」就说明核心本身没问题，按 Ctrl+C 结束。
"%~dp0resources\python\python.exe" -m vela_core --data "%TEMP%\vela-debug"
pause
BAT
perl -pi -e 's/\r?\n/\r\n/' "$here/dist/Vela-win32-x64/debug-core.bat"

# 桌面操作自检：开一个记事本，不经过模型走一遍列窗口 / 读控件 / 截图 / 点 / 打字，结果写到桌面
cat > "$here/dist/Vela-win32-x64/desktop-check.bat" <<'BAT'
@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0resources\core"
echo 接下来会打开一个记事本并自动操作它，大约 20 秒，期间请别动鼠标和键盘。
"%~dp0resources\python\python.exe" -m vela_core.desktop.smoke
pause
BAT
perl -pi -e 's/\r?\n/\r\n/' "$here/dist/Vela-win32-x64/desktop-check.bat"

echo "== 图标与版本信息"
VERSION="$(node -p "require('./package.json').version")"
node scripts/set-exe-meta.mjs dist/Vela-win32-x64/Vela.exe build/icon.ico "$VERSION"

echo "== 安装包"
# 自己写的 NSIS 安装程序（installer.nsi）：选位置、逐个文件写出看得到进度、完成页可选运行 / 桌面快捷方式。
# makensis 用 electron-builder 下载缓存里的 Mac 版；没有就用 brew install makensis 装的。
app_dir="$here/dist/Vela-win32-x64"
list="$here/dist/filelist.nsh"
{
  echo '!macro VELA_REMOVE_FILES'
  for f in "$app_dir"/*; do
    n="$(basename "$f")"
    if [ -d "$f" ]; then echo "  RMDir /r \"\$INSTDIR\\$n\""; else echo "  Delete \"\$INSTDIR\\$n\""; fi
  done
  echo '!macroend'
} > "$list"
nsis_dir="$(ls -d "$HOME"/Library/Caches/electron-builder/nsis-3*/nsis-3*-*/ 2>/dev/null | head -1)"
if [ -n "$nsis_dir" ] && [ -x "$nsis_dir/mac/makensis" ]; then makensis=(env NSISDIR="${nsis_dir%/}" "$nsis_dir/mac/makensis")
else makensis=(makensis); fi
mkdir -p "$here/dist/installer"
"${makensis[@]}" -V2 -INPUTCHARSET UTF8 \
  -DVERSION="$VERSION" -DSRCDIR="$app_dir" -DFILELIST="$list" \
  -DOUTFILE="$here/dist/installer/Vela-Setup-$VERSION.exe" -DSIZE_KB="$(du -sk "$app_dir" | cut -f1)" \
  installer.nsi
rm -rf "$stage"
cd "$here/dist"
zip -qry Vela-win32-x64.zip Vela-win32-x64   # 绿色版留着备用（装不了安装包的机器）
echo "已生成："
ls -lh installer/*.exe Vela-win32-x64.zip | awk '{print "  " $5 "  " $NF}'
