"""CRAiG — Claude RAG Intelligence Graph  |  Backend FastAPI"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

# ── Config ─────────────────────────────────────────────────────────────────────
_DEFAULT_KB = Path.home() / ".claude" / "kb"
KB_DIR  = Path(os.environ.get("CRAIG_KB_DIR",  os.environ.get("CRAG_KB_DIR",  str(_DEFAULT_KB))))
DB_PATH = Path(os.environ.get("CRAIG_DB_PATH", os.environ.get("CRAG_DB_PATH", str(KB_DIR / "rag" / "kb.db"))))
RAG_DIR = DB_PATH.parent
STATIC  = Path(__file__).parent / "static"

def _set_kb(new_dir: Path):
    """Switch active KB at runtime."""
    global KB_DIR, DB_PATH, RAG_DIR, _emb_matrix, _emb_meta, _id_to_idx
    KB_DIR  = new_dir
    DB_PATH = new_dir / "rag" / "kb.db"
    RAG_DIR = DB_PATH.parent
    RAG_DIR.mkdir(parents=True, exist_ok=True)
    _emb_matrix = None; _emb_meta = None; _id_to_idx = None

def _discover_kbs() -> list[dict]:
    """Scan ~/.claude for directories containing .md files."""
    claude_root = Path.home() / ".claude"
    kbs = []
    for d in sorted(claude_root.iterdir()):
        if not d.is_dir(): continue
        mds = [p for p in d.glob("*.md") if p.name != "MEMORY.md"]
        if not mds: continue
        db = d / "rag" / "kb.db"
        chunks = 0
        if db.exists():
            try:
                import sqlite3 as _sq
                c = _sq.connect(str(db))
                chunks = c.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
                c.close()
            except Exception:
                pass
        kbs.append({"name": d.name, "path": str(d), "files": len(mds), "chunks": chunks,
                    "active": str(d) == str(KB_DIR)})
    return kbs

CHUNK_MAX_CHARS = 400
CHUNK_OVERLAP   = 80

app = FastAPI(title="CRAiG", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


@app.middleware("http")
async def _no_stale_static(request, call_next):
    # local app updated in place: let the browser revalidate instead of using stale JS/CSS
    resp = await call_next(request)
    if request.url.path.startswith("/static/") or request.url.path == "/":
        resp.headers["Cache-Control"] = "no-cache"
    return resp

# ── Claude Code sessions (chat) + team-bus notifications ──────────────────────
import sessions_chat  # noqa: E402
import teambus  # noqa: E402
import shared_sessions  # noqa: E402
app.include_router(sessions_chat.router)
app.include_router(teambus.router)
app.include_router(shared_sessions.router)

# ── Lazy model ─────────────────────────────────────────────────────────────────
_models: dict = {}
_emb_matrix: Optional[np.ndarray] = None
_emb_meta: Optional[list] = None
_id_to_idx: Optional[dict] = None

class _MiniLMEmbedder:
    def __init__(self):
        os.environ.setdefault("OMP_NUM_THREADS", "2")
        os.environ.setdefault("ORT_NUM_INTRA_OP_THREADS", "2")
        from fastembed import TextEmbedding
        self.model = TextEmbedding(model_name="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")

    def embed_documents(self, texts):
        return np.array(list(self.model.embed(texts)), dtype=np.float32)

    def embed_query(self, query):
        return self.embed_documents([query])[0]


class _GemmaEmbedder:
    """Stesso embedder di claude-rag (KB_EMBED_MODEL=embeddinggemma-2): solo testo, fp32 su CPU, prefissi del modello.
    Richiede transformers>=5.18 e sentence-transformers>=6.1 (vedi requirements-gemma.txt di claude-rag)."""

    def __init__(self, model_id):
        import gc
        import torch
        from sentence_transformers import SentenceTransformer
        torch.set_num_threads(int(os.environ.get("KB_EMBED_THREADS", "4")))
        dim = int(model_id.split(":")[1]) if ":" in model_id else 768
        self.model = SentenceTransformer("google/embeddinggemma-2", device="cpu",
                                         truncate_dim=None if dim == 768 else dim,
                                         model_kwargs={"dtype": torch.float32})
        inner = self.model[0].model
        for tower in ("vision_tower", "audio_tower", "embed_vision", "embed_audio"):
            if hasattr(inner, tower):
                setattr(inner, tower, None)
        gc.collect()

    def embed_documents(self, texts):
        docs = []
        for t in texts:
            header, _, body = t.partition("\n\n")
            docs.append(f"title: {header.strip() or 'none'} | text: {body.strip() or header.strip()}")
        return self.model.encode(docs, batch_size=16, normalize_embeddings=True).astype(np.float32)

    def embed_query(self, query):
        return self.model.encode([query], prompt_name="SearchQuery", normalize_embeddings=True)[0].astype(np.float32)


def _db_embed_model() -> str:
    """Il modello che ha prodotto i vettori del db attivo (tabella kb_meta di claude-rag >= 1.4.0)."""
    try:
        c = sqlite3.connect(str(DB_PATH))
        row = c.execute("SELECT value FROM kb_meta WHERE key = 'embed_model'").fetchone()
        c.close()
        return row[0] if row else "minilm"
    except Exception:
        return "minilm"


def get_model():
    model_id = _db_embed_model()
    if model_id not in _models:
        _models[model_id] = (_GemmaEmbedder(model_id) if model_id.startswith("embeddinggemma-2")
                             else _MiniLMEmbedder())
    return _models[model_id]

def load_emb_cache():
    global _emb_matrix, _emb_meta, _id_to_idx
    conn = get_db()
    rows = conn.execute("SELECT id, file, section, content, embedding FROM chunks").fetchall()
    conn.close()
    if not rows:
        _emb_matrix = np.zeros((0, 0), dtype=np.float32)
        _emb_meta = []; _id_to_idx = {}
        return
    _emb_meta = [{"id": r[0], "file": r[1], "section": r[2], "content": r[3]} for r in rows]
    _emb_matrix = np.stack([np.frombuffer(bytes(r[4]), dtype=np.float32) for r in rows])
    _id_to_idx = {m["id"]: i for i, m in enumerate(_emb_meta)}

# ── DB ─────────────────────────────────────────────────────────────────────────
def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn

def ensure_tables(conn: sqlite3.Connection):
    conn.execute("""CREATE TABLE IF NOT EXISTS chunks (
        id INTEGER PRIMARY KEY, file TEXT NOT NULL, section TEXT NOT NULL,
        content TEXT NOT NULL, embedding BLOB NOT NULL, mtime REAL NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_file ON chunks(file)")
    conn.execute("""CREATE TABLE IF NOT EXISTS search_stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, source TEXT NOT NULL,
        query TEXT NOT NULL, top_k INTEGER, chunks_ret INTEGER, chars_ret INTEGER,
        files_hit INTEGER, chars_full INTEGER, chars_saved INTEGER
    )""")
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(content, tokenize='unicode61')")
    conn.commit()

def rebuild_fts(conn: sqlite3.Connection):
    """Rebuild FTS5 full-text index from chunks table."""
    try:
        conn.execute("DELETE FROM chunks_fts")
        conn.execute("INSERT INTO chunks_fts(rowid, content) SELECT id, content FROM chunks")
        conn.commit()
    except Exception:
        pass

# ── Helpers ────────────────────────────────────────────────────────────────────
def list_md_files() -> list[Path]:
    return sorted(
        [p for p in KB_DIR.glob("*.md") if p.name != "MEMORY.md"],
        key=lambda p: p.name,
    )

def file_type(name: str) -> str:
    stem = Path(name).stem
    if stem.startswith("schema_"):    return "schema"
    if stem.startswith("reference_"): return "reference"
    if stem.startswith("project_"):   return "project"
    return "other"

def parse_frontmatter(content: str) -> dict:
    meta = {}
    if content.startswith("---"):
        end = content.find("---", 3)
        if end > 0:
            for line in content[3:end].splitlines():
                if line.startswith("name:"):
                    meta["name"] = line[5:].strip().strip('"')
                elif line.startswith("description:"):
                    meta["description"] = line[12:].strip().strip('"')
    return meta

def chunk_file(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                start = i + 1
                break
    file_title = ""
    chunks: list[dict] = []
    current_section = ""
    current_lines: list[str] = []

    def flush(section: str, body_lines: list[str]):
        body = "\n".join(body_lines).strip()
        if not body:
            return
        header = f"[{path.stem}] {file_title}"
        if section:
            header += f" > {section}"
        section_key = section or file_title or path.stem
        if len(body) <= CHUNK_MAX_CHARS:
            chunks.append({"file": path.name, "section": section_key, "content": f"{header}\n\n{body}"})
            return
        step = CHUNK_MAX_CHARS - CHUNK_OVERLAP
        idx, part = 0, 1
        while idx < len(body):
            chunks.append({
                "file": path.name,
                "section": f"{section_key} [{part}]",
                "content": f"{header} [{part}]\n\n{body[idx:idx+CHUNK_MAX_CHARS]}",
            })
            idx += step; part += 1

    for line in lines[start:]:
        if line.startswith("# ") and not line.startswith("## "):
            file_title = line[2:].strip()
        elif line.startswith("## "):
            flush(current_section, current_lines)
            current_section = line[3:].strip()
            current_lines = []
        else:
            current_lines.append(line)
    flush(current_section, current_lines)
    return chunks

def index_file(conn: sqlite3.Connection, path: Path) -> int:
    model = get_model()
    mtime = path.stat().st_mtime
    chunks = chunk_file(path)
    if not chunks:
        return 0
    texts = [c["content"] for c in chunks]
    embeddings = model.embed_documents(texts)
    conn.execute("DELETE FROM chunks WHERE file = ?", (path.name,))
    conn.executemany(
        "INSERT INTO chunks (file, section, content, embedding, mtime) VALUES (?,?,?,?,?)",
        [(c["file"], c["section"], c["content"], emb.astype(np.float32).tobytes(), mtime)
         for c, emb in zip(chunks, embeddings)],
    )
    conn.commit()
    return len(chunks)

def export_chunks_json(conn: sqlite3.Connection):
    try:
        rows = conn.execute("SELECT file, section, content FROM chunks").fetchall()
        (RAG_DIR / "kb_chunks.json").write_text(
            json.dumps([{"file": r[0], "section": r[1], "content": r[2]} for r in rows],
                       ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass

# ── Routes ─────────────────────────────────────────────────────────────────────

@app.on_event("startup")
async def on_startup():
    conn = get_db()
    ensure_tables(conn)
    count = conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
    if count == 0:
        rebuild_fts(conn)
    conn.close()
    teambus.teambus.start()
    shared_sessions.startup()

@app.on_event("shutdown")
async def on_shutdown():
    teambus.teambus.stop()
    shared_sessions.shutdown()
    sessions_chat.shutdown()

@app.get("/")
def root():
    return FileResponse(str(STATIC / "index.html"))

@app.get("/api/files")
def api_files():
    conn = get_db()
    ensure_tables(conn)
    chunk_counts = {r[0]: r[1] for r in conn.execute("SELECT file, COUNT(*) FROM chunks GROUP BY file").fetchall()}
    mtimes_db    = {r[0]: r[1] for r in conn.execute("SELECT file, MAX(mtime) FROM chunks GROUP BY file").fetchall()}
    conn.close()
    result = []
    for p in list_md_files():
        content = p.read_text(encoding="utf-8", errors="replace")
        meta = parse_frontmatter(content)
        disk_mtime = p.stat().st_mtime
        db_mtime   = mtimes_db.get(p.name, 0)
        result.append({
            "name": p.name,
            "type": file_type(p.name),
            "chunks": chunk_counts.get(p.name, 0),
            "size_bytes": p.stat().st_size,
            "mtime": disk_mtime,
            "mtime_str": datetime.fromtimestamp(disk_mtime).strftime("%Y-%m-%d %H:%M"),
            "stale": disk_mtime > db_mtime + 1,
            "description": meta.get("description", ""),
        })
    return result

@app.get("/api/files/{name}")
def api_file_content(name: str):
    if ".." in name or "/" in name or "\\" in name or not name.endswith(".md"):
        raise HTTPException(400, "Invalid filename")
    path = KB_DIR / name
    if not path.exists():
        raise HTTPException(404, "File not found")
    content = path.read_text(encoding="utf-8", errors="replace")
    conn = get_db()
    chunks = [{"id": r[0], "section": r[1], "content": r[2]}
              for r in conn.execute(
                  "SELECT id, section, content FROM chunks WHERE file=? ORDER BY id", (name,)).fetchall()]
    conn.close()
    return {"name": name, "content": content, "chunks": chunks}

@app.get("/api/chunks")
def api_chunks(page: int = 1, per_page: int = 50, q: str = "", file: str = ""):
    conn = get_db()
    ensure_tables(conn)
    where, params = [], []
    if q:
        where.append("content LIKE ?"); params.append(f"%{q}%")
    if file:
        where.append("file = ?"); params.append(file)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    total  = conn.execute(f"SELECT COUNT(*) FROM chunks {clause}", params).fetchone()[0]
    rows   = conn.execute(
        f"SELECT id, file, section, SUBSTR(content,1,200) as preview, mtime "
        f"FROM chunks {clause} ORDER BY file, id LIMIT ? OFFSET ?",
        params + [per_page, (page - 1) * per_page],
    ).fetchall()
    conn.close()
    return {
        "total": total, "page": page, "per_page": per_page,
        "rows": [{"id": r[0], "file": r[1], "section": r[2],
                  "preview": r[3], "mtime": datetime.fromtimestamp(r[4]).strftime("%Y-%m-%d %H:%M")} for r in rows],
    }

@app.get("/api/search-history")
def api_search_history(page: int = 1, per_page: int = 30):
    conn = get_db()
    ensure_tables(conn)
    total = conn.execute("SELECT COUNT(*) FROM search_stats").fetchone()[0]
    rows  = conn.execute(
        "SELECT id, ts, source, query, top_k, chunks_ret, chars_ret, chars_full, chars_saved "
        "FROM search_stats ORDER BY id DESC LIMIT ? OFFSET ?",
        [per_page, (page - 1) * per_page],
    ).fetchall()
    conn.close()
    return {
        "total": total, "page": page, "per_page": per_page,
        "rows": [{"id": r[0], "ts": r[1][:19], "source": r[2], "query": r[3],
                  "top_k": r[4], "chunks_ret": r[5],
                  "tok_ret":   (r[6] or 0) // 4,
                  "tok_saved": (r[8] or 0) // 4} for r in rows],
    }

@app.get("/api/graph")
def api_graph():
    conn = get_db()
    ensure_tables(conn)
    # One node per unique (file, section) — sections are the unit of retrieval
    rows = conn.execute("""
        SELECT file, section, COUNT(*) as cnt, MIN(id) as first_id
        FROM chunks
        GROUP BY file, section
        ORDER BY file, first_id
    """).fetchall()
    conn.close()

    nodes = []
    file_order: dict[str, list[str]] = {}  # file -> [node_id in order]
    for r in rows:
        nid = f"{r[0]}|{r[1]}"
        # Abbreviate label: strip part markers [1],[2]…, max 26 chars
        label = re.sub(r'\s*\[\d+\]$', '', r[1])
        label = label[:26] + ('…' if len(label) > 26 else '')
        nodes.append({
            "id": nid,
            "file": r[0],
            "section": r[1],
            "label": label,
            "type": file_type(r[0]),
            "sub_chunks": int(r[2]),
            "first_id": int(r[3]),
        })
        file_order.setdefault(r[0], []).append(nid)

    # Edges: sequential within each file (chain) + backbone first→last for closure
    edges = []
    for sec_ids in file_order.values():
        for i in range(len(sec_ids) - 1):
            edges.append({"source": sec_ids[i], "target": sec_ids[i + 1], "type": "seq"})

    return {"nodes": nodes, "edges": edges, "file_order": file_order}

@app.get("/api/stats")
def api_stats():
    conn = get_db()
    ensure_tables(conn)
    total   = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    files   = conn.execute("SELECT file, COUNT(*), MAX(mtime) FROM chunks GROUP BY file ORDER BY COUNT(*) DESC").fetchall()
    last_ts = max((r[2] for r in files), default=0)
    searches = conn.execute("SELECT COUNT(*) FROM search_stats").fetchone()[0]
    conn.close()
    return {
        "total_chunks": total,
        "total_files":  len(files),
        "last_indexed": datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d %H:%M") if last_ts else "—",
        "searches": searches,
        "files": [{"name": r[0], "chunks": r[1],
                   "mtime": datetime.fromtimestamp(r[2]).strftime("%Y-%m-%d %H:%M"),
                   "type": file_type(r[0])} for r in files],
    }

@app.get("/api/savings")
def api_savings():
    conn = get_db()
    ensure_tables(conn)
    agg = conn.execute("""
        SELECT COUNT(*), SUM(chunks_ret), SUM(chars_ret), SUM(chars_full), SUM(chars_saved),
               AVG(chunks_ret), AVG(files_hit), MIN(ts), MAX(ts)
        FROM search_stats
    """).fetchone()
    by_source = conn.execute("""
        SELECT source, COUNT(*), SUM(chars_ret), SUM(chars_full), SUM(chars_saved)
        FROM search_stats GROUP BY source ORDER BY COUNT(*) DESC
    """).fetchall()
    conn.close()
    if not agg[0]:
        return {"empty": True}
    searches, _, chars_ret, chars_full, chars_saved, avg_chunks, avg_files, first_ts, last_ts = agg
    chars_ret   = chars_ret   or 0
    chars_full  = chars_full  or 0
    chars_saved = chars_saved or 0
    pct = chars_saved / chars_full * 100 if chars_full else 0
    return {
        "empty": False, "searches": searches,
        "tok_ret":   chars_ret   // 4,
        "tok_full":  chars_full  // 4,
        "tok_saved": chars_saved // 4,
        "pct": round(pct, 1),
        "avg_chunks": round(avg_chunks or 0, 1),
        "avg_files":  round(avg_files  or 0, 1),
        "first_ts": (first_ts or "")[:10],
        "last_ts":  (last_ts  or "")[:10],
        "by_source": [{"source": r[0], "count": r[1],
                       "tok_saved": (r[4] or 0) // 4,
                       "tok_full":  (r[3] or 0) // 4,
                       "pct": round((r[4] or 0) / (r[3] or 1) * 100, 0)} for r in by_source],
    }

class SearchRequest(BaseModel):
    query: str
    top_k: int = 5
    hybrid: bool = True
    alpha: float = 0.6  # peso semantic (0=solo BM25, 1=solo cosine)

@app.post("/api/search")
def api_search(req: SearchRequest):
    global _emb_matrix, _emb_meta, _id_to_idx
    if _emb_matrix is None:
        load_emb_cache()
    if _emb_matrix is None or _emb_matrix.shape[0] == 0:
        return []
    model = get_model()
    q_emb  = model.embed_query(req.query)
    norms  = np.linalg.norm(_emb_matrix, axis=1)
    q_norm = float(np.linalg.norm(q_emb))
    cosine = (_emb_matrix @ q_emb) / (norms * q_norm + 1e-9)
    top_k  = min(req.top_k, 10)

    if req.hybrid and _id_to_idx:
        alpha = max(0.0, min(1.0, req.alpha))
        bm25_arr = np.zeros(len(_emb_meta), dtype=np.float32)
        try:
            conn = get_db()
            # Escape FTS5 special chars, wrap each token in quotes
            # Solo termini specifici (>3 chars, non numeri puri) — riduce rumore IDF
            tokens = [t for t in req.query.replace('"','').replace("'","").lower().split()
                      if len(t) > 3 and not t.isdigit()]
            fts_q  = ' OR '.join(f'"{t}"' for t in tokens) if tokens else req.query
            rows   = conn.execute(
                "SELECT rowid, bm25(chunks_fts) FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT 600",
                (fts_q,)
            ).fetchall()
            conn.close()
            if rows:
                raw = {r[0]: -float(r[1]) for r in rows}  # bm25 è negativo, inverti
                maxv = max(raw.values()) or 1.0
                for rowid, score in raw.items():
                    idx = _id_to_idx.get(rowid)
                    if idx is not None:
                        bm25_arr[idx] = score / maxv
        except Exception:
            alpha = 1.0  # fallback puro cosine
        final = alpha * cosine + (1.0 - alpha) * bm25_arr
    else:
        final = cosine

    top_idx = np.argsort(final)[::-1][:top_k]
    return [{"file":    _emb_meta[i]["file"],
             "section": _emb_meta[i]["section"],
             "content": _emb_meta[i]["content"],
             "score":   round(float(final[i]), 4),
             "cosine":  round(float(cosine[i]), 4)}
            for i in top_idx]

class ReindexRequest(BaseModel):
    force: bool = False
    stale_only: bool = False

@app.post("/api/reindex")
def api_reindex(req: ReindexRequest):
    global _emb_matrix, _emb_meta
    get_model()
    conn = get_db()
    ensure_tables(conn)
    md_files = list_md_files()
    updated = total_chunks = 0
    for p in md_files:
        mtime = p.stat().st_mtime
        row = conn.execute("SELECT mtime FROM chunks WHERE file=? LIMIT 1", (p.name,)).fetchone()
        needs = req.force or row is None or row[0] < mtime
        if not req.stale_only or (req.stale_only and (row is None or row[0] < mtime)):
            if needs:
                n = index_file(conn, p)
                total_chunks += n; updated += 1
    existing = {p.name for p in md_files}
    indexed  = {r[0] for r in conn.execute("SELECT DISTINCT file FROM chunks").fetchall()}
    for orphan in indexed - existing:
        conn.execute("DELETE FROM chunks WHERE file=?", (orphan,))
    conn.commit()
    export_chunks_json(conn)
    rebuild_fts(conn)
    conn.close()
    _emb_matrix = None; _emb_meta = None; _id_to_idx = None
    return {"updated": updated, "total_chunks": total_chunks}

class InjectRequest(BaseModel):
    filename: str
    content: str
    reindex: bool = True

@app.post("/api/inject")
def api_inject(req: InjectRequest):
    global _emb_matrix, _emb_meta
    name = req.filename if req.filename.endswith(".md") else req.filename + ".md"
    if ".." in name or "/" in name or "\\" in name:
        raise HTTPException(400, "Invalid filename")
    path = KB_DIR / name
    path.write_text(req.content, encoding="utf-8")
    chunks = 0
    if req.reindex:
        get_model()
        conn = get_db()
        ensure_tables(conn)
        chunks = index_file(conn, path)
        export_chunks_json(conn)
        conn.close()
        _emb_matrix = None; _emb_meta = None
    return {"ok": True, "filename": name, "chunks": chunks}

@app.get("/api/graph-similarity")
def api_graph_similarity(threshold: float = 0.75, top_per_node: int = 3):
    """Return cross-file semantic edges above cosine similarity threshold."""
    conn = get_db()
    # One embedding per section node (first chunk of each section)
    rows = conn.execute("""
        SELECT c.file, c.section, c.embedding
        FROM chunks c
        INNER JOIN (
            SELECT file, section, MIN(id) as first_id
            FROM chunks GROUP BY file, section
        ) g ON c.id = g.first_id
        ORDER BY c.file, c.id
    """).fetchall()
    conn.close()
    if not rows:
        return {"edges": [], "count": 0}
    node_ids = [f"{r[0]}|{r[1]}" for r in rows]
    files    = [r[0] for r in rows]
    matrix   = np.stack([np.frombuffer(bytes(r[2]), dtype=np.float32) for r in rows])
    norms    = np.linalg.norm(matrix, axis=1, keepdims=True)
    mat_norm = matrix / (norms + 1e-9)
    sim_mat  = mat_norm @ mat_norm.T
    N = len(node_ids)
    edges, seen = [], set()
    for i in range(N):
        col = sim_mat[i].copy()
        col[i] = 0.0   # escludi solo auto-similarità
        top_js = np.argsort(col)[::-1][:top_per_node]
        for j in top_js:
            s = float(col[j])
            if s < threshold:
                break
            key = (min(i, j), max(i, j))
            if key not in seen:
                seen.add(key)
                edges.append({"source": node_ids[i], "target": node_ids[j],
                               "type": "sim", "score": round(s, 3)})
    return {"edges": edges, "count": len(edges)}

@app.get("/api/graph-sna")
def api_graph_sna(threshold: float = 0.75):
    """Social Network Analysis metrics on the knowledge graph."""
    conn = get_db()
    ensure_tables(conn)

    # ── Build node list (one per unique section) ─────────────────
    seq_rows = conn.execute("""
        SELECT file, section, MIN(id) as first_id
        FROM chunks GROUP BY file, section ORDER BY file, MIN(id)
    """).fetchall()
    conn.close()

    if not seq_rows:
        return {"graph": {}, "top_degree": [], "top_pagerank": [],
                "top_betweenness": [], "top_clustering": []}

    nodes = [{"id": f"{r[0]}|{r[1]}", "file": r[0], "section": r[1]} for r in seq_rows]
    node_idx = {n["id"]: i for i, n in enumerate(nodes)}
    N = len(nodes)

    # ── Sequential edges (within-file chain) ─────────────────────
    file_order: dict[str, list[str]] = {}
    for n in nodes:
        file_order.setdefault(n["file"], []).append(n["id"])

    adj: list[set] = [set() for _ in range(N)]
    for sec_ids in file_order.values():
        for k in range(len(sec_ids) - 1):
            a, b = node_idx[sec_ids[k]], node_idx[sec_ids[k + 1]]
            adj[a].add(b); adj[b].add(a)

    # ── Semantic cross-file edges ─────────────────────────────────
    conn = get_db()
    emb_rows = conn.execute("""
        SELECT c.file, c.section, c.embedding
        FROM chunks c
        INNER JOIN (
            SELECT file, section, MIN(id) as first_id
            FROM chunks GROUP BY file, section
        ) g ON c.id = g.first_id
        ORDER BY c.file, c.id
    """).fetchall()
    conn.close()

    if emb_rows:
        nids_e   = [f"{r[0]}|{r[1]}" for r in emb_rows]
        files_e  = [r[0] for r in emb_rows]
        matrix   = np.stack([np.frombuffer(bytes(r[2]), dtype=np.float32) for r in emb_rows])
        norms    = np.linalg.norm(matrix, axis=1, keepdims=True)
        mat_norm = matrix / (norms + 1e-9)
        sim_mat  = mat_norm @ mat_norm.T
        NE = len(nids_e)
        for i in range(NE):
            col = sim_mat[i].copy()
            col[i] = 0.0
            for j in range(NE):
                if files_e[j] == files_e[i]:
                    col[j] = 0.0
            top_js = np.argsort(col)[::-1][:3]
            for j in top_js:
                s = float(col[j])
                if s < threshold:
                    break
                if nids_e[i] in node_idx and nids_e[j] in node_idx:
                    a, b = node_idx[nids_e[i]], node_idx[nids_e[j]]
                    adj[a].add(b); adj[b].add(a)

    # ── Degree centrality ─────────────────────────────────────────
    degree = [len(adj[i]) for i in range(N)]

    # ── PageRank (power iteration, 60 iterations) ─────────────────
    pr = np.ones(N, dtype=np.float64) / N
    damping = 0.85
    out_degree = np.array([max(len(adj[i]), 1) for i in range(N)], dtype=np.float64)
    for _ in range(60):
        new_pr = np.ones(N, dtype=np.float64) * (1 - damping) / N
        for i in range(N):
            if adj[i]:
                contrib = pr[i] * damping / out_degree[i]
                for j in adj[i]:
                    new_pr[j] += contrib
        pr = new_pr
    pr = pr / (pr.sum() + 1e-12)

    # ── Betweenness centrality (Brandes BFS) ──────────────────────
    betweenness = np.zeros(N, dtype=np.float64)
    from collections import deque
    for s in range(N):
        stack: list[int] = []
        pred:  list[list[int]] = [[] for _ in range(N)]
        sigma = np.zeros(N, dtype=np.float64); sigma[s] = 1.0
        dist  = np.full(N, -1, dtype=np.int32); dist[s] = 0
        q: deque[int] = deque([s])
        while q:
            v = q.popleft()
            stack.append(v)
            for w in adj[v]:
                if dist[w] < 0:
                    q.append(w); dist[w] = dist[v] + 1
                if dist[w] == dist[v] + 1:
                    sigma[w] += sigma[v]
                    pred[w].append(v)
        delta = np.zeros(N, dtype=np.float64)
        while stack:
            w = stack.pop()
            for v in pred[w]:
                if sigma[w] > 0:
                    delta[v] += (sigma[v] / sigma[w]) * (1.0 + delta[w])
            if w != s:
                betweenness[w] += delta[w]
    denom = (N - 1) * (N - 2) / 2.0
    if denom > 0:
        betweenness /= denom

    # ── Clustering coefficient ────────────────────────────────────
    clustering = []
    for i in range(N):
        nb = list(adj[i])
        k = len(nb)
        if k < 2:
            clustering.append(0.0)
            continue
        nb_set = adj[i]
        tri = sum(1 for a in range(k) for b in range(a + 1, k) if nb[b] in adj[nb[a]])
        clustering.append(2 * tri / (k * (k - 1)))

    # ── Graph-level stats ─────────────────────────────────────────
    total_edges = sum(len(a) for a in adj) // 2
    max_edges   = N * (N - 1) // 2
    density     = total_edges / max_edges if max_edges > 0 else 0
    avg_deg     = sum(degree) / N if N > 0 else 0

    # Connected components
    visited = [False] * N
    components = 0
    for start in range(N):
        if not visited[start]:
            components += 1
            stack2: list[int] = [start]
            while stack2:
                v = stack2.pop()
                if not visited[v]:
                    visited[v] = True
                    stack2.extend(adj[v])

    def top10(scores, reverse=True):
        ranked = sorted(range(N), key=lambda i: scores[i], reverse=reverse)[:10]
        return [{
            "id":      nodes[i]["id"],
            "file":    nodes[i]["file"].replace(".md", ""),
            "section": nodes[i]["section"],
            "score":   round(float(scores[i]), 6),
        } for i in ranked]

    def norm_dict(scores):
        """All node scores normalized 0-1, for frontend coloring."""
        maxv = max(scores) if max(scores) > 0 else 1.0
        return {nodes[i]["id"]: round(float(scores[i]) / maxv, 5) for i in range(N)}

    return {
        "graph": {
            "nodes": N, "edges": total_edges,
            "density": round(density, 6),
            "avg_degree": round(avg_deg, 2),
            "components": components,
            "threshold": threshold,
        },
        "top_degree":      top10(degree),
        "top_pagerank":    top10(pr),
        "top_betweenness": top10(betweenness),
        "top_clustering":  top10(clustering),
        "scores": {
            "degree":      norm_dict(degree),
            "pagerank":    norm_dict(list(pr)),
            "betweenness": norm_dict(list(betweenness)),
            "clustering":  norm_dict(clustering),
        },
    }

@app.get("/api/graph-clusters")
def api_graph_clusters(threshold: float = 0.70, top_per_node: int = 3):
    """Community detection via label propagation on the similarity graph."""
    import random as _random
    conn = get_db()
    rows = conn.execute("""
        SELECT c.file, c.section, c.embedding
        FROM chunks c
        INNER JOIN (
            SELECT file, section, MIN(id) as first_id
            FROM chunks GROUP BY file, section
        ) g ON c.id = g.first_id
        ORDER BY c.file, c.id
    """).fetchall()
    conn.close()
    if not rows:
        return {"node_clusters": {}, "medoids": {}, "stats": [], "n_clusters": 0}

    node_ids = [f"{r[0]}|{r[1]}" for r in rows]
    files    = [r[0] for r in rows]
    sections = [r[1] for r in rows]
    N = len(node_ids)

    matrix   = np.stack([np.frombuffer(bytes(r[2]), dtype=np.float32) for r in rows])
    norms    = np.linalg.norm(matrix, axis=1, keepdims=True)
    mat_norm = matrix / (norms + 1e-9)
    sim_mat  = mat_norm @ mat_norm.T

    # Build weighted adjacency list
    adj: list[list[tuple[int, float]]] = [[] for _ in range(N)]
    seen_pairs: set[tuple[int,int]] = set()
    for i in range(N):
        col = sim_mat[i].copy(); col[i] = 0.0
        top_js = np.argsort(col)[::-1][:top_per_node]
        for j in top_js:
            s = float(col[j])
            if s >= threshold:
                key = (min(i,j), max(i,j))
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    adj[i].append((j, s))
                    adj[j].append((i, s))

    # Label Propagation
    labels = list(range(N))
    for _ in range(40):
        order = list(range(N)); _random.shuffle(order)
        changed = False
        for i in order:
            if not adj[i]: continue
            lw: dict[int,float] = {}
            for j, w in adj[i]:
                l = labels[j]; lw[l] = lw.get(l,0) + w
            best = max(lw, key=lw.get)
            if best != labels[i]:
                labels[i] = best; changed = True
        if not changed: break

    unique = sorted(set(labels))
    lmap   = {l: i for i, l in enumerate(unique)}
    cids   = [lmap[l] for l in labels]

    clusters: dict[int, list[int]] = {}
    for i, c in enumerate(cids): clusters.setdefault(c, []).append(i)

    # Medoid: node with highest avg cosine sim to cluster members
    medoids: dict[int,int] = {}
    for c_id, members in clusters.items():
        if len(members) == 1: medoids[c_id] = members[0]; continue
        embs = mat_norm[members]
        avg_sim = (embs @ embs.T).mean(axis=1)
        medoids[c_id] = members[int(np.argmax(avg_sim))]

    # Stats
    import re as _re
    stats = []
    for c_id, members in sorted(clusters.items(), key=lambda x: -len(x[1])):
        fc: dict[str,int] = {}
        for i in members:
            f = files[i].replace('.md','').replace('schema_','').replace('reference_','').replace('project_','').replace('_',' ')
            fc[f] = fc.get(f,0) + 1
        dominant = max(fc, key=fc.get)
        med_section = _re.sub(r'\s*\[\d+\]$','', sections[medoids[c_id]]).strip()
        stats.append({"id": c_id, "size": len(members),
                      "medoid": node_ids[medoids[c_id]],
                      "medoid_section": med_section[:40],
                      "dominant": dominant})

    return {
        "node_clusters": {node_ids[i]: cids[i] for i in range(N)},
        "medoids":       {str(c_id): node_ids[idx] for c_id, idx in medoids.items()},
        "stats":         stats,
        "n_clusters":    len(clusters),
    }

@app.get("/api/kbs")
def api_kbs():
    return _discover_kbs()

class SwitchKbRequest(BaseModel):
    path: str

@app.post("/api/switch-kb")
def api_switch_kb(req: SwitchKbRequest):
    global _emb_matrix, _emb_meta, _id_to_idx
    new_dir = Path(req.path).expanduser().resolve()
    if not new_dir.is_dir():
        raise HTTPException(400, f"Directory non trovata: {new_dir}")
    _set_kb(new_dir)
    # Ensure tables and FTS exist, auto-reindex if DB is empty
    conn = get_db()
    ensure_tables(conn)
    chunks   = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    fts_rows = conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
    conn.close()
    reindexed = False
    if chunks == 0:
        md_files = list_md_files()
        if md_files:
            get_model()
            conn = get_db()
            for p in md_files:
                index_file(conn, p)
            rebuild_fts(conn)
            conn.close()
            reindexed = True
    elif fts_rows == 0:
        conn = get_db()
        rebuild_fts(conn)
        conn.close()
    return {"ok": True, "kb": new_dir.name, "path": str(new_dir), "reindexed": reindexed}

if __name__ == "__main__":
    print("CRAiG — avvio su http://127.0.0.1:7272")
    uvicorn.run("app:app", host="127.0.0.1", port=7272, reload=False, log_level="info")
