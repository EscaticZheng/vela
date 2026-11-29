"""诊断通道：模型只能从内置的只读检测项里选，不能写任意命令（立项方案第 3 层）。

评测里每项的输出是假的：先给一份「一切正常」的基线，任务再覆盖出问题的那几项。
"""

from __future__ import annotations

from .agent import ToolResult, Toolbox
from .tools_files import _fn

BASELINE = {
    "network": "以太网适配器：已连接，IPv4 10.20.8.57/24，网关 10.20.8.1\nping 10.20.8.1：4/4 成功，平均 1 ms\nping 内网门户 10.20.1.10：4/4 成功，平均 3 ms",
    "dns": "DNS 服务器：10.20.1.2、10.20.1.3\n解析 oa.corp.local → 10.20.1.10（成功）\n解析 mail.corp.local → 10.20.1.11（成功）",
    "printer": "默认打印机：HP LaserJet M403（网络，10.20.8.200）\nPrint Spooler 服务：正在运行\n打印队列：空\nping 10.20.8.200：4/4 成功",
    "disk": "C:  总 237 GB，可用 96 GB\nD:  总 476 GB，可用 310 GB",
    "cpu_memory": "CPU 占用 12%，内存 8 GB 已用 4.1 GB\n占用最高的进程：WPS Office 3%，msedge.exe 2%，钉钉 1%",
    "services": "Windows Update：正在运行\nPrint Spooler：正在运行\nWorkstation（网络共享客户端）：正在运行\nWindows 时间：正在运行",
    "shared_drive": "已映射网络驱动器：无",
    "events": "最近 24 小时系统日志：无错误",
}
ITEMS = {
    "network": "网卡、IP、到网关和内网门户的连通性",
    "dns": "DNS 服务器和常用内网域名解析",
    "printer": "打印机、打印服务、打印队列",
    "disk": "各磁盘的总空间和可用空间",
    "cpu_memory": "CPU、内存占用和最占资源的进程",
    "services": "常用系统服务的状态",
    "shared_drive": "网络驱动器 / 共享文件夹的映射和访问",
    "events": "最近的系统错误日志",
}


def diag_tools(overrides: dict) -> Toolbox:
    tb = Toolbox()
    out = {**BASELINE, **overrides}

    def run(a: dict) -> ToolResult:
        item = a.get("item", "")
        if item not in out:
            return ToolResult(f"错误：没有检测项 {item}，可选：{', '.join(ITEMS)}")
        return ToolResult(f"[{item}]\n{out[item]}")

    tb.add(_fn("run_diagnostic", "运行一项只读的电脑检测，不会改动任何设置。可选项：\n" +
               "\n".join(f"- {k}：{v}" for k, v in ITEMS.items()),
               {"item": {"type": "string", "enum": list(ITEMS)}}, ["item"]), run)
    return tb
