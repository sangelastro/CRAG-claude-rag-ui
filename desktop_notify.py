"""Native desktop notifications sent by the CRAiG server.

They work even when no browser tab is open. Windows: a toast through PowerShell and the
WinRT notification API (no extra modules). Elsewhere: ``notify-send`` (Linux) or
``osascript`` (macOS) when available; otherwise nothing happens and the browser's
own notifications remain the fallback.

Text goes to PowerShell through environment variables and is XML-escaped there, never
spliced into the script, so message content cannot inject commands.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading

# AppUserModelID of Windows PowerShell: always registered, so toasts show without installing a shortcut
_PS_AUMID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
function E([string]$s) { [System.Security.SecurityElement]::Escape($s) }
$audio = if ($env:CRAIG_N_SILENT -eq '1') { '<audio silent="true"/>' } else { '<audio src="ms-winsoundevent:Notification.IM"/>' }
$launch = if ($env:CRAIG_N_URL) { ' activationType="protocol" launch="' + (E $env:CRAIG_N_URL) + '"' } else { '' }
$xml = '<toast' + $launch + '><visual><binding template="ToastGeneric"><text>' + (E $env:CRAIG_N_TITLE) +
       '</text><text>' + (E $env:CRAIG_N_BODY) + '</text><text placement="attribution">' + (E $env:CRAIG_N_APP) +
       '</text></binding></visual>' + $audio + '</toast>'
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($xml)
$toast = New-Object Windows.UI.Notifications.ToastNotification $doc
$toast.Tag = $env:CRAIG_N_TAG
$toast.Group = 'craig'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:CRAIG_N_AUMID).Show($toast)
"""


def available() -> bool:
    if os.environ.get("CRAIG_DESKTOP_NOTIFY", "on").lower() in ("off", "0", "no"):
        return False
    if sys.platform == "win32":
        return bool(shutil.which("powershell.exe") or shutil.which("powershell"))
    if sys.platform == "darwin":
        return bool(shutil.which("osascript"))
    return bool(shutil.which("notify-send"))


def notify(title: str, body: str, *, url: str = "", silent: bool = False, tag: str = "craig") -> None:
    """Fire-and-forget native notification (runs in a background thread)."""
    if not available():
        return
    threading.Thread(target=_send, args=(title[:200], body[:600], url, silent, tag[:60]), daemon=True).start()


def _send(title: str, body: str, url: str, silent: bool, tag: str) -> None:
    try:
        if sys.platform == "win32":
            env = {**os.environ, "CRAIG_N_TITLE": title, "CRAIG_N_BODY": body, "CRAIG_N_URL": url,
                   "CRAIG_N_SILENT": "1" if silent else "0", "CRAIG_N_TAG": tag or "craig",
                   "CRAIG_N_APP": "CRAiG", "CRAIG_N_AUMID": os.environ.get("CRAIG_NOTIFY_AUMID", _PS_AUMID)}
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-Command", _PS_SCRIPT], env=env, timeout=20, capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        elif sys.platform == "darwin":
            subprocess.run(["osascript", "-e", "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                            title, body], timeout=10, capture_output=True)
        else:
            subprocess.run(["notify-send", "-a", "CRAiG", title, body], timeout=10, capture_output=True)
    except Exception:
        pass
