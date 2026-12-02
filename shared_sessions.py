"""CRAiG — shared Claude Code sessions (one session, many views).

A *shared* session is a Claude Code background session (``claude --bg``) that CRAiG holds
through the only ``claude attach`` connection Claude Code allows, inside a pseudo-terminal.
CRAiG multiplexes that terminal, like tmux:

* the browser's **Terminale** tab and any ``craig attach <name>`` in a real terminal show
  the same live TUI and can all type into it (every Claude Code feature is there);
* the browser's **Chat** tab is rendered live from the session's .jsonl file, and its
  text box types into the same terminal;
* a headless emulator (pyte) keeps the current screen, so CRAiG knows when Claude is
  working, idle or waiting for an answer (permission prompts, questions), and can offer
  the options as buttons and send a native notification.

Background sessions survive CRAiG restarts: the ones CRAiG manages are remembered in
``~/.craig/shared.json`` and re-attached on start.

Sessions open in a normal terminal (``claude`` interactive) are listed through
``claude agents --json``; CRAiG can only mirror their chat (read-only) until they are
closed there and reopened as shared.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

import desktop_notify
import sessions_chat
from sessions_chat import Hub, _require_local, events_from_line, global_hub, is_local_request, on_events_connect

router = APIRouter()

STATE_FILE = Path(os.environ.get("CRAIG_HOME") or Path.home() / ".craig") / "shared.json"
SCROLLBACK_CHARS = 400_000
DEFAULT_COLS, DEFAULT_ROWS = 120, 36
KICKED_RE = re.compile(r"Session opened in another window")
OPTION_RE = re.compile(r"^\s*(❯\s*)?(\d{1,2})\.\s+(\S.*?)\s*$")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _claude() -> str:
    return os.environ.get("CRAIG_CLAUDE_CLI") or shutil.which("claude") or "claude"


def _run_claude(args: list[str], cwd: Optional[str] = None, timeout: int = 60) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_PROJECT_DIR")}
    return subprocess.run([_claude(), *args], cwd=cwd, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, creationflags=_NO_WINDOW)


# ── open sessions on this machine (claude agents --json) ──────────────────────

class AgentsWatcher:
    """Polls ``claude agents --json``: which sessions are open, in a terminal or in background."""

    def __init__(self):
        self.by_sid: dict[str, dict] = {}
        self.by_id: dict[str, dict] = {}
        self.ok = False                  # last refresh succeeded
        self._started = False

    def refresh(self) -> list[dict]:
        try:
            r = _run_claude(["agents", "--json"], timeout=30)
            rows = json.loads(r.stdout or "[]")
            self.ok = r.returncode == 0
        except Exception:
            self.ok = False
            return list(self.by_sid.values())
        by_sid = {a["sessionId"]: a for a in rows if a.get("sessionId")}
        changed = {k: (v.get("kind"), v.get("status"), v.get("pid")) for k, v in by_sid.items()} != \
                  {k: (v.get("kind"), v.get("status"), v.get("pid")) for k, v in self.by_sid.items()}
        self.by_sid = by_sid
        self.by_id = {a["id"]: a for a in rows if a.get("id")}
        if changed:
            global_hub.publish({"kind": "agents", "agents": self.public()})
        return rows

    def public(self) -> dict:
        return {sid: {"kind": a.get("kind"), "status": a.get("status"), "pid": a.get("pid"),
                      "id": a.get("id"), "name": a.get("name"), "cwd": a.get("cwd")}
                for sid, a in self.by_sid.items()}

    def start(self, every: float = 4.0):
        if self._started:
            return
        self._started = True

        def loop():
            while True:
                self.refresh()
                registry.check_alive()
                time.sleep(every)

        threading.Thread(target=loop, name="craig-agents", daemon=True).start()


agents = AgentsWatcher()


# ── one shared session ────────────────────────────────────────────────────────

class SharedSession:
    def __init__(self, key: str, sid: str, name: str, cwd: str):
        self.key, self.sid, self.name, self.cwd = key, sid, name, cwd
        self.pty = None
        self.cols, self.rows = DEFAULT_COLS, DEFAULT_ROWS
        self.term_hub = Hub()            # raw terminal output for xterm / craig attach
        self.scrollback: deque[str] = deque()
        self._sb_len = 0
        self._lock = threading.RLock()
        self.screen = None
        self.stream = None
        self.state = "detached"          # attaching | idle | running | prompt | kicked | detached | stopped
        self.prompt: Optional[dict] = None
        self.error: Optional[str] = None
        self._dirty = False
        self._last_notified_prompt = ""
        self._prev_state = ""

    # -- summary / events --
    def summary(self) -> dict:
        return {"key": self.key, "session_id": self.sid, "name": self.name, "cwd": self.cwd,
                "state": self.state, "prompt": self.prompt, "error": self.error,
                "cols": self.cols, "rows": self.rows}

    def _publish(self):
        global_hub.publish({"kind": "shared_state", **self.summary()})

    # -- attach --
    def attach(self):
        with self._lock:
            if self.pty is not None and self.pty.isalive():
                return
            self.state, self.error = "attaching", None
            self._publish()
            try:
                import pyte
                self.screen = pyte.Screen(self.cols, self.rows)
                self.stream = pyte.Stream(self.screen)
            except Exception:
                self.screen = self.stream = None
            try:
                self.pty = _spawn_pty([_claude(), "attach", self.key], self.cwd, self.cols, self.rows)
            except Exception as e:
                self.state, self.error = "detached", f"cannot attach: {e}"
                self._publish()
                return
            threading.Thread(target=self._reader, args=(self.pty,), name=f"craig-pty-{self.key}", daemon=True).start()

    def detach(self):
        with self._lock:
            p, self.pty = self.pty, None
        if p is not None:
            try:
                p.terminate()
            except Exception:
                pass
        self.state = "detached"
        self._publish()

    def _reader(self, p):
        kicked = False
        while True:
            try:
                data = p.read(65536)
            except EOFError:
                break
            except Exception:
                if not p.isalive():
                    break
                time.sleep(0.03)
                continue
            if not data:
                if not p.isalive():
                    break
                time.sleep(0.02)
                continue
            if KICKED_RE.search(data):
                kicked = True
            with self._lock:
                self.scrollback.append(data)
                self._sb_len += len(data)
                while self._sb_len > SCROLLBACK_CHARS and len(self.scrollback) > 1:
                    self._sb_len -= len(self.scrollback.popleft())
                if self.stream is not None:
                    try:
                        self.stream.feed(data)
                    except Exception:
                        pass
                self._dirty = True
            self.term_hub.publish({"t": "o", "d": data})
        with self._lock:
            if self.pty is p:
                self.pty = None
        if self.state != "stopped":
            self.state = "kicked" if kicked else "detached"
            self.error = ("La sessione è stata aperta in un altro terminale con `claude attach`." if kicked else None)
            self.prompt = None
            self._publish()
            self.term_hub.publish({"t": "state", "state": self.state})

    # -- input / size --
    def write(self, data: str):
        p = self.pty
        if p is None or not p.isalive():
            raise RuntimeError("terminal not attached")
        p.write(data)

    def send_prompt(self, text: str):
        text = text.replace("\r\n", "\n")
        if "\n" in text:
            self.write("\x1b[200~" + text + "\x1b[201~")      # bracketed paste keeps newlines
        else:
            self.write(text)
        time.sleep(0.35)
        self.write("\r")

    def resize(self, cols: int, rows: int):
        cols, rows = max(40, min(int(cols), 400)), max(10, min(int(rows), 200))
        if (cols, rows) == (self.cols, self.rows):
            return
        self.cols, self.rows = cols, rows
        with self._lock:
            if self.screen is not None:
                self.screen.resize(rows, cols)
            p = self.pty
        if p is not None:
            try:
                p.setwinsize(rows, cols)
            except Exception:
                pass

    def repaint(self):
        """Make the TUI redraw everything (used when a new viewer connects)."""
        p = self.pty
        if p is None:
            return
        try:
            p.setwinsize(self.rows, max(40, self.cols - 1))
            time.sleep(0.15)
            p.setwinsize(self.rows, self.cols)
        except Exception:
            pass

    def scrollback_text(self, limit: int = 200_000) -> str:
        with self._lock:
            s = "".join(self.scrollback)
        return s[-limit:]

    # -- screen analysis (every ~300 ms when the screen changed) --
    def analyze(self):
        with self._lock:
            if not self._dirty or self.screen is None:
                return
            self._dirty = False
            lines = [l.rstrip() for l in self.screen.display]
            cursor_row = self.screen.cursor.y
        state, prompt = _classify(lines)
        if self.pty is None:
            return
        if state != self.state or prompt != self.prompt:
            prev = self.state
            self.state, self.prompt = state, prompt
            self._publish()
            self._maybe_notify(prev)

    def _maybe_notify(self, prev: str):
        if sessions_chat.ui_attended():
            return
        url = sessions_chat.ui_base_url + f"#shared={self.key}" if sessions_chat.ui_base_url else ""
        if self.state == "prompt" and self.prompt:
            q = self.prompt.get("question") or "Claude ha bisogno di una tua risposta"
            if q != self._last_notified_prompt:
                self._last_notified_prompt = q
                desktop_notify.notify(f"Claude ti aspetta · {self.name or self.key}", q, url=url, tag=f"shared-{self.key}")
        elif prev == "running" and self.state == "idle":
            self._last_notified_prompt = ""
            desktop_notify.notify(f"Claude ha finito · {self.name or self.key}", self.cwd, url=url, silent=True,
                                  tag=f"shared-{self.key}")


def _classify(lines: list[str]) -> tuple[str, Optional[dict]]:
    """Read the TUI screen: waiting for an answer (numbered options), working, or idle."""
    text = "\n".join(lines)
    # options block: consecutive "N. label" lines, one of them may carry the ❯ cursor
    opts, start = [], None
    for i in range(len(lines) - 1, -1, -1):
        m = OPTION_RE.match(lines[i])
        if m:
            opts.insert(0, {"n": int(m.group(2)), "label": m.group(3)[:200], "selected": bool(m.group(1))})
            start = i
        elif opts:
            # allow wrapped option labels (indented continuation lines)
            if lines[i].startswith("      ") and lines[i].strip():
                continue
            break
    if len(opts) >= 2 and opts[0]["n"] == 1 and any(o["selected"] for o in opts):
        question = ""
        for j in range((start or 0) - 1, max(-1, (start or 0) - 8), -1):
            s = lines[j].strip()
            if s and not set(s) <= set("─╌━-═ "):
                question = s[:300]
                break
        hint = ""
        for j in range((start or 0) + len(opts), min(len(lines), (start or 0) + len(opts) + 4)):
            if "Esc" in lines[j] or "esc" in lines[j]:
                hint = lines[j].strip()[:200]
                break
        return "prompt", {"question": question, "options": opts, "hint": hint}
    low = text.lower()
    if "esc to interrupt" in low or "ctrl+c to interrupt" in low:
        return "running", None
    return "idle", None


def _spawn_pty(argv: list[str], cwd: str, cols: int, rows: int):
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_PROJECT_DIR")}
    env.setdefault("TERM", "xterm-256color")
    if sys.platform == "win32":
        from winpty import PtyProcess
        return PtyProcess.spawn(argv, cwd=cwd or None, env=env, dimensions=(rows, cols))
    from ptyprocess import PtyProcessUnicode  # pip install ptyprocess
    return _UnixPty(PtyProcessUnicode.spawn(argv, cwd=cwd or None, env=env, dimensions=(rows, cols)))


class _UnixPty:
    """Same surface as winpty.PtyProcess for the bits CRAiG uses."""

    def __init__(self, p):
        self.p = p

    def read(self, n: int = 65536) -> str:
        return self.p.read(n)

    def write(self, s: str):
        self.p.write(s)

    def isalive(self) -> bool:
        return self.p.isalive()

    def setwinsize(self, rows: int, cols: int):
        self.p.setwinsize(rows, cols)

    def terminate(self, force: bool = False):
        self.p.terminate(force=force)


# ── registry ─────────────────────────────────────────────────────────────────

class Registry:
    def __init__(self):
        self.sessions: dict[str, SharedSession] = {}
        self._lock = threading.Lock()
        self._analyzer = False

    def load(self):
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        agents.refresh()
        for key, v in data.items():
            if key in agents.by_id and agents.by_id[key].get("kind") == "background":
                s = SharedSession(key, v.get("sid") or agents.by_id[key].get("sessionId"), v.get("name", ""), v.get("cwd", ""))
                self.sessions[key] = s
                s.attach()
        self.save()

    def save(self):
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(json.dumps({k: {"sid": s.sid, "name": s.name, "cwd": s.cwd}
                                              for k, s in self.sessions.items() if s.state != "stopped"}, indent=2),
                                  encoding="utf-8")
        except Exception:
            pass

    def start_analyzer(self):
        if self._analyzer:
            return
        self._analyzer = True

        def loop():
            while True:
                for s in list(self.sessions.values()):
                    try:
                        s.analyze()
                    except Exception:
                        pass
                time.sleep(0.3)

        threading.Thread(target=loop, name="craig-screen", daemon=True).start()

    def check_alive(self):
        for key, s in list(self.sessions.items()):
            if s.state != "stopped" and agents.ok and key not in agents.by_id:
                s.state = "stopped"
                s.detach()
                s.state = "stopped"
                s._publish()
                self.sessions.pop(key, None)
                self.save()

    def get(self, key: str) -> SharedSession:
        s = self.sessions.get(key)
        if not s:
            for v in self.sessions.values():
                if v.sid == key or (v.name and v.name == key):
                    return v
            raise HTTPException(404, "shared session not found")
        return s

    def find(self, query: str) -> SharedSession:
        """By short id, session id (or prefix) or name (or part of it)."""
        q = query.strip().lower()
        for s in self.sessions.values():
            if q in (s.key.lower(), s.sid.lower(), (s.name or "").lower()):
                return s
        hits = [s for s in self.sessions.values()
                if s.sid.lower().startswith(q) or s.key.lower().startswith(q) or q in (s.name or "").lower()]
        if len(hits) == 1:
            return hits[0]
        raise HTTPException(404 if not hits else 409, "no shared session matches" if not hits else "ambiguous name")

    def open(self, session_id: Optional[str], cwd: Optional[str], name: Optional[str],
             permission_mode: Optional[str]) -> SharedSession:
        agents.refresh()
        if session_id:
            for s in self.sessions.values():
                if s.sid == session_id:
                    if s.pty is None:
                        s.attach()
                    return s
            a = agents.by_sid.get(session_id)
            if a and a.get("kind") == "interactive":
                raise HTTPException(409, f"La sessione è aperta in un terminale (pid {a.get('pid')}). "
                                         "Chiudila lì (/exit) e riprova: CRAiG la riaprirà condivisa.")
            if a and a.get("kind") == "background":       # already in background: adopt it
                s = SharedSession(a["id"], session_id, a.get("name") or name or "", a.get("cwd") or cwd or "")
                return self._register(s)
        if not cwd or not Path(cwd).is_dir():
            raise HTTPException(400, f"working directory not found: {cwd!r}")
        args = ["--bg"]
        if session_id:
            args += ["--resume", session_id]
        if name:
            args += ["--name", name]
        if permission_mode:
            args += ["--permission-mode", permission_mode]
        try:
            r = _run_claude(args, cwd=cwd, timeout=90)
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "claude --bg did not answer in time")
        out = (r.stdout or "") + (r.stderr or "")
        m = re.search(r"backgrounded\s*·\s*([0-9a-f]{6,})\s*(?:·\s*(.+))?", out)
        if not m:
            raise HTTPException(502, out.strip()[:600] or "claude --bg failed")
        key, bg_name = m.group(1), (m.group(2) or name or "").strip()
        sid = session_id
        for _ in range(20):
            agents.refresh()
            a = agents.by_id.get(key)
            if a and a.get("sessionId"):
                sid = a["sessionId"]
                break
            time.sleep(0.5)
        s = SharedSession(key, sid or key, bg_name, cwd)
        return self._register(s)

    def _register(self, s: SharedSession) -> SharedSession:
        with self._lock:
            self.sessions[s.key] = s
        self.save()
        s.attach()
        return s

    def stop(self, key: str):
        s = self.get(key)
        s.state = "stopped"
        s.detach()
        s.state = "stopped"
        try:
            _run_claude(["stop", s.key], timeout=30)
        except Exception:
            pass
        s._publish()
        self.sessions.pop(s.key, None)
        self.save()


registry = Registry()


def startup():
    if sys.platform == "win32":
        try:
            import winpty  # noqa: F401
        except ImportError:
            return
    registry.start_analyzer()
    threading.Thread(target=lambda: (registry.load(), agents.start()), name="craig-shared-init", daemon=True).start()


def shutdown():
    for s in list(registry.sessions.values()):
        with s._lock:
            p, s.pty = s.pty, None
        if p is not None:
            try:
                p.terminate()          # only CRAiG's attach: the background session keeps running
            except Exception:
                pass


@on_events_connect
def _initial_events() -> list[dict]:
    evs = [{"kind": "agents", "agents": agents.public()}]
    evs += [{"kind": "shared_state", **s.summary()} for s in registry.sessions.values()]
    return evs


# ── HTTP API ─────────────────────────────────────────────────────────────────

class OpenSharedRequest(BaseModel):
    session_id: Optional[str] = None
    cwd: Optional[str] = None
    name: Optional[str] = None
    permission_mode: Optional[str] = None


class InputRequest(BaseModel):
    text: Optional[str] = None
    key: Optional[str] = None


KEYS = {"esc": "\x1b", "enter": "\r", "shift+tab": "\x1b[Z", "ctrl+c": "\x03", "up": "\x1b[A", "down": "\x1b[B",
        "tab": "\t", **{str(i): str(i) for i in range(10)}}


@router.get("/api/shared")
def api_shared(request: Request):
    _require_local(request)
    return [s.summary() for s in registry.sessions.values()]


@router.get("/api/agents")
def api_agents(request: Request, refresh: bool = False):
    _require_local(request)
    if refresh:
        agents.refresh()
    return agents.public()


@router.post("/api/shared")
def api_open_shared(request: Request, req: OpenSharedRequest):
    _require_local(request)
    return registry.open(req.session_id, req.cwd, req.name, req.permission_mode).summary()


@router.get("/api/shared/find/{query}")
def api_find_shared(request: Request, query: str):
    _require_local(request)
    return registry.find(query).summary()


@router.post("/api/shared/{key}/attach")
def api_attach(request: Request, key: str):
    _require_local(request)
    s = registry.get(key)
    s.attach()
    return s.summary()


@router.post("/api/shared/{key}/detach")
def api_detach(request: Request, key: str):
    _require_local(request)
    s = registry.get(key)
    s.detach()
    registry.sessions.pop(s.key, None)
    registry.save()
    return {"ok": True}


@router.post("/api/shared/{key}/stop")
def api_stop(request: Request, key: str):
    _require_local(request)
    registry.stop(key)
    return {"ok": True}


@router.post("/api/shared/{key}/input")
def api_input(request: Request, key: str, req: InputRequest):
    _require_local(request)
    s = registry.get(key)
    try:
        if req.text is not None and req.text.strip():
            s.send_prompt(req.text)
        elif req.key:
            k = req.key.lower()
            if k not in KEYS:
                raise HTTPException(400, "unknown key")
            s.write(KEYS[k])
        else:
            raise HTTPException(400, "text or key required")
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


# ── terminal WebSocket (browser xterm.js and `craig attach`) ─────────────────

@router.websocket("/ws/term/{key}")
async def ws_term(ws: WebSocket, key: str):
    if not is_local_request(ws.headers):
        await ws.close(code=4403)
        return
    await ws.accept()
    try:
        s = registry.get(key)
    except HTTPException:
        await ws.send_json({"t": "state", "state": "missing"})
        await ws.close()
        return
    if s.pty is None and s.state != "stopped":
        await asyncio.get_running_loop().run_in_executor(None, s.attach)
    q = s.term_hub.subscribe()
    await ws.send_json({"t": "hello", **s.summary()})
    sb = s.scrollback_text()
    if sb:
        await ws.send_json({"t": "o", "d": sb})

    async def pump():
        while True:
            await ws.send_json(await q.get())

    pump_task = asyncio.create_task(pump())
    loop = asyncio.get_running_loop()
    try:
        while True:
            msg = await ws.receive_json()
            t = msg.get("t")
            try:
                if t == "i":
                    await loop.run_in_executor(None, s.write, str(msg.get("d", "")))
                elif t == "r":
                    await loop.run_in_executor(None, s.resize, msg.get("cols", s.cols), msg.get("rows", s.rows))
                elif t == "repaint":
                    await loop.run_in_executor(None, s.repaint)
            except RuntimeError as e:
                await ws.send_json({"t": "err", "d": str(e)})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        pump_task.cancel()
        s.term_hub.unsubscribe(q)


# ── live chat from the .jsonl (shared sessions and terminal mirrors) ─────────

@router.websocket("/ws/tail/{sid}")
async def ws_tail(ws: WebSocket, sid: str):
    if not is_local_request(ws.headers):
        await ws.close(code=4403)
        return
    await ws.accept()
    try:
        path = await asyncio.get_running_loop().run_in_executor(None, sessions_chat._find_session_file, sid)
    except HTTPException:
        path = None
    # a just-created session may not have its file yet: wait for it
    for _ in range(120):
        if path is not None:
            break
        await asyncio.sleep(1)
        try:
            path = sessions_chat._find_session_file(sid)
        except HTTPException:
            pass
    if path is None:
        await ws.send_json({"kind": "system", "subtype": "error", "text": "session file not found"})
        await ws.close()
        return
    limit = int(ws.query_params.get("limit", "600"))
    try:
        with open(path, "rb") as f:
            data = f.read()
        complete = data[: data.rfind(b"\n") + 1]
        offset = len(complete)
        events = []
        for line in complete.decode("utf-8", errors="ignore").splitlines():
            events.extend(events_from_line(line))
        await ws.send_json({"kind": "history", "total": len(events), "truncated": len(events) > limit})
        for ev in events[-limit:]:
            await ws.send_json({**ev, "historic": True})
        await ws.send_json({"kind": "history_end"})
        while True:
            await asyncio.sleep(0.6)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size < offset:        # rewritten (rare): start over
                offset = 0
            if size == offset:
                continue
            with open(path, "rb") as f:
                f.seek(offset)
                chunk = f.read(size - offset)
            end = chunk.rfind(b"\n")
            if end < 0:
                continue
            offset += end + 1
            for line in chunk[: end + 1].decode("utf-8", errors="ignore").splitlines():
                for ev in events_from_line(line):
                    await ws.send_json(ev)
    except (WebSocketDisconnect, RuntimeError):
        pass
