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
