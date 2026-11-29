# 轻舟 · Vela 评测套件

评测套件用来度量模型与 Agent 端到端在办公文档、浏览器、桌面软件、长文档、音视频、编程等真实任务中的表现，包含两类测试：

1. **端到端产品评测（走 `vela_core` 完整循环）**：
   - `eval/agent_bench/`：20 题回归主套件（含 base / hard / xhard 三档，加权给分 + 模拟用户确认/计划卡交互）
   - `eval/code_tasks.py`：代码模式端到端任务（含隐藏测试与页面验收）
   - `eval/desktop_tasks.py`：桌面软件操作任务（无头 Chromium 模拟报销软件窗口）
   - `eval/pptx_tasks.py`：PowerPoint 原件编辑任务
   - `eval/longdoc_tasks.py`：长文档精读、检索与摘要任务
   - `eval/web_tasks.py`：联网检索与网页精读任务（`web_search` / `web_read`）
   - `eval/ffmpeg_tasks.py`：缺失工具自安装与多媒体处理任务
   - `eval/ask_rate.py`：判断模型「该直接执行还是先询问用户」的边界
2. **最小 Agent 通道基准（`eval/run.py` + `eval/harness/`）**：不带产品确认闸，纯测模型走文件、浏览器、截图键鼠与诊断各条通道的能力。

## 快速运行

先准备好 Python 虚拟环境（见根目录 README），并在某个数据目录里配置好 `config.json`（或复制 `eval/config.ini.example` 到 `eval/config.ini`）：

```bash
# 20 题端到端回归主套件
core/.venv/bin/python -m eval.agent_bench.bench --data <数据目录> --tasks base --jobs 4

# 单项端到端任务
core/.venv/bin/python eval/code_tasks.py <数据目录> all 1
core/.venv/bin/python eval/pptx_tasks.py <数据目录> all 1
core/.venv/bin/python eval/longdoc_tasks.py <数据目录> all 1
core/.venv/bin/python eval/web_tasks.py <数据目录> all 1 --json eval/results/web.jsonl
core/.venv/bin/python eval/desktop_tasks.py <数据目录> all 1

# 最小通道基准
cp eval/config.ini.example eval/config.ini
core/.venv/bin/python eval/run.py --tasks B1,E3 --thinking off --screen marks
```

结果默认输出到 `eval/results/<时间戳>/`（已加入 `.gitignore`），包含 `summary.md`、`results.jsonl`、每题完整轨迹 `transcripts/` 以及产出文件 `work/`。

## 目录结构

| 部分 | 位置 | 说明 |
| --- | --- | --- |
| 回归主套件 | `agent_bench/` | 20 道端到端综合评测题与自动判分器 |
| 专项端到端脚本 | `*_tasks.py`、`ask_rate.py` | 代码、PPT、长文档、上网、桌面、音视频等专项评测 |
| 最小 Agent 循环 | `harness/agent.py` | 轻量循环，用于剥离产品层单独测量模型能力 |
| 通道工具 | `harness/tools_*.py` | 复用 `vela_core.office` 与 Playwright 模拟各通道 |
| 模拟系统 | `fixtures/oa/`、`fixtures/finance/` | 模拟企业 OA（审批/通讯录/请假单）与桌面报销客户端 |
