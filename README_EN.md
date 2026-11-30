<p align="center">
  <img src="app/build/icon-256.png" width="88" height="88" alt="Vela">
</p>

<h1 align="center">Vela (轻舟)</h1>

<p align="center">
  A local-first desktop AI workspace that edits real Office files, runs scheduled routines, drives the browser, codes in your local repositories, and offers a lightweight Chat mode with human-like memory.<br>
  Bring any OpenAI-compatible model. Your chats, files, and history stay on your machine.
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <strong>English</strong> · <a href="LICENSE">AGPL-3.0 License</a>
</p>

---

## See How It Works

### 1. Office / General Mode: Read files, confirm before writing, undo in one click

Drop in files or folders and describe the job. Before modifying anything on disk, Vela asks in plain language and snapshots the originals—so one click on **Undo** restores everything cleanly.

![Office mode demo: read expense sheets, approve confirmation card, generate Excel summary with one-click undo](assets/demo-office.gif)

### 2. Code Mode: Edit repositories, run tests, inspect live diffs

Switch to **Code** mode and open any local folder. Every file change is tracked relative to before the conversation touched it, shown live in the right-hand diff panel with per-file undo and Git commit support.

![Code mode demo: edit API endpoint, run pytest, inspect real-time diff panel](assets/demo-code.gif)

### 3. Chat Mode (Pure Chat): Lightweight, token-saving, with human-like memory & personas

Switch to **Chat** mode for everyday conversation with zero local tool overhead: it saves tokens, never modifies files on disk, and optionally supports web search (including vertical search for WeChat Official Accounts and Bilibili, plus Bilibili video key-content extraction) as well as read-only reference files and images.

![Chat mode demo: switch tones and personas, toggle web search, and receive memory-aware answers with inline citations](assets/demo-talk.gif)

- **Tones & Custom Personas**: Choose from 5 built-in tones (*Natural*, *Concise*, *Warm*, *Candid*, *Rigorous*) or create custom personas—each with its own isolated memory layer and an optional toggle to share your base profile.
- **Human-like Long-term Memory & Incognito**: Memories are ranked by importance and evolve with a natural forgetting curve and recall reinforcement. Start an **Incognito** chat anytime to neither read nor record memory.
- **One-Click Mode Handoff & Chat History Import**: When a casual conversation turns into real file work or coding, hand off the thread context directly into **General** or **Code** mode. You can also import your exported DeepSeek web chat history (folder / ZIP / JSON) directly into local SQLite from Settings.

---

## Why Vela

Most commercial AI apps today keep getting heavier and noisier—cramming discovery feeds, plugin marketplaces, paywall popups, and dozens of bloated features nobody asked for into a single client, while forcing cloud accounts, mandatory sync, and opaque telemetry that quietly harvests your chats, documents, and personal habits. Meanwhile, other desktop agents swing to the opposite extreme, burying everyday users under complex node graphs and IDE chrome.

Vela takes the opposite stand: **genuinely lightweight, strictly local-first, privacy-respecting, and focused on getting real work done.**

- **Lightweight by design, zero bloat**: Built with framework-free native ES modules and a lean local Python core. No ads, no feeds, no account login walls, no permanent file-tree clutter, and no YAML workflow syntax to learn—just a clean workspace where you drop files in and start working.
- **Truly local-first & privacy-owned**: No cloud account system, no background telemetry, and no silently syncing your files or conversations to third-party servers. All chats, long-term memories, image attachments, and full-text indexes live solely in your local SQLite database. Requests go straight to the model endpoint you choose (and run 100% offline with local Ollama / vLLM / LM Studio), and you can even migrate your DeepSeek web chat archive back onto your own machine.
- **Human-readable confirmations & real undo**: Three permission levels (*Manual*, *Auto*, *Bypass*). Every file write snapshots the original first. Irreversible actions—deleting files, `git push`, `git reset --hard`, submitting web forms—still pause for confirmation even in *Auto* mode.
- **Edits native Office files directly**: Reads and edits `.docx`, `.xlsx`, `.pptx`, and `.pdf` in place while preserving layouts, tables, charts, and formulas. Handles long documents page-by-page with search and a reading ledger instead of overflowing context.
- **Three modes, one engine**: *General* mode covers document processing, web research with inline citations (including WeChat and Bilibili extraction), an embedded browser pane, desktop UI automation, and scheduled/folder-watched routines. *Code* mode covers repo editing, command execution (sandboxed via `sandbox-exec` on macOS), background dev servers, and live Git diffs. *Chat* mode focuses on fast, low-token conversation with tones, custom personas, human-like long-term memory, incognito threads, and one-click handoff to execution modes.
- **Model-agnostic, zero vendor lock-in**: Works with any OpenAI-compatible endpoint—DeepSeek, OpenAI, Kimi, Qwen, GLM, Ollama, vLLM, LM Studio, or your own gateway—with instant inline switching.

