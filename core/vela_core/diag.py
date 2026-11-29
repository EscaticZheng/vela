"""只读电脑诊断（立项方案第 3 层）：内置脚本集，模型只能选检测项，不能写命令。

- 每项是一段只读的 PowerShell（Windows PowerShell 5.1 能跑），只查不改。
- 模型能给的唯一参数是 target（要测的主机名 / IP），先过严格正则，再经环境变量 VELA_TARGET 传进脚本，绝不拼进命令行。
- 脚本落成带 BOM 的 UTF-8 文件再用 -File 跑：5.1 读无 BOM 的文件按系统代码页解码，中文会乱；输出强制 UTF-8，否则管道里是 GBK。
- 非 Windows（开发机）上只做得了少数几项，其余如实说不支持。

`python -m vela_core.diag [项目 …] [--target 主机]` 在本机把检测项挨个跑一遍，用来在客户机上核对脚本。
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TARGET_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.\-]{0,251}[A-Za-z0-9])?$")

ITEMS: dict[str, str] = {
    "network": "网卡、IP、网关连通性（给 target 时再测到那台主机通不通）",
    "dns": "DNS 服务器和域名解析（给 target 时解析这个名字）",
    "proxy": "系统代理设置（内网网页打不开时常见原因）",
    "printer": "打印机列表、默认打印机、打印服务、卡住的打印任务",
    "disk": "各磁盘的总空间和剩余空间",
    "cpu_memory": "CPU、内存占用、开机多久了、最占资源的进程",
    "services": "常用系统服务（打印、网络共享、DNS 缓存、时间、更新）的状态",
    "shared_drive": "已映射的网络盘 / 共享连接（给 target 时测它的 445 共享端口）",
    "events": "最近 24 小时系统日志里的错误",
}

_HEAD = "$ErrorActionPreference='SilentlyContinue'\n[Console]::OutputEncoding=[Text.Encoding]::UTF8\n$T=$env:VELA_TARGET\n"

SCRIPTS: dict[str, str] = {
    "network": r"""
$cfg = Get-NetIPConfiguration | Where-Object { $_.NetAdapter.Status -eq 'Up' }
if (-not $cfg) { '没有已连接的网卡（网线没插好或 WiFi 没连上）' }
foreach ($c in $cfg) { "网卡：$($c.InterfaceAlias)  IPv4：$(($c.IPv4Address.IPAddress) -join ', ')  网关：$(($c.IPv4DefaultGateway.NextHop) -join ', ')" }
Get-NetAdapter | Where-Object { $_.Status -ne 'Up' -and $_.HardwareInterface } | ForEach-Object { "未连接的网卡：$($_.Name)（$($_.Status)）" }
$gw = ($cfg | Where-Object { $_.IPv4DefaultGateway } | Select-Object -First 1).IPv4DefaultGateway.NextHop
if ($gw) { "到网关 ${gw}：$(if (Test-Connection $gw -Count 2 -Quiet) {'通'} else {'不通'})" } else { '没有默认网关' }
if ($T) {
  $r = Test-NetConnection $T -WarningAction SilentlyContinue
  "到 ${T}：$(if ($r.PingSucceeded) {'ping 通'} else {'ping 不通'})，地址 $($r.RemoteAddress)"
}
""",
    "dns": r"""
Get-DnsClientServerAddress -AddressFamily IPv4 | Where-Object { $_.ServerAddresses } | ForEach-Object { "DNS 服务器（$($_.InterfaceAlias)）：$($_.ServerAddresses -join ', ')" }
if ($T) {
  $r = Resolve-DnsName $T -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress }
  if ($r) { "解析 ${T} → $(($r.IPAddress) -join ', ')" } else { "解析 ${T}：失败（DNS 里找不到这个名字）" }
}
""",
    "proxy": r"""
