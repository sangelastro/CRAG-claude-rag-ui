#!/usr/bin/env python3
"""craig — use CRAiG's shared Claude Code sessions from a real terminal.

    craig ls                      list shared sessions (and sessions open in terminals)
    craig attach <name|id>        open a shared session here; the browser keeps seeing it
    craig share <session-id>      make an existing session shared (it must not be open elsewhere)
    craig new <folder> [name]     start a new shared session in <folder>

Inside `craig attach`, everything goes to Claude Code; Ctrl+\\ detaches (the session keeps
running and stays visible in CRAiG). Use `craig attach` instead of `claude attach`:
Claude Code allows one attachment per session, and CRAiG holds it to share it.

Server: http://127.0.0.1:7272 (override with CRAIG_URL).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("CRAIG_URL", "http://127.0.0.1:7272").rstrip("/")
DETACH = "\x1c"  # Ctrl+\


def api(method: str, path: str, body=None):
    req = urllib.request.Request(BASE + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode()).get("detail")
        except Exception:
            detail = str(e)
        sys.exit(f"craig: {detail}")
    except urllib.error.URLError:
        sys.exit(f"craig: CRAiG is not running at {BASE} (start it with run.bat or `python app.py`)")


def cmd_ls():
    shared = api("GET", "/api/shared")
    agents = api("GET", "/api/agents?refresh=1")
    shared_sids = {s["session_id"] for s in shared}
    print("Shared sessions (craig attach <name|id>):" if shared else "No shared sessions.")
    for s in shared:
        print(f"  {s['key']:9}  {s['state']:9}  {s['name'] or '-':30}  {s['cwd']}")
    others = [(sid, a) for sid, a in agents.items() if sid not in shared_sids and a.get("kind") == "interactive"]
    if others:
        print("\nOpen in a terminal (close them there, then `craig share <session-id>`):")
        for sid, a in others:
            print(f"  {sid}  {a.get('name') or '-':30}  {a.get('cwd') or ''}")


def cmd_share(sid: str):
    s = api("POST", "/api/shared", {"session_id": sid})
    print(f"shared: {s['key']}  {s['name'] or ''}  →  craig attach {s['key']}")


def cmd_new(folder: str, name: str | None):
    s = api("POST", "/api/shared", {"cwd": os.path.abspath(folder), "name": name})
    print(f"started: {s['key']}  {s['name'] or ''}")
    cmd_attach(s["key"])


# ── raw terminal ──────────────────────────────────────────────────────────────

class RawTerminal:
    def __enter__(self):
        if os.name == "nt":
            import ctypes
            k = ctypes.windll.kernel32
            self.k = k
            self.hin, self.hout = k.GetStdHandle(-10), k.GetStdHandle(-11)
            self.old_in, self.old_out = ctypes.c_uint(), ctypes.c_uint()
            k.GetConsoleMode(self.hin, ctypes.byref(self.old_in))
            k.GetConsoleMode(self.hout, ctypes.byref(self.old_out))
            self.old_cp, self.old_ocp = k.GetConsoleCP(), k.GetConsoleOutputCP()
            k.SetConsoleCP(65001)
            k.SetConsoleOutputCP(65001)
            ENABLE_VIRTUAL_TERMINAL_INPUT, ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0200, 0x0004
            k.SetConsoleMode(self.hin, ENABLE_VIRTUAL_TERMINAL_INPUT)  # no line/echo/processed input
            k.SetConsoleMode(self.hout, self.old_out.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING | 0x0001)
        else:
            import termios
            import tty
            self.fd = sys.stdin.fileno()
            self.old = termios.tcgetattr(self.fd)
            tty.setraw(self.fd)
        return self

    def __exit__(self, *a):
        if os.name == "nt":
            self.k.SetConsoleMode(self.hin, self.old_in.value)
            self.k.SetConsoleMode(self.hout, self.old_out.value)
            self.k.SetConsoleCP(self.old_cp)
            self.k.SetConsoleOutputCP(self.old_ocp)
        else:
            import termios
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)

    def read(self) -> str:
        if os.name == "nt":
            import ctypes
            buf = ctypes.create_unicode_buffer(1024)
            n = ctypes.c_uint()
            self.k.ReadConsoleW(self.hin, buf, 1024, ctypes.byref(n), None)
            return buf.value[: n.value]
        return os.read(self.fd, 4096).decode("utf-8", errors="ignore")


# Claude Code turns on the console's win32-input-mode: keys then arrive as
# ESC [ Vk ; Sc ; Uc ; Kd ; Cs ; Rc _   (Uc = character code, Kd = 1 on key down)
WIN32_KEY = re.compile(r"\x1b\[(\d+);(\d+);(\d+);(\d+);(\d+);(\d+)_")
# modes the TUI may have switched on in this console: reset them when detaching
RESET_MODES = ("\x1b[?9001l\x1b[?2004l\x1b[?1004l\x1b[?1000l\x1b[?1002l\x1b[?1003l"
               "\x1b[?1006l\x1b[?1049l\x1b[?25h\x1b[0m")


def is_detach(data: str) -> bool:
    if DETACH in data:
        return True
    return any(int(m.group(3)) == ord(DETACH) and m.group(4) == "1" for m in WIN32_KEY.finditer(data))


def cmd_attach(query: str):
    try:
        from websockets.sync.client import connect
    except ImportError:
        sys.exit("craig: pip install websockets")
    s = api("GET", "/api/shared/find/" + urllib.parse.quote(query, safe=""))
    url = BASE.replace("http", "ws", 1) + f"/ws/term/{s['key']}"
    origin = BASE
    out = sys.stdout
    stop = threading.Event()

    with connect(url, origin=origin, max_size=None, close_timeout=1) as ws, RawTerminal() as term:
        def size():
            c, r = shutil.get_terminal_size((120, 36))
            return c, r

        last = size()
        ws.send(json.dumps({"t": "r", "cols": last[0], "rows": last[1]}))
        out.write("\x1b[2J\x1b[H")
        out.flush()

        def pump_out():
            try:
                for raw in ws:
                    m = json.loads(raw)
                    if m.get("t") == "o":
                        out.write(m["d"])
                        out.flush()
                    elif m.get("t") == "state" and m.get("state") in ("kicked", "detached", "stopped", "missing"):
                        out.write(f"\r\n[craig] session {m['state']}\r\n")
                        out.flush()
                        break
            except Exception:
                pass
            stop.set()

        def watch_size():
            nonlocal last
            while not stop.is_set():
                time.sleep(0.5)
                cur = size()
                if cur != last:
                    last = cur
                    try:
                        ws.send(json.dumps({"t": "r", "cols": cur[0], "rows": cur[1]}))
                    except Exception:
                        return

        threading.Thread(target=pump_out, daemon=True).start()
        threading.Thread(target=watch_size, daemon=True).start()
        ws.send(json.dumps({"t": "repaint"}))
        while not stop.is_set():
            data = term.read()
            if not data:
                continue
            if is_detach(data):
                break
            try:
                ws.send(json.dumps({"t": "i", "d": data}))
                # typing here makes this terminal's size the session's size
                ws.send(json.dumps({"t": "r", "cols": last[0], "rows": last[1]}))
            except Exception:
                break
    sys.stdout.write(RESET_MODES)
    sys.stdout.flush()
    print(f"\n[craig] detached from {s['name'] or s['key']} — still running, visible in CRAiG.")


def main():
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help"):
        print(__doc__)
        return
    if a[0] == "ls":
        cmd_ls()
    elif a[0] == "attach" and len(a) > 1:
        cmd_attach(" ".join(a[1:]))
    elif a[0] == "share" and len(a) > 1:
        cmd_share(a[1])
    elif a[0] == "new" and len(a) > 1:
        cmd_new(a[1], " ".join(a[2:]) or None)
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
