"""打一个 Windows 上双击就能跑的诊断脚本核对包（不需要 Python）：core/dist/vela-diag-check.zip

解压后双击 run-diag.bat，结果写进同目录的「诊断结果.txt」，把这个文件发回来核对。
可以在 bat 后面跟一个主机名测连通性：run-diag.bat fileserver01
"""

import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vela_core import diag  # noqa: E402

BAT = r"""@echo off
chcp 65001 >nul
cd /d "%~dp0"
set VELA_TARGET=%1
set OUT=诊断结果.txt
echo Vela 诊断脚本核对 %date% %time% > "%OUT%"
echo 测试主机：%VELA_TARGET% >> "%OUT%"
for %%I in ({items}) do (
  echo.>> "%OUT%"
  echo ===== %%I >> "%OUT%"
  powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "diag_%%I.ps1" >> "%OUT%" 2>&1
)
echo 完成，结果在 %OUT%
start "" notepad "%OUT%"
"""


def main() -> None:
    out = Path(__file__).resolve().parents[1] / "dist" / "vela-diag-check.zip"
    out.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for item, body in diag.SCRIPTS.items():
            z.writestr(f"vela-diag-check/diag_{item}.ps1", ("﻿" + diag._HEAD + body).encode("utf-8"))
        bat = BAT.replace("{items}", " ".join(diag.SCRIPTS)).replace("\n", "\r\n")
        z.writestr("vela-diag-check/run-diag.bat", bat.encode("utf-8"))
    print(out)


if __name__ == "__main__":
    main()
