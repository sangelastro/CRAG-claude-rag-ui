"""CRAiG — team-bus notifications (optional).

If the ``team-bus`` Claude Code plugin is installed, CRAiG runs the plugin's own monitor
(``server/team-bus-monitor.mjs``) in a dedicated folder and asks it to listen, exactly like
``/team-bus:listen`` does in a terminal session. Each line the monitor prints becomes a
notification in the browser (bell, badge, desktop notification, chime for direct messages).
Replies go back through the monitor's local IPC (``team_send``).

Nothing here knows the broker: URL, identity and credentials stay in the plugin and in
``~/.team-bus``. Only one listener per user exists, so starting CRAiG moves listening here
(and running ``/team-bus:listen`` in a terminal moves it back).

Environment:
  CRAIG_TEAMBUS          auto (default) | off
  CRAIG_TEAMBUS_PLUGIN   path of the plugin folder (default: found in ~/.claude/plugins)
  CRAIG_TEAMBUS_DIR      listener folder (default: ~/.craig/team-bus-listener)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import desktop_notify
import sessions_chat
from sessions_chat import _require_local, global_hub, on_events_connect

router = APIRouter()

# "team-bus ✉ da user@host #12 (risposta a #9) [ask]: text — tail"
_EVT_RE = re.compile(
    r"^team-bus\s+(?P<mark>\S+)\s+(?P<offline>\([^)]*\)\s+)?\S+\s+(?P<user>[^\s@#]+)(?:@(?P<host>\S+))?"
    r"(?:\s+#(?P<id>\d+))?(?:\s+\([^#)]*#(?P<reply_to>\d+)\))?(?:\s+\[(?P<kind>[^\]]+)\])?:\s(?P<text>.*)$"
)
_TAIL_RE = re.compile(r"\s+—\s+[^—]*team-bus[^—]*$")


def _username() -> str:
    if sys.platform == "win32":
        return os.environ.get("USERNAME") or os.getlogin()
    import pwd
    return pwd.getpwuid(os.getuid()).pw_name


def _pipe_path(listen_dir: str) -> str:
    """Same address the plugin's monitor serves on when CLAUDE_PID is not set (keyed by folder)."""
    d = os.path.abspath(listen_dir)
    key_dir = d.lower() if sys.platform == "win32" else d
    h = hashlib.sha1(f"{_username()}|dir:{key_dir}".encode("utf-8")).hexdigest()[:16]
    if sys.platform == "win32":
        return rf"\\.\pipe\team-bus-{h}"
    return os.path.join(os.environ.get("TMPDIR") or tempfile.gettempdir(), f"team-bus-{h}.sock")


def _ipc(path: str, name: str, args: Optional[dict] = None, timeout: float = 15.0) -> dict:
    payload = (json.dumps({"id": 1, "name": name, "args": args or {}}) + "\n").encode("utf-8")
    deadline = time.time() + timeout
    if sys.platform == "win32":
        last_err = None
        while time.time() < deadline:
            try:
                with open(path, "r+b", buffering=0) as f:
                    f.write(payload)
                    buf = b""
                    while not buf.endswith(b"\n"):
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        buf += chunk
                    return json.loads(buf.decode("utf-8"))
            except (FileNotFoundError, OSError) as e:   # not served yet / busy
                last_err = e
                time.sleep(0.3)
        raise TimeoutError(f"team-bus monitor not reachable: {last_err}")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall(payload)
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.decode("utf-8"))
    finally:
        s.close()


def find_plugin() -> Optional[Path]:
    override = os.environ.get("CRAIG_TEAMBUS_PLUGIN")
    if override:
        p = Path(override).expanduser()
        return p if (p / "server" / "team-bus-monitor.mjs").exists() else None
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    reg = config_dir / "plugins" / "installed_plugins.json"
    try:
        data = json.loads(reg.read_text(encoding="utf-8"))
        plugins = data.get("plugins", data)
        for name, entries in plugins.items():
            if not name.split("@")[0] == "team-bus":
                continue
            for e in entries if isinstance(entries, list) else [entries]:
                p = Path(e.get("installPath", ""))
                if (p / "server" / "team-bus-monitor.mjs").exists():
                    return p
    except Exception:
        pass
    return None


