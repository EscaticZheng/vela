#!/usr/bin/env bash
# 打 Mac 包：Electron + python-build-standalone + agent 核心 → app/dist/Vela-<版本>-mac-<arch>.dmg
#   ARCH=arm64（默认，M 系列芯片）| x64（Intel）。依赖用 uv 按目标平台安装，跨架构也能打。
#   - 没有 Apple 开发者证书：整个 .app 做 ad-hoc 签名（arm64 上不签不能运行），首次打开要右键「打开」，
#     或者 xattr -dr com.apple.quarantine /Applications/Vela.app
#   - 桌面软件通道要用户在 系统设置 → 隐私与安全性 里给 Vela 开「辅助功能」和「屏幕录制」；
#     ad-hoc 签名每次打包都不同，升级后旧授权失效，核心发现没权限会自己 tccutil reset 再弹框（--app-bundle-id 改了要同步 mac.py 的 _BUNDLE_ID）。
#     浏览器通道用本机的 Chrome / Edge
set -euo pipefail

ARCH="${ARCH:-arm64}"
case "$ARCH" in
  arm64) TRIPLE=aarch64-apple-darwin ;;
  x64) TRIPLE=x86_64-apple-darwin ;;
  *) echo "ARCH 只能是 arm64 或 x64" >&2; exit 1 ;;
esac
PBS_TAG=20261009
PY_VER=3.12.15
ASSET="cpython-${PY_VER}+${PBS_TAG}-${TRIPLE}-install_only.tar.gz"
BASE="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}"

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/.." && pwd)"
cache="$here/.cache"
out="$here/dist/mac-$ARCH"
stage="$out/stage"
noproxy_upper=(env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy)
dl() { "${noproxy_upper[@]}" curl -fL --retry 3 -o "$2" "$1"; }

mkdir -p "$cache"
[ -f "$cache/$ASSET" ] || dl "$BASE/${ASSET//+/%2B}" "$cache/$ASSET"
[ -f "$cache/SHA256SUMS" ] || dl "$BASE/SHA256SUMS" "$cache/SHA256SUMS"
want="$(grep " ${ASSET}\$" "$cache/SHA256SUMS" | awk '{print $1}')"
got="$(shasum -a 256 "$cache/$ASSET" | awk '{print $1}')"
[ -n "$want" ] && [ "$want" = "$got" ] || { echo "校验失败：$ASSET" >&2; exit 1; }

rm -rf "$out"
mkdir -p "$stage"

echo "== Python ($TRIPLE)"
tar -xzf "$cache/$ASSET" -C "$stage"
rm -rf "$stage/python/include" "$stage/python/share" "$stage/python/lib/python3.12/test" \
       "$stage/python/lib/python3.12/idlelib" "$stage/python/lib/python3.12/tkinter" "$stage/python/lib/python3.12/ensurepip" \
       "$stage/python/lib/tcl"* "$stage/python/lib/tk"* "$stage/python/lib/itcl"* "$stage/python/lib/thread"*
site="$stage/python/lib/python3.12/site-packages"
grep -v '^pytest' "$root/core/requirements.txt" > "$stage/requirements.txt"
"${noproxy_upper[@]}" uv pip install --quiet --target "$site" \
  --python-platform "$TRIPLE" --python-version 3.12 --only-binary :all: -r "$stage/requirements.txt"
rm "$stage/requirements.txt"
find "$site" -type d \( -name tests -o -name __pycache__ \) -prune -exec rm -rf {} +

echo "== 核心"
mkdir -p "$stage/core"
rsync -a --exclude __pycache__ "$root/core/vela_core" "$stage/core/"
echo "== 瘦身：浏览器驱动用外壳自己的 Node（见 core/vela_core/pwnode.py）；纯 Python 包进 zip，其余只留 .pyc"
rm -f "$site/playwright/driver/node"
rm -rf "$site/PyObjCTest" "$stage/python/lib/python3.12/config-3.12-darwin" "$stage/python/lib/python3.12/lib-dynload/_tkinter"*
"$root/core/.venv/bin/python" "$here/pack_python.py" "$stage/python" "$site"
echo "site-packages.zip" > "$site/nx-site-zip.pth"   # .pth 里的相对路径按 site-packages 目录解析
"$root/core/.venv/bin/python" - "$stage/python/lib/python3.12" "$here" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
import pack_python
lib = Path(sys.argv[1])
for e in lib.iterdir():
    if e.name != "site-packages" and e.is_dir():
        pack_python._sourceless(e)
