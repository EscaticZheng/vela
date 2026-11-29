<p align="center">
  <img src="app/build/icon-256.png" width="88" height="88" alt="轻舟 · Vela">
</p>

<h1 align="center">轻舟 · Vela</h1>

<p align="center">
  装在你电脑上的桌面 AI 工作台。能直接处理文档、跑例行任务、操作浏览器，也能打开项目写代码。<br>
  对话与文件全留在本机，接任意 OpenAI 兼容模型即可使用。
</p>

<p align="center">
  <strong>简体中文</strong> · <a href="README_EN.md">English</a> · <a href="LICENSE">Apache-2.0 License</a>
</p>

---

## 一眼看懂它怎么干活

### 1. 通用 / 办公模式：读文件、弹窗确认、生成结果、一步撤销

把文件或文件夹拖进来，直接说要做什么。写文件之前会先用自然语言弹确认卡，写完自动留改前副本，点一下「撤销这次」就能恢复原样。

![办公模式演示：读取报销单、确认卡审批、生成汇总表并支持一键撤销](assets/demo-office.gif)

### 2. 代码模式：读改项目、跑命令、右侧实时看改动

切到顶部「代码」模式打开任意本地项目目录。改了哪些文件、增删了哪几行都直接列在右侧改动面板里，确认无误再提交，不满意随时单文件或整轮撤销。

![代码模式演示：修改接口并运行测试，右侧实时展示 Diff 与撤销提交](assets/demo-code.gif)

---

## 为什么做轻舟

市面上很多桌面 Agent 工具要么只是一个套壳聊天框（聊完还得自己手动复制粘贴改文件），要么把界面堆成复杂的 IDE 和流程图编辑器，普通办公人员根本无从下手。

轻舟把「简单、可控、真能把活干完」放在第一位：

- **默认就是一个对话框**：不加常驻文件树，不需要写复杂的工作流配置，也不挑用户背景。拖入文件就能开始。
- **可控比全自动重要**：权限分「手动 / 自动 / 跳过确认」三档。所有写盘动作改前自动留副本，随时撤销；删除文件、`git push`、网页提交这类撤不回的操作，即便在「自动」档下也照样停下来问你。
- **直接改原件，不糊弄**：原生读写与局部编辑 `.docx`、`.xlsx`、`.pptx`、`.pdf`，保留原文档版式、表格和图表；遇到几百页的长文档，会按页精读、检索并核对数据，不会一把塞爆上下文。
- **双模式共用一套底盘**：办公模式面向文档汇总、联网查资料（回答附来源标注）、内置浏览器窗格、桌面软件操作、定时/监听新文件的例行任务；代码模式面向项目读写、命令执行（macOS 默认套沙箱）、后台服务管理、Git 分支与 Diff 面板。
- **模型自由，数据本地**：兼容 DeepSeek、OpenAI、Ollama、vLLM、LM Studio 等任意 OpenAI 接口服务，可在设置页配置多个随时切换。对话、记忆和缓存全保存在本机 SQLite。

---

## 两种模式一览

| | 通用模式（办公） | 代码模式（开发） |
| --- | --- | --- |
| **常用场景** | Word / Excel / PPT / PDF 处理、多文件汇总核对、长文档精读、上网查资料、定时例行任务、网页与桌面软件操作 | 打开本地代码仓库、读改源码、跑构建与测试命令、拉起本地开发服务并检查页面、多仓库读写控制 |
| **授权边界** | 仅访问用户拖入或选中的文件/文件夹（可在桌面/文稿/下载新建产出） | 仅限于当前打开的项目目录（多仓库项目可勾选哪些可写、其余只读） |
| **改动回退** | 每轮修改前自动备份原件，结果卡片一键「撤销这次」 | 以本对话动手前为基准，右侧 Diff 面板逐文件查看、单文件或全部撤销、一键 Git 提交 |
| **长期复用** | 主动记录偏好（「记住的事」）、沉淀固定步骤（「学会的做法」）、按日历/节假日或新文件触发例行任务 | 读取项目 `AGENTS.md` / `VELA.md` / `CLAUDE.md`，支持并行子会话检索代码 |

---

## 快速开始

环境要求：**Python 3.12+**（推荐 [`uv`](https://docs.astral.sh/uv/)）和 **Node.js 20+**。支持 macOS 与 Windows。

### 1. 安装后端依赖

```bash
cd core
uv venv -p 3.12 .venv
uv pip install -p .venv/bin/python -r requirements.txt
```

### 2. 安装前端壳并启动

```bash
cd app
npm install
npm start
```

首次启动会自动打开「设置 → 模型」，填入任意 OpenAI 兼容服务地址、模型名和密钥（本地 Ollama / vLLM 可留空密钥），点「试一下」通过后保存即可开始对话。

> 提示：如果只是想单独隔离一份测试数据目录，可以这样启动：
> ```bash
> VELA_USER_DATA=/tmp/vela-dev npm start
> ```

---

## 打包发布

打包脚本会自动拉取 `python-build-standalone` 并打进安装包，目标电脑无需预装 Python 或 Node.js：

```bash
# macOS（默认 arm64，Intel 芯片请传 ARCH=x64）
ARCH=arm64 app/build-mac.sh
# 产物：app/dist/Vela-<版本>-mac-arm64.dmg

# Windows x64（可在 macOS / Linux 上交叉构建，需安装 makensis）
app/build-win.sh
# 产物：app/dist/installer/Vela-Setup-<版本>.exe 与绿色版 zip
```

团队分发时，还可以在可执行文件同级放置 `vela.json` 预置默认模型和自定义更新源（详见 `core/vela_core/config.py`）。

---

## 架构与目录说明

轻舟采用 **Electron 外壳 + 本机内嵌 Python 核心** 的双进程架构：核心监听 `127.0.0.1` 随机端口，外壳通过环境变量 `VELA_TOKEN` 传递随机鉴权令牌，界面与核心之间走本机 HTTP + SSE，页面本身是零框架的原生 ES Module。

```text
vela/
├── app/                     # Electron 桌面外壳与原生前端界面
│   ├── main.js              # 主进程：拉起 Python 核心、窗口/托盘/单实例/更新/浏览器窗格
│   ├── preload.js           # 渲染进程 IPC 桥（window.vela）
│   ├── pane.js              # 内置右侧浏览器窗格（Playwright 经 CDP 驱动）
│   ├── updater.js           # 应用内校验下载与升级
│   ├── renderer/            # 零框架 ES Module 前端界面（对话、改动面板、记忆、设置）
│   ├── build/               # 全平台图标与安装包资源
│   └── build-mac.sh / build-win.sh / installer.nsi
├── core/                    # Python Agent 核心与单元测试
│   ├── vela_core/           # FastAPI 服务、Agent 循环、Office 编辑、长文档、桌面/浏览器、沙箱等
│   └── tests/               # 430+ 项单元测试
└── eval/                    # 端到端评测套件（含 20 题回归主套件与多项专项评测）
```

---

## 测试与评测

```bash
# 运行全部单元测试
core/.venv/bin/python -m pytest -q core/tests
```

项目内置了一套面向真实办公与代码任务的自动化评测套件，包含 20 题端到端回归主套件（`eval/agent_bench/`）及文档、长文、联网、桌面、代码、多媒体等专项脚本。使用说明见 [eval/README.md](eval/README.md)。

---

## 开源协议

本项目基于 [Apache-2.0](LICENSE) 协议开源。
