"""Standalone desktop window launcher (native Edge App Window / PyWebView / browser fallback)."""

from __future__ import annotations

import platform
import shutil
import subprocess
import threading
import time
import webbrowser
from pathlib import Path

from probepilot.desktop.server import create_server


def _find_edge_or_chrome() -> str | None:
    if platform.system() == "Windows":
        candidates = [
            Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
            Path("C:/Program Files/Microsoft/Edge/Application/msedge.exe"),
            Path("C:/Program Files/Google/Chrome/Application/chrome.exe"),
            Path("C:/Program Files (x86)/Google/Chrome/Application/chrome.exe"),
        ]
        for c in candidates:
            if c.exists():
                return str(c)
    return shutil.which("msedge") or shutil.which("google-chrome") or shutil.which("chromium")


def launch_desktop_app(
    host: str = "127.0.0.1",
    port: int = 8765,
    workspace_root: Path | None = None,
    headless_server: bool = False,
) -> None:
    """Start ProbePilot local server and open a standalone desktop window (no browser tabs/address bar)."""
    root = (workspace_root or Path.cwd()).resolve()
    httpd = create_server(host=host, port=port, workspace_root=root)
    url = f"http://{host}:{port}"

    if headless_server:
        print(f"ProbePilot Desktop Server listening at {url}", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return

    server_thread = threading.Thread(target=httpd.serve_forever, name="probepilot-http", daemon=True)
    server_thread.start()
    time.sleep(0.25)

    # Prefer native Edge/Chrome --app standalone desktop window (frameless chrome, zero address bar)
    app_browser = _find_edge_or_chrome()
    if app_browser:
        profile_dir = root / ".probepilot_profile"
        profile_dir.mkdir(exist_ok=True)
        print(f"ProbePilot（智测领航）独立桌面窗口已启动：{url}", flush=True)
        proc = subprocess.Popen(
            [
                app_browser,
                f"--app={url}",
                "--window-size=1440,900",
                f"--user-data-dir={profile_dir}",
                "--disable-features=msEdgeSidebarV2",
            ]
        )
        try:
            proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
        finally:
            httpd.shutdown()
            httpd.server_close()
        return

    # Fallback: pywebview if installed, else default browser
    try:
        import webview  # type: ignore

        webview.create_window("ProbePilot（智测领航）— AI 硬件调试副驾", url, width=1440, height=900)
        webview.start()
    except Exception:
        print(f"ProbePilot 工作台已启动：{url}", flush=True)
        webbrowser.open(url)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
    finally:
        httpd.shutdown()
        httpd.server_close()