for f in lib.glob("*.py"):
    pyc = pack_python._compile(f)
    if pyc is not None:
        f.with_suffix(".pyc").write_bytes(pyc); f.unlink()
PY
"$root/core/.venv/bin/python" -m compileall -q --invalidation-mode unchecked-hash "$stage/core" >/dev/null || true

echo "== Electron"
cd "$here"
"${noproxy_upper[@]}" ELECTRON_MIRROR="${ELECTRON_MIRROR:-https://npmmirror.com/mirrors/electron/}" \
  npx --no-install electron-packager . Vela --platform=darwin --arch="$ARCH" --out="$out" --overwrite \
  --icon=build/icon.icns --app-bundle-id=com.vela.desktop --app-version="$(node -p "require('./package.json').version")" \
  --extra-resource="$stage/python" --extra-resource="$stage/core" \
  --ignore='^/dist' --ignore='^/\.cache' --ignore='^/__pycache__' --ignore='^/\.DS_Store' --ignore='^/package-lock\.json' --ignore='^/build-.*\.sh' --ignore='^/pack_python\.py' --ignore='^/build($|/)' --ignore='^/scripts($|/)' --ignore='^/installer\.nsi' --ignore='^/node_modules' --ignore='node_modules/electron($|/)' --ignore='node_modules/@electron' \
  --prune=true --asar=false
appdir="$out/Vela-darwin-$ARCH/Vela.app"
# Electron 自带 55 种界面语言（约 44 MB），只留中文和英文
find "$appdir/Contents/Frameworks/Electron Framework.framework/Resources" -maxdepth 1 -name '*.lproj' \
  ! -name 'zh_CN.lproj' ! -name 'en.lproj' ! -name 'Base.lproj' -exec rm -rf {} +

echo "== ad-hoc 签名"
# 先签里面散放的可执行文件和动态库，再签整个 .app（--deep 不管 Resources 里的零散二进制）
find "$appdir/Contents/Resources" -type f \( -name '*.so' -o -name '*.dylib' -o -perm -u+x \) -print0 |
  while IFS= read -r -d '' f; do
    if file -b "$f" | grep -q Mach-O; then codesign --force -s - "$f" 2>/dev/null || true; fi
  done
codesign --force --deep -s - "$appdir"
codesign --verify --deep "$appdir"

echo "== dmg"
version="$(node -p "require('./package.json').version")"
dmgsrc="$out/dmg"
mkdir -p "$dmgsrc"
cp -R "$appdir" "$dmgsrc/"
ln -s /Applications "$dmgsrc/应用程序"
cat > "$dmgsrc/首次打开看这里.txt" <<'TXT'
1. 把 Vela 拖到「应用程序」。
2. 第一次打开：在「应用程序」里右键 Vela →「打开」→ 再点「打开」。
   （还没做苹果签名，直接双击会提示「无法验证开发者」。）
   如果提示「已损坏」，打开「终端」粘贴下面这行回车，再打开一次：
   xattr -dr com.apple.quarantine /Applications/Vela.app
3. 首次打开会引导你添加任意 OpenAI 兼容的模型服务地址与密钥。
TXT
dmg="$here/dist/Vela-${version}-mac-${ARCH}.dmg"
rm -f "$dmg"
hdiutil create -quiet -volname "Vela" -srcfolder "$dmgsrc" -ov -format UDZO "$dmg"
# 删同一条线（正式版 / -internal）同架构的旧 dmg，另一条线和另一个架构不动
for old in "$here"/dist/Vela-*-mac-"$ARCH".dmg; do
  [ -e "$old" ] && [ "$old" != "$dmg" ] || continue
  case "$version" in *-internal*) [[ "$old" == *-internal-mac-* ]] || continue ;;
                     *)           [[ "$old" == *-internal-mac-* ]] && continue ;; esac
  echo "删旧包：$(basename "$old")"; rm -f "$old"
done
echo "已生成："
du -h "$dmg"