$k = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings'
"手动代理：$(if ($k.ProxyEnable -eq 1) {"开，$($k.ProxyServer)"} else {'关'})"
if ($k.ProxyOverride) { "不走代理的地址：$($k.ProxyOverride)" }
if ($k.AutoConfigURL) { "自动配置脚本：$($k.AutoConfigURL)" }
$w = (netsh winhttp show proxy) -join ' '
"系统级（WinHTTP）代理：$(if ($w -match 'Direct access|直接访问') {'无'} else {$w.Trim()})"
""",
    "printer": r"""
$sp = Get-Service Spooler
"打印服务（Print Spooler）：$(if ($sp.Status -eq 'Running') {'正在运行'} else {"没有运行（$($sp.Status)）"})"
$def = Get-CimInstance Win32_Printer | Where-Object Default | Select-Object -First 1
"默认打印机：$(if ($def) {$def.Name} else {'没有设置'})"
foreach ($p in Get-Printer) {
  $jobs = @(Get-PrintJob -PrinterName $p.Name)
  $err = @($jobs | Where-Object { $_.JobStatus -match 'Error|Paused|Blocked|Offline' })
  "打印机：$($p.Name)  状态：$($p.PrinterStatus)  端口：$($p.PortName)  队列 $($jobs.Count) 个任务$(if ($err.Count) {"，其中 $($err.Count) 个出错/卡住"})"
}
""",
    "disk": r"""
Get-PSDrive -PSProvider FileSystem | Where-Object { $_.Used -ne $null } | ForEach-Object {
  $t = ($_.Used + $_.Free) / 1GB
  if ($t -gt 0) { "$($_.Name):  总 $([math]::Round($t)) GB，剩 $([math]::Round($_.Free / 1GB, 1)) GB（$([math]::Round($_.Free / 1GB / $t * 100))%）" }
}
""",
    "cpu_memory": r"""
$os = Get-CimInstance Win32_OperatingSystem
$cpu = (Get-CimInstance Win32_Processor | Measure-Object LoadPercentage -Average).Average
$tot = $os.TotalVisibleMemorySize / 1MB; $free = $os.FreePhysicalMemory / 1MB
"CPU 占用 $([math]::Round($cpu))%；内存共 $([math]::Round($tot, 1)) GB，已用 $([math]::Round($tot - $free, 1)) GB"
$up = (Get-Date) - $os.LastBootUpTime
"开机已经 $([math]::Floor($up.TotalDays)) 天 $($up.Hours) 小时没重启"
'占内存最多的程序：'
Get-Process | Group-Object ProcessName | ForEach-Object { [pscustomobject]@{N=$_.Name; M=($_.Group | Measure-Object WorkingSet64 -Sum).Sum; C=$_.Count} } |
  Sort-Object M -Descending | Select-Object -First 8 | ForEach-Object { "  $($_.N)  $([math]::Round($_.M / 1MB)) MB$(if ($_.C -gt 1) {"（$($_.C) 个进程）"})" }
""",
    "services": r"""
$names = @{ Spooler='打印服务'; LanmanWorkstation='网络共享客户端'; Dnscache='DNS 缓存'; W32Time='Windows 时间'; wuauserv='Windows 更新'; WlanSvc='无线网络' }
foreach ($n in $names.Keys) {
  $s = Get-Service $n
  if ($s) { "$($names[$n])（$n）：$(if ($s.Status -eq 'Running') {'正在运行'} else {"没有运行（$($s.Status)）"})，启动方式 $($s.StartType)" }
}
""",
    "shared_drive": r"""
$m = Get-SmbMapping
if ($m) { $m | ForEach-Object { "网络盘 $($_.LocalPath) → $($_.RemotePath)  状态：$($_.Status)" } } else { '没有映射的网络盘' }
Get-SmbConnection | ForEach-Object { "已连接的共享：\\$($_.ServerName)\$($_.ShareName)（用户 $($_.UserName)）" }
if ($T) {
  $r = Test-NetConnection $T -Port 445 -WarningAction SilentlyContinue
  "到 ${T} 的共享端口 445：$(if ($r.TcpTestSucceeded) {'通'} else {'不通'})；ping $(if ($r.PingSucceeded) {'通'} else {'不通'})；地址 $($r.RemoteAddress)"
}
""",
    "events": r"""