---

## Three Modes at a Glance

| | General Mode (Office) | Code Mode (Dev) | Chat Mode (Pure Chat) |
| --- | --- | --- | --- |
| **Built for** | Word / Excel / PPT / PDF editing, multi-file summaries, long-doc reading, web search with citations, scheduled & file-triggered routines, browser & desktop automation | Opening local projects, editing code, running builds/tests, starting local dev servers & checking pages, multi-repo write controls | Everyday chat, brainstorming, writing polish, quick web lookups (incl. WeChat & Bilibili), companionship & custom personas |
| **File Scope** | Only files/folders you explicitly attach (plus creating new outputs in Desktop / Documents / Downloads) | Scoped to the opened project folder (multi-repo workspaces let you choose which repos are writable) | Zero local write tools—never touches your disk; supports read-only reference files/images and optional web search |
| **Rollback & Handoff** | Automatic pre-edit backups with one-click per-turn **Undo** | Diffs anchored to pre-conversation state; inspect, undo per-file or all, and commit from the side panel | Zero risk of disk modification; one-click handoff carries context into General or Code mode whenever action is needed |
| **Reuse & Memory** | Explicit notes (*Remembered*), reusable procedures, calendar/holiday-aware routines | Reads `AGENTS.md` / `VELA.md` / `CLAUDE.md` and supports parallel read-only exploration subagents | Human-like long-term memory (importance tiers + forgetting curve + persona isolation), 5 tones & custom personas, incognito chats |

---

## Quick Start

Requires **Python 3.12+** ([`uv`](https://docs.astral.sh/uv/) recommended) and **Node.js 20+**. Runs on macOS and Windows.

### 1. Set up the Python core

```bash
cd core
uv venv -p 3.12 .venv
uv pip install -p .venv/bin/python -r requirements.txt
```

### 2. Install & launch the Electron app

```bash
cd app
npm install
npm start
```

On first launch, Vela opens **Settings → Model**. Enter any OpenAI-compatible base URL, model name, and API key (optional for local servers like Ollama / vLLM), click **Test**, and save.

> Tip: To run against an isolated data directory during development:
> ```bash
> VELA_USER_DATA=/tmp/vela-dev npm start
> ```

---

## Packaging

Build scripts bundle `python-build-standalone` alongside Electron so end users don't need Python or Node.js installed:

```bash
# macOS (arm64 by default; use ARCH=x64 for Intel)
ARCH=arm64 app/build-mac.sh
# Output: app/dist/Vela-<version>-mac-arm64.dmg

# Windows x64 (cross-built on macOS / Linux; requires makensis)
app/build-win.sh
# Output: app/dist/installer/Vela-Setup-<version>.exe + portable zip
```

For team deployments, you can optionally place a `vela.json` file next to the executable to pre-configure a default model or private update feed (see `core/vela_core/config.py`).

---

## Architecture

Vela runs as an **Electron desktop shell** paired with an **embedded local Python core**. The core listens on an ephemeral `127.0.0.1` port authenticated via a per-launch `VELA_TOKEN` environment variable. The UI communicates over localhost HTTP + SSE and is written in framework-free ES modules.

```text
vela/
├── app/                     # Electron shell & native ES module UI
│   ├── main.js              # Main process: spawns Python core, tray, single-instance, updater, browser pane
│   ├── preload.js           # Sandboxed IPC bridge (window.vela)
│   ├── pane.js              # Embedded side browser pane (Playwright over CDP)
│   ├── updater.js           # SHA-256 verified in-app updater
│   ├── renderer/            # Framework-free UI (chat, diff panel, memory, settings)
│   ├── build/               # Cross-platform icons & installer artwork
│   └── build-mac.sh / build-win.sh / installer.nsi
├── core/                    # Python agent core & unit tests
│   ├── vela_core/           # FastAPI server, agent loop, Office engine, longdoc, browser/desktop, sandbox
│   └── tests/               # 460+ unit tests
└── eval/                    # End-to-end evaluation suite (20-task benchmark + domain evals)
```

---

## Tests & Benchmarks

```bash
# Run all unit tests
core/.venv/bin/python -m pytest -q core/tests
```

An end-to-end evaluation suite covering Office files, long documents, web research, desktop automation, coding, and ask-vs-act calibration is included under [`eval/`](eval/README.md).

---

## License

Licensed under the [GNU AGPL-3.0](LICENSE). Derivative distributions and network services must be open-sourced under AGPL-3.0; please contact the author for commercial licensing.
