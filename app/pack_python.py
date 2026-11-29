"""把内嵌 Python 的上万个小文件收成几个 zip（Windows 自带的解压对上万个小文件极慢，实机 10 分钟）。

    python pack_python.py <python 目录> [--windows]

- 标准库 → python312.zip（官方 embeddable 发行版就是这么放的），Lib/ 下只留 site-packages。
- 第三方包里「只有 .py」的 → site-packages.zip。判据是机械的：目录里出现任何 .pyd/.so/.dll 或数据文件就留在磁盘上，
  因为扩展模块不能从 zip 加载，而 python-docx 的模板、certifi 的证书这类是按 __file__ 读磁盘的。
  例外 _ZIP_DATA_OK：已知用 importlib.resources 读数据的包（tzdata），zip 里照样读得到。
- 留在磁盘上的包只留 .pyc（与源码同目录的旧式布局，不带源码），删 .pyi；dist-info 只留 METADATA / entry_points / top_level。
- pip 不需要（不在客户机上装包），删掉。
- --windows：写 python312._pth 显式列出 sys.path（zip、DLLs、site-packages、核心目录）。有 _pth 时 PYTHONPATH 不生效，
  所以核心目录 ..\\core 也写进去。
用 3.12 跑（pyc 只认小版本），unchecked-hash：不比对时间戳，解压后时间变了照样用。
"""

from __future__ import annotations

import compileall
import os
import py_compile
import shutil
import sys
import zipfile
from pathlib import Path

PY_TAG = "python312"
_DROP = {"pip", "bin", "__pycache__"}
_ZIP_DATA_OK = {"tzdata"}
# 命名空间包（没有 __init__.py、由好几个 wheel 各装一部分）：zipimport 拼不起来，留在磁盘上
_NAMESPACE_ON_DISK = {"PyObjCTools"}
_KEEP_META = {"METADATA", "entry_points.txt", "top_level.txt"}
_PURE_SUFFIX = {".py"}
# 说明文档、占位文件、类型存根：运行时没人读，直接丢掉，不让它们把一个纯 Python 包挡在 zip 外面
_IGNORABLE = {".pyi", "py.typed", ".md", ".rst", ".keep"}
# 编译期才用的东西（C 头文件、Cython / Fortran 源码），装好之后运行时用不上
_BUILD_ONLY = {".h", ".c", ".cpp", ".pxd", ".pxi", ".pyx", ".f", ".f90", ".pyf"}


def _files(p: Path):
    return [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file()]


def _is_pure(entry: Path) -> bool:
    if entry.name in _NAMESPACE_ON_DISK:
        return False
    if entry.name.split(".")[0] in _ZIP_DATA_OK:
        return not any(f.suffix in (".pyd", ".so", ".dll") for f in _files(entry))
    for f in _files(entry):
        if "__pycache__" in f.parts:
            continue
        if f.suffix not in _PURE_SUFFIX and f.suffix not in _IGNORABLE and f.name not in _IGNORABLE:
            return False
    return True


def _compile(src: Path) -> bytes | None:
    tmp = src.with_suffix(".pyc.tmp")
    try:
        py_compile.compile(str(src), cfile=str(tmp), dfile=src.name, doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
        return tmp.read_bytes()
    except py_compile.PyCompileError:
        return None
    finally:
        tmp.unlink(missing_ok=True)


def _zip_tree(z: zipfile.ZipFile, base: Path, entry: Path) -> int:
    """源码和 pyc 都放进 zip：pyc 让导入不必再编译，源码让出错时的回溯带得上行内容。"""
    n = 0
    for f in sorted(_files(entry)):
        if "__pycache__" in f.parts or f.suffix in _IGNORABLE or f.name in _IGNORABLE:
            continue
        rel = f.relative_to(base).as_posix()
        z.write(f, rel)
        n += 1
        if f.suffix == ".py":
            pyc = _compile(f)
            if pyc is not None:
                z.writestr(rel[:-3] + ".pyc", pyc)
    return n


def _dist_tops(dist: Path) -> set[str]:
    rec = dist / "RECORD"
    tops: set[str] = set()
    if rec.exists():
        for line in rec.read_text(encoding="utf-8", errors="replace").splitlines():
            first = line.split(",", 1)[0].split("/", 1)[0]
            if first and not first.endswith((".dist-info", ".data")) and first != "..":
                tops.add(first)
    return tops


def _sourceless(root: Path) -> None:
    """磁盘上的包：每个 .py 编成同目录的 .pyc 再删掉 .py。"""
    for f in list(root.rglob("*.py")):
        pyc = _compile(f)
        if pyc is not None:
            f.with_suffix(".pyc").write_bytes(pyc)
            f.unlink()
    for f in list(root.rglob("*")):
        if f.is_file() and (f.suffix in _IGNORABLE or f.suffix in _BUILD_ONLY or f.name in _IGNORABLE):
            f.unlink()
    for d in list(root.rglob("__pycache__")):
        shutil.rmtree(d, ignore_errors=True)


def pack_site(sp: Path, zip_path: Path) -> tuple[int, int]:
    for name in _DROP:
        shutil.rmtree(sp / name, ignore_errors=True)
    for d in sp.glob("pip-*.dist-info"):
        shutil.rmtree(d)
    entries = [e for e in sp.iterdir() if not e.name.endswith((".dist-info", ".data")) and e.name != zip_path.name]
    zipped: set[str] = set()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for e in sorted(entries):
            if e.suffix in (".pth",):
                continue
            if _is_pure(e):
                _zip_tree(z, sp, e)
                zipped.add(e.name)
                shutil.rmtree(e) if e.is_dir() else e.unlink()
        for dist in sorted(sp.glob("*.dist-info")):
            tops = _dist_tops(dist)
            if tops and tops <= zipped | {t for t in tops if t.endswith(".py") and t[:-3] in zipped}:
                for f in dist.iterdir():
                    if f.name in _KEEP_META:
                        z.write(f, f.relative_to(sp).as_posix())
                shutil.rmtree(dist)
            else:
                for f in dist.iterdir():
                    if f.name not in _KEEP_META:
                        shutil.rmtree(f) if f.is_dir() else f.unlink()
    _sourceless(sp)
    return len(zipped), sum(1 for _ in sp.rglob("*") if _.is_file())


def pack_stdlib(py: Path) -> None:
    lib = py / "Lib"
    zp = py / f"{PY_TAG}.zip"
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
        for e in sorted(lib.iterdir()):
            if e.name == "site-packages":
                continue
            _zip_tree(z, lib, e)
            shutil.rmtree(e) if e.is_dir() else e.unlink()


def write_pth(py: Path) -> None:
    (py / f"{PY_TAG}._pth").write_text(
        f"{PY_TAG}.zip\nDLLs\nLib\\site-packages\nLib\\site-packages\\site-packages.zip\n..\\core\nimport site\n",
        encoding="utf-8")


def main() -> None:
    py = Path(sys.argv[1])
    windows = "--windows" in sys.argv
    sp = py / "Lib" / "site-packages" if windows else Path(sys.argv[2])
    before = sum(1 for _ in py.rglob("*") if _.is_file())
    n_zip, left = pack_site(sp, sp / "site-packages.zip")
    if windows:
        pack_stdlib(py)
        write_pth(py)
    after = sum(1 for _ in py.rglob("*") if _.is_file())
    print(f"收进 zip 的包 {n_zip} 个；site-packages 磁盘上剩 {left} 个文件；Python 目录 {before} → {after} 个文件")


if __name__ == "__main__":
    main()
