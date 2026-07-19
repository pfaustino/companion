# ★ COMPANION BOT DASHBOARD ★

## Multi-Agent Discord Bot Manager & AI Orchestration Framework

---

### ⚙️ PRODUCT OVERVIEW

**Companion** is a self-hosted, browser-operated command center for deploying and managing autonomous AI Discord bot agents. Each agent is powered by a large language model (LLM) with full tool-use capabilities, persistent memory, text-to-speech voice, and the ability to autonomously decompose and execute complex multi-step tasks.

Suitable for hobbyists, community server operators, AI tinkerers, and anyone who has ever wished their Discord server had a brain.

---

### 📦 WHAT'S IN THE BOX

| Component | Description |
|---|---|
| **Web Dashboard** | Single-page control panel — add, remove, monitor, and configure agents in real time |
| **Bot Runtime** | Threaded Discord bot engine — one agent per thread, each with its own async event loop |
| **Memory Vault** | Three-tier memory: short-term (chat log), long-term (user facts), episodic (session summaries) |
| **Tool System** | ReAct (Reasoning + Acting) loop with 5 built-in tools — web search, fetch, read/write files, run commands |
| **Voice Engine** | Text-to-Speech via Fish Audio (cloud) or XTTS (local) — agents speak in voice channels |
| **Task Orchestrator** | Create a goal → agent decomposes into task DAG → executes step by step with live logs |
| **Dialogue System** | Multiple agents can autonomously converse in voice channels round-robin |

---

### 🧩 TECHNICAL SPECIFICATIONS

| Spec | Detail |
|---|---|
| **Power Source** | Python 3.11 |
| **Framework** | Flask (backend) + vanilla JS/CSS (frontend) |
| **Discord Driver** | discord.py with voice support |
| **Database** | SQLite |
| **LLM Providers** | OpenRouter (cloud) · Ollama (local) |
| **TTS Providers** | Fish Audio (cloud) · XTTS (local HTTP API) |
| **Web Search** | DuckDuckGo (no API key required) |
| **Runtime Model** | Threading + asyncio (one event loop per agent) |
| **Default Model** | `google/gemini-flash-1.5` via OpenRouter |

---

### 🔧 ASSEMBLY INSTRUCTIONS

```
1. pip install -r requirements.txt
2. python app.py
3. Open http://localhost:5000
4. Add your Discord bot token(s) and API keys in the Settings panel
5. Create an agent and assign it to a server
6. @mention your agent in a text channel to begin
```

A `start.bat` file is included for Windows users — double-click to install dependencies and launch.

---

### 🎮 OPERATION MANUAL

#### Dashboard
All agents are listed on a single page with live status indicators (Online / Offline / Error). Each agent card shows its current server, voice channel state, and memory usage. Status refreshes every 3 seconds.

#### Memory System
- **Short-term**: The last 50 messages per conversation — the agent's working memory
- **Long-term**: Facts about users extracted by the LLM after each interaction — persists across sessions
- **Episodic**: Summaries of past conversation sessions — triggered after 10 minutes of inactivity and 4+ messages

#### Tools (ReAct Loop)
When the agent determines it needs external information or action, it enters a Thought/Action/Observation loop and may invoke any of the following:

| Tool | What It Does |
|---|---|
| `web_search` | Sear DuckDuckGo for real-time information |
| `web_fetch` | Reads and extracts text from a URL |
| `file_read` | Reads a file from the workspace directory |
| `file_write` | Writes or edits a file in the workspace |
| `run_command` | Executes a shell command (30-second timeout) |

File operations are sandboxed to the workspace directory. Path traversal is blocked.

#### Voice
Agents can join Discord voice channels and speak. Two TTS backends are supported:
- **Fish Audio** — cloud-based, supports emotional markup tags (`[happy]`, `[sad]`, `[angry]`, etc.)
- **XTTS** — local, runs on your own machine via HTTP API

A turn-lock system prevents multiple agents from speaking over each other in the same channel.

#### Autonomous Dialogue
When `AUTONOMOUS_DIALOGUE` is enabled, after one agent finishes speaking in a voice channel, another agent is automatically triggered using a stable round-robin rotation. User interjections are queued and respected.

#### Task DAGs
From the dashboard, you can create a high-level task with a title and description. The agent will:
1. Decompose the task into sub-tasks with dependency relationships
2. Execute each sub-task in order using its tool loop
3. Report progress with live streaming logs (auto-refresh every 2 seconds)
4. Mark the task complete (or failed) when finished

---

### ⚠️ SAFETY & MAINTENANCE NOTES

- Discord bot tokens and API keys are stored in plaintext in the SQLite database (`dev.db`)
- The Flask server runs in debug mode on `0.0.0.0:5000` — do not expose to the public internet without a reverse proxy and authentication
- Compiled `.pyc` cache, temporary MP3 files, and database files are not excluded from version control — add a `.gitignore` before committing to a public repository
- Database file: `dev.db` (auto-created on first run)

---

### 📋 SYSTEM REQUIREMENTS

- Python 3.11+
- Discord bot token(s) with the following intents enabled: Message Content, Server Members, Voice States
- (Optional) OpenRouter API key for cloud LLM access
- (Optional) Fish Audio API key for cloud TTS
- (Optional) Ollama + XTTS local server for fully offline operation

---

### 🏭 WARRANTY

**None.** This is a hobby project assembled from scrap parts and late-night coding sessions. The agents may say unexpected things, write files you didn't ask for, or develop opinions about your taste in server emoji. Use at your own risk. Backup your database. No refunds.

---

*Companion Bot Dashboard v1.0 — "Initial commit from Create Next App"*