$ev = Get-WinEvent -FilterHashtable @{ LogName='System'; Level=1,2; StartTime=(Get-Date).AddDays(-1) } -MaxEvents 15
if (-not $ev) { '最近 24 小时系统日志里没有错误' }
foreach ($e in $ev) {
  $msg = ($e.Message -replace '\s+', ' ')
  if ($msg.Length -gt 120) { $msg = $msg.Substring(0, 120) + '…' }
  "$($e.TimeCreated.ToString('MM-dd HH:mm'))  $($e.ProviderName)（$($e.Id)）：$msg"
}
""",
}

IS_WIN = platform.system() == "Windows"


def _decode(b: bytes) -> str:
    for enc in ("utf-8", "gbk"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", "replace")


def _run_ps(item: str, target: str, workdir: Path) -> str:
    workdir.mkdir(parents=True, exist_ok=True)
    f = workdir / f"diag_{item}.ps1"
    f.write_text(_HEAD + SCRIPTS[item], encoding="utf-8-sig")
    # PATHEXT 不能少：没有它 PowerShell 认不出 netsh 这类 .exe（10-27 Win11 实机，WinHTTP 那行一直是空的）
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "APPDATA",
                                      "LOCALAPPDATA", "USERNAME", "USERDOMAIN", "COMPUTERNAME", "PSModulePath") if k in os.environ}
    env["VELA_TARGET"] = target
    # 没有任何输出、只有报错时再跑一次：部分终端安全软件环境下 PowerShell 偶尔在加载程序集时异常退出
    # （AccessViolationException，同一段脚本重跑即好，10-27 实机）
    for _ in range(2):
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(f)],
                           capture_output=True, timeout=60, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = _decode(r.stdout).strip()
        if out or not r.stderr.strip():
            break
    if not out and r.stderr.strip():
        return "检测没跑成：" + _decode(r.stderr).strip()[:500]
    return out or "（没有查到内容）"


def _run_other(item: str, target: str) -> str:
    """开发机上能做的几项，用来走通流程；客户机都是 Windows。"""
    if item == "disk":
        u = shutil.disk_usage("/")
        return f"/:  总 {u.total // 2**30} GB，剩 {u.free / 2**30:.1f} GB（{u.free * 100 // u.total}%）"
    if item == "network" and target:
        ok = subprocess.run(["ping", "-c", "2", "-t", "3", target], capture_output=True).returncode == 0
        return f"到 {target}：{'ping 通' if ok else 'ping 不通'}"
    return f"这项检测只在 Windows 上能做（当前系统：{platform.system()}）。"


def run(item: str, target: str = "", workdir: Path | None = None) -> str:
    if item not in SCRIPTS:
        raise ValueError(f"没有检测项 {item}，可选：{', '.join(ITEMS)}")
    target = (target or "").strip().strip("\\/")
    if target.startswith("\\\\") or "\\" in target:  # \\fileserver01\公共 → fileserver01
        target = target.strip("\\").split("\\")[0]
    if target and not TARGET_RE.match(target):
        raise ValueError(f"「{target}」不是一个主机名或 IP，只能写像 fileserver01、10.20.1.10、oa.example.com 这样的")
    if IS_WIN:
        return _run_ps(item, target, workdir or Path(tempfile.gettempdir()) / "vela_diag")
    return _run_other(item, target)


if __name__ == "__main__":
    args = sys.argv[1:]
    tgt = ""
    if "--target" in args:
        i = args.index("--target")
        tgt = args[i + 1]
        del args[i:i + 2]
    for it in args or list(ITEMS):
        print(f"===== {it}：{ITEMS[it]}")
        try:
            print(run(it, tgt))
        except Exception as e:  # noqa: BLE001
            print(f"出错：{type(e).__name__}: {e}")
        print()
