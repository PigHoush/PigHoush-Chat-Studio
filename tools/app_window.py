"""Open a PigHoush WebUI in an Edge/Chrome app window.

This helper is copied into each tool's ``tools/`` directory so every tool
stays self-contained and portable.  It launches Chromium in ``--app`` mode
with a private ``--user-data-dir`` under ``<tool>/data/app-window``: no tabs,
no address bar, and closing the user's normal browser does not close the
tool window.  If no Chromium is available it falls back to the system
default browser.
"""
from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Optional


def tool_root() -> Path:
    return Path(__file__).resolve().parents[1]


def profile_dir(root: Optional[Path] = None) -> Path:
    base = Path(root) if root else tool_root()
    return base / "data" / "app-window"


def find_chromium() -> Optional[str]:
    """Find msedge.exe / chrome.exe the same way as PigHoush Tela."""
    candidates = []
    for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(var)
        if base:
            b = Path(base)
            candidates.extend([
                b / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                b / "Google" / "Chrome" / "Application" / "chrome.exe",
            ])
    if os.name == "nt":
        try:
            import winreg

            for exe in ("msedge.exe", "chrome.exe"):
                for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                    for sub in (
                        r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\%s" % exe,
                        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\%s" % exe,
                    ):
                        try:
                            with winreg.OpenKey(hive, sub) as key:
                                value, _ = winreg.QueryValueEx(key, "")
                                if value:
                                    candidates.append(Path(value))
                        except OSError:
                            pass
        except Exception:
            pass
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


def _wait_tcp(url: str, timeout: float) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            with socket.create_connection((host, port), timeout=0.6):
                return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.3)


def open_app_window(
    url: str,
    root: Optional[Path] = None,
    width: int = 1600,
    height: int = 1000,
    wait_seconds: float = 0.0,
) -> bool:
    """Open ``url`` in a standalone app window (or fall back to webbrowser)."""
    if wait_seconds and wait_seconds > 0:
        _wait_tcp(url, wait_seconds)
    browser = find_chromium()
    if browser:
        profile = profile_dir(root)
        try:
            profile.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        args = [
            browser,
            "--app=%s" % url,
            "--user-data-dir=%s" % profile,
            "--window-size=%d,%d" % (width, height),
            "--no-first-run",
            "--no-default-browser-check",
        ]
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        try:
            subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=flags,
            )
            return True
        except Exception:
            pass
    try:
        webbrowser.open(url)
        return True
    except Exception:
        return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Open a PigHoush WebUI in a standalone app window"
    )
    parser.add_argument("--url", required=True)
    parser.add_argument("--wait", type=float, default=0.0)
    parser.add_argument("--width", type=int, default=1600)
    parser.add_argument("--height", type=int, default=1000)
    parser.add_argument("--root", default="")
    args = parser.parse_args(argv)
    open_app_window(
        args.url,
        root=Path(args.root) if args.root else None,
        width=args.width,
        height=args.height,
        wait_seconds=args.wait,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
