"""CRAiG — Claude Code sessions: browse, search and chat.

* Session index and keyword search come from the optional ``claude-search`` package
  (``pip install claude-search``), the same engine as the ``claude-search`` CLI.
* Live chat runs Claude Code through the Claude Agent SDK (``pip install claude-agent-sdk``)
  with ``resume=<session id>``: same session file, same settings, plugins, hooks and
  permission rules as the terminal. Tool calls that would prompt in the terminal are
  forwarded to the browser for approval.

All Agent SDK clients live on one background thread with its own event loop, so the
web server's loop (or ``uvicorn --reload`` on Windows, which uses a selector loop
that cannot spawn subprocesses) never matters.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

router = APIRouter()

SID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")
MAX_TOOL_RESULT_CHARS = 6000
MAX_EVENTS_PER_CHAT = 3000
TRANSCRIPT_MAX_EVENTS = 600


# ── local-only guard ───────────────────────────────────────────────────────────
# These endpoints drive a coding agent on this machine. Browsers do not apply CORS to
# WebSockets, and DNS rebinding can make any site look "same origin", so every request
# must come to a loopback Host from a loopback Origin.

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


def _host_only(value: str) -> str:
    value = (value or "").strip().lower()
    if value.startswith("["):
        return value.split("]")[0] + "]"
    return value.split(":")[0]


def is_local_request(headers) -> bool:
    if _host_only(headers.get("host", "")) not in _LOOPBACK_HOSTS:
        return False
    origin = headers.get("origin")
    if origin:
        m = re.match(r"^https?://([^/]+)", origin.strip().lower())
        if not m or _host_only(m.group(1)) not in _LOOPBACK_HOSTS:
            return False
    return True


def _require_local(request: Request):
    if not is_local_request(request.headers):
        raise HTTPException(403, "CRAiG sessions API is only available from localhost")


# ── session index (claude-search) ─────────────────────────────────────────────

_index_lock = threading.Lock()
_index: dict[bool, tuple[float, list]] = {}
INDEX_TTL = 20.0


def _claude_search():
    try:
        import claude_search  # noqa: F401
        from claude_search import load_sessions, search_sessions, get_claude_dir
        return load_sessions, search_sessions, get_claude_dir
    except Exception as e:  # pragma: no cover - optional dependency
        raise HTTPException(
            501, f"claude-search not available ({e}). Install it with: pip install claude-search")


def _sessions(all_mode: bool, refresh: bool = False) -> list:
    load_sessions, _, _ = _claude_search()
    with _index_lock:
        hit = _index.get(all_mode)
        if hit and not refresh and time.time() - hit[0] < INDEX_TTL:
            return hit[1]
        sessions = load_sessions(all_mode=all_mode)
        _index[all_mode] = (time.time(), sessions)
        return sessions


def _session_row(s, pct: Optional[int] = None) -> dict:
    return {
        "id": s.session_id,
        "name": s.name or "",
        "cwd": s.cwd or "",
        "first_msg": (s.first_msg or "")[:300],
        "created": s.created or "",
        "updated": s.updated or "",
        "score": pct,
        "live": s.session_id in chats.by_sid,
    }


@router.get("/api/sessions")
def api_sessions(request: Request, q: str = "", all: bool = False, sort: str = "",
                 limit: int = 200, refresh: bool = False):
    _require_local(request)
    _, search_sessions, _ = _claude_search()
    sessions = _sessions(all, refresh)
    method = ""
    if q.strip():
        ranked, method = search_sessions(q, sessions, limit=max(1, min(limit, 500)))
        rows = [_session_row(s, pct) for pct, s in ranked]
        sort = sort or "score"
    else:
        rows = [_session_row(s) for s in sessions]
        sort = sort if sort in ("date", "name") else "date"
    if sort == "date":
        rows.sort(key=lambda r: r["updated"], reverse=True)
    elif sort == "name":
        rows.sort(key=lambda r: (not r["name"], r["name"].lower(), r["updated"]))
    return {"total": len(sessions), "method": method, "sort": sort, "rows": rows[:max(1, min(limit, 2000))]}


def _find_session_file(sid: str) -> Path:
    if not SID_RE.match(sid):
        raise HTTPException(400, "invalid session id")
    _, _, get_claude_dir = _claude_search()
    root = get_claude_dir()
    for p in root.glob(f"*/{sid}.jsonl"):
        return p
    raise HTTPException(404, "session not found")


# ── transcript (read-only view of the .jsonl) ─────────────────────────────────

def _clip(text: str, n: int = MAX_TOOL_RESULT_CHARS) -> str:
    text = text or ""
    return text if len(text) <= n else text[:n] + f"\n… [{len(text) - n} more characters]"


def _tool_result_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                if c.get("type") == "text":
                    parts.append(c.get("text", ""))
                elif c.get("type") == "image":
                    parts.append("[image]")
                else:
                    parts.append(json.dumps(c, ensure_ascii=False)[:500])
            else:
                parts.append(str(c))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def _user_text(content) -> str:
    try:
        from claude_search._extract import content_to_text
        return content_to_text(content)
    except Exception:
        if isinstance(content, str):
            return content
        return "\n".join(c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text")


def transcript_events(path: Path) -> list[dict]:
    """Turn a session .jsonl into the same event shapes the live chat emits."""
    events: list[dict] = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = obj.get("type")
            ts = obj.get("timestamp", "")
            if obj.get("isSidechain"):
                continue
            if t == "summary" and obj.get("summary"):
                events.append({"kind": "system", "subtype": "summary", "text": obj["summary"], "ts": ts})
                continue
            if obj.get("isCompactSummary"):
                events.append({"kind": "system", "subtype": "compact", "text": "Conversation compacted", "ts": ts})
                continue
            msg = obj.get("message") or {}
            content = msg.get("content")
            if t == "user":
                if obj.get("isMeta"):
                    continue
                if isinstance(content, list):
                    for c in content:
                        if isinstance(c, dict) and c.get("type") == "tool_result":
                            events.append({"kind": "tool_result", "tool_use_id": c.get("tool_use_id"),
                                           "is_error": bool(c.get("is_error")),
                                           "content": _clip(_tool_result_text(c.get("content"))), "ts": ts})
                text = _user_text(content)
                if text:
                    events.append({"kind": "user", "text": text, "ts": ts})
            elif t == "assistant" and isinstance(content, list):
                for c in content:
                    if not isinstance(c, dict):
                        continue
                    ct = c.get("type")
                    if ct == "text" and c.get("text", "").strip():
                        events.append({"kind": "assistant_text", "text": c["text"], "ts": ts})
                    elif ct == "thinking" and c.get("thinking", "").strip():
                        events.append({"kind": "thinking", "text": c["thinking"], "ts": ts})
                    elif ct == "tool_use":
                        events.append({"kind": "tool_use", "id": c.get("id"), "name": c.get("name"),
                                       "input": c.get("input"), "ts": ts})
    return events


def _epoch(ts: str) -> float:
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except Exception:
        return 0.0


@router.get("/api/sessions/{sid}/transcript")
def api_transcript(request: Request, sid: str, limit: int = TRANSCRIPT_MAX_EVENTS, before: float = 0):
    """``before`` (epoch seconds): only events written before that moment, e.g. when a live chat was opened."""
    _require_local(request)
    path = _find_session_file(sid)
    events = transcript_events(path)
    if before:
        events = [e for e in events if _epoch(e.get("ts", "")) < before]
    limit = max(50, min(limit, 20000))
    return {"id": sid, "total": len(events), "truncated": len(events) > limit, "events": events[-limit:]}


# ── agent loop thread ─────────────────────────────────────────────────────────

class _AgentLoop:
    def __init__(self):
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._ready = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _run(self):
        if sys.platform == "win32":
            self.loop = asyncio.ProactorEventLoop()  # subprocess support on Windows
        else:
            self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self._ready.set()
        self.loop.run_forever()

    def ensure(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="craig-agent-loop", daemon=True)
            self._thread.start()
            self._ready.wait(10)

    def submit(self, coro) -> concurrent.futures.Future:
        self.ensure()
        return asyncio.run_coroutine_threadsafe(coro, self.loop)


agent_loop = _AgentLoop()


# ── event hub (fan-out to browser sockets living on the web server loop) ──────

class Hub:
    """Thread-safe fan-out of JSON events to asyncio queues owned by websocket handlers."""

    def __init__(self):
        self._subs: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._lock = threading.Lock()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=5000)
        with self._lock:
            self._subs.add((asyncio.get_running_loop(), q))
        return q

    def unsubscribe(self, q: asyncio.Queue):
        with self._lock:
            self._subs = {s for s in self._subs if s[1] is not q}

    def publish(self, event: dict):
        with self._lock:
            subs = list(self._subs)
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, event)
            except Exception:
                pass


global_hub = Hub()   # chat state changes, team-bus notifications


def _jsonable(x):
    if is_dataclass(x):
        return {k: _jsonable(v) for k, v in asdict(x).items()}
    if isinstance(x, dict):
        return {k: _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    if isinstance(x, (str, int, float, bool)) or x is None:
        return x
    return str(x)


# ── live chat ─────────────────────────────────────────────────────────────────

def _claude_cli() -> Optional[str]:
    return os.environ.get("CRAIG_CLAUDE_CLI") or shutil.which("claude")


class ChatSession:
    def __init__(self, key: str, cwd: str, resume: Optional[str], permission_mode: Optional[str], model: Optional[str]):
        self.key = key
        self.cwd = cwd
        self.resume = resume
        self.session_id: Optional[str] = resume
        self.permission_mode = permission_mode
        self.model = model
        self.state = "starting"          # starting | idle | running | error | closed
        self.error: Optional[str] = None
        self.hub = Hub()
        self.events: list[dict] = []
        self.seq = 0
        self.pending: dict[str, asyncio.Future] = {}
        self.pending_info: dict[str, dict] = {}
        self.client = None
        self.reader: Optional[asyncio.Task] = None
        self.opened_at = time.time()
        self.last_activity = time.time()
        self.cost_usd = 0.0
        self.title = ""

    # -- events --
    def emit(self, ev: dict, store: bool = True):
        self.seq += 1
        ev = {"seq": self.seq, "ts": ev.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%S"), **ev}
        if store:
            self.events.append(ev)
            if len(self.events) > MAX_EVENTS_PER_CHAT:
                del self.events[: len(self.events) - MAX_EVENTS_PER_CHAT]
        self.hub.publish(ev)
        self.last_activity = time.time()

    def summary(self) -> dict:
        return {
            "key": self.key, "session_id": self.session_id, "cwd": self.cwd, "state": self.state,
            "error": self.error, "pending": len(self.pending), "title": self.title,
            "permission_mode": self.permission_mode, "cost_usd": round(self.cost_usd, 4),
            "opened_at": self.opened_at, "last_activity": self.last_activity,
        }

    def set_state(self, state: str, error: Optional[str] = None):
        self.state = state
        self.error = error
        self.emit({"kind": "state", "state": state, "error": error, "pending": len(self.pending)}, store=False)
        global_hub.publish({"kind": "chat_state", **self.summary()})

    # -- permission bridge --
    async def can_use_tool(self, tool_name: str, tool_input: dict, ctx) -> Any:
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
        rid = uuid.uuid4().hex[:12]
        fut = asyncio.get_running_loop().create_future()
        info = {
            "kind": "permission", "id": rid, "tool": tool_name, "input": _jsonable(tool_input),
            "title": getattr(ctx, "title", None), "description": getattr(ctx, "description", None),
            "display_name": getattr(ctx, "display_name", None),
            "decision_reason": getattr(ctx, "decision_reason", None),
            "blocked_path": getattr(ctx, "blocked_path", None),
            "can_always": bool(getattr(ctx, "suggestions", None)),
            "tool_use_id": getattr(ctx, "tool_use_id", None),
        }
        self.pending[rid] = fut
        self.pending_info[rid] = info
        self.emit(info)
        global_hub.publish({"kind": "chat_state", **self.summary()})
        try:
            ans = await fut
        finally:
            self.pending.pop(rid, None)
            self.pending_info.pop(rid, None)
        self.emit({"kind": "permission_done", "id": rid, "allow": bool(ans.get("allow"))})
        global_hub.publish({"kind": "chat_state", **self.summary()})
        if ans.get("allow"):
            updated = tool_input
            if tool_name == "AskUserQuestion" and isinstance(ans.get("answers"), dict):
                updated = {**tool_input, "answers": ans["answers"]}
            perms = list(getattr(ctx, "suggestions", None) or []) if ans.get("always") else None
            return PermissionResultAllow(updated_input=updated, updated_permissions=perms)
        return PermissionResultDeny(message=ans.get("message") or "The user denied this action from the web UI.",
                                    interrupt=bool(ans.get("interrupt")))

    def answer_permission(self, rid: str, answer: dict):
        fut = self.pending.get(rid)
        if fut and not fut.done():
            fut.get_loop().call_soon_threadsafe(lambda: fut.done() or fut.set_result(answer))

    # -- lifecycle (run on the agent loop) --
    async def start(self):
        try:
            from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
        except Exception as e:
            self.set_state("error", f"claude-agent-sdk not available ({e}). pip install claude-agent-sdk")
            return
        env = {k: "" for k in ("CLAUDECODE", "CLAUDE_PID")}  # never look like a nested session
        opts = dict(
            cwd=self.cwd,
            resume=self.resume,
            setting_sources=["user", "project", "local"],
            include_partial_messages=True,
            can_use_tool=self.can_use_tool,
            env=env,
            stderr=lambda line: self.emit({"kind": "stderr", "text": line[:2000]}, store=False),
        )
        cli = _claude_cli()
        if cli:
            opts["cli_path"] = cli
        if self.permission_mode:
            opts["permission_mode"] = self.permission_mode
        if self.model:
            opts["model"] = self.model
        try:
            self.client = ClaudeSDKClient(options=ClaudeAgentOptions(**opts))
            await self.client.connect()
        except Exception as e:
            self.set_state("error", f"Could not start Claude Code: {e}")
            return
        self.reader = asyncio.create_task(self._read())
        self.set_state("idle")

    async def _read(self):
        from claude_agent_sdk import (AssistantMessage, ResultMessage, SystemMessage, UserMessage,
                                      TextBlock, ThinkingBlock, ToolUseBlock, ToolResultBlock)
        try:
            from claude_agent_sdk import StreamEvent
        except Exception:  # pragma: no cover
            StreamEvent = ()
        try:
            async for msg in self.client.receive_messages():
                parent = getattr(msg, "parent_tool_use_id", None)
                if StreamEvent and isinstance(msg, StreamEvent):
                    ev = msg.event or {}
                    if ev.get("type") == "content_block_delta":
                        d = ev.get("delta") or {}
                        if d.get("type") == "text_delta":
                            self.emit({"kind": "delta", "text": d.get("text", ""), "parent": parent}, store=False)
                    elif ev.get("type") == "message_start" and not parent:
                        self.emit({"kind": "delta_reset"}, store=False)
                elif isinstance(msg, AssistantMessage):
                    for b in msg.content:
                        if isinstance(b, TextBlock) and b.text.strip():
                            self.emit({"kind": "assistant_text", "text": b.text, "parent": parent})
                        elif isinstance(b, ThinkingBlock) and getattr(b, "thinking", "").strip():
                            self.emit({"kind": "thinking", "text": b.thinking, "parent": parent})
                        elif isinstance(b, ToolUseBlock):
                            self.emit({"kind": "tool_use", "id": b.id, "name": b.name,
                                       "input": _jsonable(b.input), "parent": parent})
                elif isinstance(msg, UserMessage):
                    if isinstance(msg.content, list):
                        for b in msg.content:
                            if isinstance(b, ToolResultBlock):
                                self.emit({"kind": "tool_result", "tool_use_id": b.tool_use_id,
                                           "is_error": bool(b.is_error),
                                           "content": _clip(_tool_result_text(b.content)), "parent": parent})
                elif isinstance(msg, SystemMessage):
                    data = msg.data or {}
                    if msg.subtype == "init":
                        self.session_id = data.get("session_id") or self.session_id
                        if self.session_id:
                            chats.by_sid[self.session_id] = self.key
                        self.permission_mode = data.get("permissionMode") or self.permission_mode
                        self.emit({"kind": "system", "subtype": "init", "session_id": self.session_id,
                                   "model": data.get("model"), "cwd": data.get("cwd"),
                                   "permission_mode": data.get("permissionMode"),
                                   "slash_commands": data.get("slash_commands") or []})
                        global_hub.publish({"kind": "chat_state", **self.summary()})
                    elif msg.subtype in ("compact_boundary",):
                        self.emit({"kind": "system", "subtype": msg.subtype, "text": "Conversation compacted"})
                    elif msg.subtype not in ("hook_response", "hook_started", "hook_progress", "status"):
                        txt = data.get("message") or data.get("text") or ""
                        if txt:
                            self.emit({"kind": "system", "subtype": msg.subtype, "text": str(txt)[:2000]})
                elif isinstance(msg, ResultMessage):
                    self.cost_usd = msg.total_cost_usd or self.cost_usd
                    self.emit({"kind": "result", "is_error": msg.is_error, "subtype": msg.subtype,
                               "duration_ms": msg.duration_ms, "num_turns": msg.num_turns,
                               "cost_usd": msg.total_cost_usd, "terminal_reason": getattr(msg, "terminal_reason", None),
                               "errors": getattr(msg, "errors", None)})
                    self.set_state("idle")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.set_state("error", f"Connection to Claude Code lost: {e}")
            return
        if self.state != "closed":
            self.set_state("error", "Claude Code process ended")

    async def send(self, text: str):
        if not self.client or self.state in ("error", "closed", "starting"):
            raise RuntimeError(f"session is {self.state}")
        if not self.title:
            self.title = text.strip().splitlines()[0][:80] if text.strip() else ""
        self.emit({"kind": "user", "text": text})
        self.set_state("running")
        await self.client.query(text)

    async def interrupt(self):
        for rid in list(self.pending):
            self.answer_permission(rid, {"allow": False, "message": "Interrupted by the user.", "interrupt": True})
        if self.client:
            await self.client.interrupt()

    async def set_mode(self, mode: str):
        if self.client:
            await self.client.set_permission_mode(mode)
            self.permission_mode = mode
            self.emit({"kind": "system", "subtype": "mode", "text": f"Permission mode: {mode}", "permission_mode": mode})
            global_hub.publish({"kind": "chat_state", **self.summary()})

    async def close(self):
        for rid in list(self.pending):
            self.answer_permission(rid, {"allow": False, "message": "Session closed.", "interrupt": True})
        self.state = "closed"
        if self.reader:
            self.reader.cancel()
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
        global_hub.publish({"kind": "chat_state", **self.summary()})


class ChatRegistry:
    def __init__(self):
        self.chats: dict[str, ChatSession] = {}
        self.by_sid: dict[str, str] = {}

    def get(self, key: str) -> ChatSession:
        chat = self.chats.get(key) or self.chats.get(self.by_sid.get(key, ""))
        if not chat:
            raise HTTPException(404, "chat not open")
        return chat


chats = ChatRegistry()
PERMISSION_MODES = ("default", "acceptEdits", "plan", "auto", "bypassPermissions", "dontAsk")


class OpenChatRequest(BaseModel):
    session_id: Optional[str] = None     # resume this session; None = new session
    cwd: Optional[str] = None            # required for a new session
    permission_mode: Optional[str] = None
    model: Optional[str] = None


@router.get("/api/chats")
def api_chats(request: Request):
    _require_local(request)
    return [c.summary() for c in chats.chats.values() if c.state != "closed"]


@router.get("/api/chats/config")
def api_chats_config(request: Request):
    _require_local(request)
    try:
        import claude_agent_sdk  # noqa: F401
        sdk = getattr(claude_agent_sdk, "__version__", "installed")
    except Exception:
        sdk = None
    try:
        import claude_search  # noqa: F401
        cs = True
    except Exception:
        cs = False
    return {"agent_sdk": sdk, "claude_search": cs, "claude_cli": _claude_cli(),
            "permission_modes": PERMISSION_MODES, "home": str(Path.home())}


@router.post("/api/chats")
def api_open_chat(request: Request, req: OpenChatRequest):
    _require_local(request)
    if req.permission_mode and req.permission_mode not in PERMISSION_MODES:
        raise HTTPException(400, "invalid permission mode")
    if req.session_id:
        if req.session_id in chats.by_sid:
            existing = chats.chats.get(chats.by_sid[req.session_id])
            if existing and existing.state not in ("closed", "error"):
                return existing.summary()
        path = _find_session_file(req.session_id)
        cwd = req.cwd
        if not cwd:
            try:
                from claude_search.__main__ import extract_session
                cwd = extract_session(path)[2]
            except Exception:
                cwd = None
        key = req.session_id
    else:
        cwd = req.cwd
        key = "new-" + uuid.uuid4().hex[:10]
    if not cwd or not Path(cwd).is_dir():
        raise HTTPException(400, f"working directory not found: {cwd!r}")
    chat = ChatSession(key, str(Path(cwd)), req.session_id, req.permission_mode, req.model)
    chats.chats[key] = chat
    if req.session_id:
        chats.by_sid[req.session_id] = key
    agent_loop.submit(chat.start())
    global_hub.publish({"kind": "chat_state", **chat.summary()})
    return chat.summary()


@router.post("/api/chats/{key}/close")
def api_close_chat(request: Request, key: str):
    _require_local(request)
    chat = chats.get(key)
    agent_loop.submit(chat.close()).result(timeout=20)
    chats.chats.pop(chat.key, None)
    if chat.session_id and chats.by_sid.get(chat.session_id) == chat.key:
        chats.by_sid.pop(chat.session_id, None)
    return {"ok": True}


@router.websocket("/ws/chat/{key}")
async def ws_chat(ws: WebSocket, key: str):
    if not is_local_request(ws.headers):
        await ws.close(code=4403)
        return
    await ws.accept()
    try:
        chat = chats.get(key)
    except HTTPException:
        await ws.send_json({"kind": "state", "state": "closed", "error": "chat not open"})
        await ws.close()
        return
    q = chat.hub.subscribe()
    # replay what happened since the chat was opened, then any pending permission requests
    await ws.send_json({"kind": "hello", **chat.summary()})
    for ev in list(chat.events):
        await ws.send_json(ev)
    await ws.send_json({"kind": "state", "state": chat.state, "error": chat.error, "pending": len(chat.pending)})

    async def pump():
        while True:
            ev = await q.get()
            await ws.send_json(ev)

    pump_task = asyncio.create_task(pump())
    try:
        while True:
            msg = await ws.receive_json()
            t = msg.get("type")
            try:
                if t == "prompt" and str(msg.get("text", "")).strip():
                    agent_loop.submit(chat.send(str(msg["text"])))
                elif t == "permission":
                    chat.answer_permission(str(msg.get("id")), {
                        "allow": bool(msg.get("allow")), "always": bool(msg.get("always")),
                        "message": msg.get("message"), "answers": msg.get("answers"),
                    })
                elif t == "interrupt":
                    agent_loop.submit(chat.interrupt())
                elif t == "mode" and msg.get("mode") in PERMISSION_MODES:
                    agent_loop.submit(chat.set_mode(msg["mode"]))
            except Exception as e:
                await ws.send_json({"kind": "system", "subtype": "error", "text": str(e)})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        pump_task.cancel()
        chat.hub.unsubscribe(q)


@router.websocket("/ws/events")
async def ws_events(ws: WebSocket):
    """Global stream: chat state changes and notifications (team-bus)."""
    if not is_local_request(ws.headers):
        await ws.close(code=4403)
        return
    await ws.accept()
    global ui_base_url
    ui_base_url = f"http://{ws.headers.get('host', '127.0.0.1')}/"
    q = global_hub.subscribe()
    try:
        for c in list(chats.chats.values()):
            if c.state != "closed":
                await ws.send_json({"kind": "chat_state", **c.summary()})
        for hook in _on_events_connect:
            for ev in hook():
                await ws.send_json(ev)

        async def pump():
            while True:
                await ws.send_json(await q.get())

        pump_task = asyncio.create_task(pump())
        try:
            while True:
                raw = await ws.receive_text()   # keepalive "ping" or presence updates
                if raw.startswith("{"):
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if msg.get("type") == "presence":
                        _presence[id(ws)] = bool(msg.get("visible")) and bool(msg.get("focused"))
        finally:
            pump_task.cancel()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        _presence.pop(id(ws), None)
        global_hub.unsubscribe(q)


# URL the UI was last opened at (used by native notifications to bring it back)
ui_base_url = ""

# id(websocket) -> True if that browser tab is visible and focused
_presence: dict[int, bool] = {}


def ui_attended() -> bool:
    """True if at least one CRAiG tab is in the foreground (visible and focused)."""
    return any(_presence.values())


_on_events_connect: list[Callable[[], list[dict]]] = []


def on_events_connect(fn: Callable[[], list[dict]]):
    """Register a function returning events to send to every newly connected /ws/events client."""
    _on_events_connect.append(fn)
    return fn


def shutdown():
    for chat in list(chats.chats.values()):
        try:
            agent_loop.submit(chat.close()).result(timeout=10)
        except Exception:
            pass
