# CRAiG — Claude RAG UI

A professional web UI for browsing, querying and analysing a **Claude Code knowledge base** indexed with [fastembed](https://github.com/qdrant/fastembed).

![CRAiG screenshot](https://raw.githubusercontent.com/sangelastro/CRAiG-claude-rag-ui/main/docs/screenshot.png)

## Features

| Section | What it does |
|---|---|
| 📚 Knowledge Base | Browse Markdown files with rendered preview and chunk viewer |
| 🕸️ Knowledge Graph | Force-directed graph — nodes = KB sections, edges = semantic similarity (cosine ≥ threshold). Click any node to open the section in the viewer. |
| 🗄️ Database | Paginated table of all chunks + search history |
| 🔍 Semantic Search | Multilingual semantic search via `paraphrase-multilingual-MiniLM-L12-v2` |
| ✏️ Inject Knowledge | Write or edit Markdown files with live preview + automatic reindex |
| 📊 Token & Savings | RAG efficiency metrics — tokens served vs full-file reads |
| 🔬 Network Analysis | Social Network Analysis on the KB graph: Degree, PageRank, Betweenness, Clustering — all nodes coloured in the graph |
| 💬 Claude Sessions | Search your Claude Code sessions by keyword (BM25 via [claude-search](https://github.com/sangelastro/claude-search)) or list them by date/name, read any conversation, then **resume it and keep working from the browser**: streaming replies, collapsible tool calls, permission prompts as Allow / Always allow / Deny buttons, AskUserQuestion and plan approval, interrupt, permission mode switch, several live sessions at once. |
| 🔀 Shared sessions | The same Claude Code session in the browser **and** in a terminal at the same time: chat view, the real terminal UI (xterm.js), permission prompts as buttons, `craig attach` from any terminal. |
| 🔔 team-bus | Optional: if the `team-bus` Claude Code plugin is installed, CRAiG becomes your listening station — bell with unread badge, desktop notification, soft chime for direct messages, reply and message colleagues from the panel. |

**UI features**: collapsible sidebar, light/dark theme, shimmer effect, semantic edge slider (0.50–0.95), SNA node colouring.

## Stack

- **Backend**: FastAPI + uvicorn
- **Embeddings**: [fastembed](https://github.com/qdrant/fastembed) — `paraphrase-multilingual-MiniLM-L12-v2` (384-dim, multilingual)
- **Storage**: SQLite (`chunks` + `search_stats` tables)
- **Frontend**: Vanilla JS + D3.js v7 + marked.js + Chart.js v4 (all CDN, no build step)

## Requirements

```
fastapi
uvicorn
fastembed
numpy
pydantic
```

Install:

```bash
pip install -r requirements.txt
```

## Setup

CRAiG expects a directory of Markdown `.md` files and a SQLite index built by [claude-rag](https://github.com/sangelastro/claude-rag) (or any compatible indexer that writes to `rag/kb.db`).

Default KB path: `~/.claude/kb/` — override with env vars:

```bash
# Optional overrides
export CRAiG_KB_DIR=/path/to/your/kb
export CRAiG_DB_PATH=/path/to/your/kb/rag/kb.db
```

The DB is auto-created and auto-indexed on first run if the KB directory contains `.md` files.

## Run

```bash
python app.py
# or
uvicorn app:app --host 127.0.0.1 --port 7272
```

Then open **http://127.0.0.1:7272**.

On Windows:

```bat
run.bat
```

## Claude Code sessions in the browser

The **💬 Sessioni Claude** view replaces the terminal workflow `claude-search <keywords>` / `claude-search --list` → `claude --resume`:

1. type keywords (tick *anche risposte di Claude* to also search Claude's replies and tool inputs) or leave the box empty to list everything;
2. click a session to read it;
3. press **▶ Riprendi (condivisa con il terminale)** to continue it as a shared session (next section), **Chat semplice** for a browser-only chat, or **＋** to start a new one in a folder.

Live sessions run the Claude Code CLI through the [Claude Agent SDK](https://pypi.org/project/claude-agent-sdk/) with `resume=<session id>` and your user/project/local settings, so the same session file, CLAUDE.md, plugins, hooks, MCP servers and permission rules apply as in the terminal. Anything that would prompt in the terminal is shown as a card to approve or deny. Sessions keep running when you switch view or reload the page; the sidebar shows which ones are working or waiting for you, and you get a desktop notification when one needs approval or finishes while the tab is in the background.

Not available in the browser: the interactive TUI-only commands (pickers such as `/config` or `/model`); use the permission-mode selector in the chat header instead.

Requirements: `pip install -r requirements.txt` (adds `claude-search`, `claude-agent-sdk`, `uvicorn[standard]` for WebSockets) and the `claude` CLI on `PATH` (or `CRAIG_CLAUDE_CLI=/path/to/claude`).

**Security**: these endpoints drive a coding agent on your machine. The server binds to `127.0.0.1`, and the sessions, chat and team-bus APIs reject any request whose `Host` or `Origin` is not loopback (WebSockets included), which blocks cross-site and DNS-rebinding access. Model output is sanitised with DOMPurify before rendering. Do not expose the port on a network.

## Shared sessions: browser and terminal on the same session

**▶ Riprendi (condivisa con il terminale)** runs the session as a Claude Code *background session* (`claude --bg`) and CRAiG holds its single `claude attach` in a pseudo-terminal. From there:

- **Chat** tab: the conversation, live from the session file; type below to send a prompt. When Claude asks for permission or a choice, a banner shows the question with one button per option (plus *Esc*).
- **Terminale** tab: the real Claude Code UI in the browser (slash commands, pickers, `/config`, `/model`… everything the terminal has).
- **From a terminal**: `craig attach <name|id>` shows the same session; what you type there appears in the browser and vice versa. **Ctrl+\** detaches; the session keeps running.

```
craig ls                    shared sessions, plus sessions open in a normal terminal
craig attach <name|id>      open a shared session in this terminal
craig share <session-id>    make an existing (closed) session shared
craig new <folder> [name]   start a new shared session in <folder>
```

(`craig.bat` on Windows; `python craig.py …` elsewhere. Server address: `CRAIG_URL`, default `http://127.0.0.1:7272`.)

Rules of the game:

- Use `craig attach`, **not** `claude attach`: Claude Code allows one attachment per session, and a second one kicks CRAiG out (the header then offers *↻ Ricollega*).
- A session that is open in a normal `claude` terminal is listed as *nel terminale* and shown read-only, live; close it there and press *Condividi* to take it over.
- Background sessions need a trusted folder (accept the trust prompt once with a normal `claude` in that folder).
- Shared sessions survive a CRAiG restart (state in `~/.craig/shared.json`, or `CRAIG_HOME`); *✕ Termina* stops the background session.
- The **Chat semplice** button keeps the Agent SDK chat described above (no terminal, no `craig attach`).

Extra requirements: `pywinpty` on Windows or `ptyprocess` elsewhere, `pyte`, `websockets` (all in `requirements.txt`).

## team-bus notifications (optional)

If the `team-bus` plugin is installed in Claude Code, CRAiG starts the plugin's own monitor in a dedicated folder and asks it to listen, exactly like `/team-bus:listen` in a terminal. Broker address and identity stay in the plugin and in `~/.team-bus`; CRAiG only reads the monitor's output and talks to it over its local pipe. There is one listener per user: starting CRAiG moves listening here, running `/team-bus:listen` elsewhere moves it back (the panel then offers *Riprendi ascolto qui*).

| Variable | Default | |
|---|---|---|
| `CRAIG_TEAMBUS` | `auto` | `off` disables it (use it for a second CRAiG instance) |
| `CRAIG_TEAMBUS_PLUGIN` | found in `~/.claude/plugins/installed_plugins.json` | plugin folder |
| `CRAIG_TEAMBUS_DIR` | `~/.craig/team-bus-listener` | folder the listener runs in |

## KB file naming conventions

CRAiG colour-codes files by prefix:

| Prefix | Type | Colour |
|---|---|---|
| `schema_` | DB schemas, data models | Blue |
| `reference_` | Operational runbooks, API docs | Purple |
| `project_` | Project-specific notes | Cyan |
| *(other)* | Generic | Grey |

## Knowledge Graph

Nodes represent unique **sections** (Markdown `##` headings) of KB files. Edges are drawn between sections whose embedding cosine similarity exceeds the threshold slider value. The graph uses:

- **Cluster force** — sections from the same file gravitate together
- **Node size** — proportional to the number of sub-chunks in that section
- **Node colour** — by file (default) or by SNA metric (Degree / PageRank / Betweenness / Clustering)
- **Edge colour** — amber, opacity and width proportional to similarity score

Click any node to navigate directly to that section in the KB viewer.

## License

MIT