def parse_line(line: str) -> dict:
    """Best-effort parse of a monitor line; the raw text is always kept."""
    raw = line.strip()
    m = _EVT_RE.match(raw)
    if not m:
        return {"type": "status", "raw": raw, "text": re.sub(r"^team-bus[:\s]*", "", raw)}
    text = _TAIL_RE.sub("", m.group("text"))
    return {
        "type": "message", "raw": raw, "user": m.group("user"), "host": m.group("host"),
        "id": int(m.group("id")) if m.group("id") else None,
        "reply_to": int(m.group("reply_to")) if m.group("reply_to") else None,
        "msg_kind": m.group("kind") or "message", "offline": bool(m.group("offline")),
        "text": text,
    }


class TeamBus:
    def __init__(self):
        self.mode = (os.environ.get("CRAIG_TEAMBUS") or "auto").lower()
        self.listen_dir = os.path.abspath(os.path.expanduser(
            os.environ.get("CRAIG_TEAMBUS_DIR") or str(Path.home() / ".craig" / "team-bus-listener")))
        self.plugin: Optional[Path] = None
        self.proc: Optional[subprocess.Popen] = None
        self.status = "off"          # off | unavailable | starting | listening | moved | error
        self.detail = ""
        self.notifications: deque = deque(maxlen=300)
        self.seq = 0
        self._stop = False
        self._lock = threading.Lock()
        self.me: Optional[str] = None

    # -- state --
    def _set(self, status: str, detail: str = ""):
        self.status, self.detail = status, detail
        global_hub.publish({"kind": "teambus_status", **self.state()})

    def state(self) -> dict:
        return {"status": self.status, "detail": self.detail, "unread": sum(1 for n in self.notifications if not n.get("read")),
                "native_notify": desktop_notify.available()}

    # -- process --
    def start(self):
        if self.mode == "off":
            self._set("off", "disabled (CRAIG_TEAMBUS=off)")
            return
        self.plugin = find_plugin()
        node = shutil.which("node")
        if not self.plugin or not node:
            self._set("unavailable", "team-bus plugin not installed" if not self.plugin else "node not found in PATH")
            return
        threading.Thread(target=self._supervise, args=(node,), name="craig-teambus", daemon=True).start()

    def _supervise(self, node: str):
        backoff = 2
        while not self._stop:
            started = time.time()
            self._run_once(node)
            if self._stop:
                break
            if time.time() - started > 60:
                backoff = 2
            self._set("error", f"monitor exited, restarting in {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)

    def _kill_stale(self):
        """A monitor left over from a CRAiG that was killed would keep serving our pipe with nobody reading it."""
        needle = os.path.basename(self.listen_dir)
        try:
            if sys.platform == "win32":
                ps = ("Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { $_.CommandLine -like "
                      "'*team-bus-monitor.mjs*' -and $_.CommandLine -like ('*' + $env:CRAIG_TB_NEEDLE + '*') } | "
                      "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
                subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=20,
                               capture_output=True, env={**os.environ, "CRAIG_TB_NEEDLE": needle},
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            elif shutil.which("pkill"):
                subprocess.run(["pkill", "-f", f"team-bus-monitor.mjs {self.listen_dir}"], timeout=10, capture_output=True)
        except Exception:
            pass

    def _run_once(self, node: str):
        os.makedirs(self.listen_dir, exist_ok=True)
        self._kill_stale()
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PID", "CLAUDE_PROJECT_DIR", "CLAUDECODE")}
        env["TEAM_BUS_SOUND"] = "off"        # the browser plays the chime
        script = str(self.plugin / "server" / "team-bus-monitor.mjs")
        self._set("starting", "starting monitor")
        try:
            self.proc = subprocess.Popen(
                [node, script, self.listen_dir], cwd=self.listen_dir, env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                encoding="utf-8", errors="replace", bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:
            self._set("error", f"cannot start monitor: {e}")
            return
        threading.Thread(target=self.listen, name="craig-teambus-listen", daemon=True).start()
        for line in self.proc.stdout:
            if line.strip():
                self._on_line(line)
        self.proc.wait()

    def _on_line(self, line: str):
        ev = parse_line(line)
        if ev["type"] == "status" and "ascolto" in ev["raw"] and "altra" in ev["raw"]:
            # listening moved to another session of the same user
            self._set("moved", ev["text"])
        with self._lock:
            self.seq += 1
            ev.update({"seq": self.seq, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "read": False})
            ev["direct"] = ev["type"] == "message" and ev.get("msg_kind") in ("message", "reply")
            self.notifications.append(ev)
        global_hub.publish({"kind": "teambus", **ev})
        global_hub.publish({"kind": "teambus_status", **self.state()})
        if ev["type"] == "message" and not sessions_chat.ui_attended():
            # no CRAiG tab in the foreground: native notification (sound only for direct messages)
            kind = ev.get("msg_kind") or "message"
            title = f"team-bus · {ev.get('user')}" + ("" if kind in ("message", "reply") else f" [{kind}]")
            desktop_notify.notify(title, ev.get("text", ""), url=sessions_chat.ui_base_url + "#teambus" if sessions_chat.ui_base_url else "",
                                  silent=not ev.get("direct"), tag=f"teambus-{ev.get('id') or ev['seq']}")

    def listen(self) -> str:
        try:
            res = _ipc(_pipe_path(self.listen_dir), "team_listen", timeout=30)
        except Exception as e:
            self._set("error", str(e))
            raise
        if res.get("isError"):
            self._set("error", res.get("text", ""))
            raise RuntimeError(res.get("text", "team_listen failed"))
        self._set("listening", res.get("text", ""))
        return res.get("text", "")

    def call(self, name: str, args: dict) -> str:
        if self.status in ("off", "unavailable"):
            raise RuntimeError(self.detail or "team-bus not available")
        res = _ipc(_pipe_path(self.listen_dir), name, args)
        if res.get("isError"):
            raise RuntimeError(res.get("text", f"{name} failed"))
        return res.get("text", "")

    def stop(self):
        self._stop = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


teambus = TeamBus()


@on_events_connect
def _initial_events() -> list[dict]:
    return [{"kind": "teambus_status", **teambus.state()}]


@router.get("/api/teambus")
def api_teambus(request: Request):
    _require_local(request)
    return {**teambus.state(), "notifications": list(teambus.notifications)[::-1]}


@router.post("/api/teambus/read")
def api_teambus_read(request: Request):
    _require_local(request)
    for n in teambus.notifications:
        n["read"] = True
    global_hub.publish({"kind": "teambus_status", **teambus.state()})
    return teambus.state()


@router.post("/api/teambus/listen")
def api_teambus_listen(request: Request):
    _require_local(request)
    try:
        return {"text": teambus.listen(), **teambus.state()}
    except Exception as e:
        raise HTTPException(502, str(e))


@router.get("/api/teambus/who")
def api_teambus_who(request: Request):
    _require_local(request)
    try:
        return {"text": teambus.call("team_who", {})}
    except Exception as e:
        raise HTTPException(502, str(e))


class SendRequest(BaseModel):
    to: str
    message: str
    reply_to: Optional[int] = None


@router.post("/api/teambus/send")
def api_teambus_send(request: Request, req: SendRequest):
    _require_local(request)
    if not req.to.strip() or not req.message.strip():
        raise HTTPException(400, "to and message are required")
    args = {"to": req.to.strip(), "message": req.message}
    if req.reply_to is not None:
        args["reply_to"] = req.reply_to
    try:
        return {"text": teambus.call("team_send", args)}
    except Exception as e:
        raise HTTPException(502, str(e))
