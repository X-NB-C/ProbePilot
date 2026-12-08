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


def _is_probepilot_running(host: str, port: int) -> bool:
    import urllib.request

    try:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with op.open(f"http://{host}:{port}/api/status", timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def launch_desktop_app(
    host: str = "127.0.0.1",
    port: int = 8765,
    workspace_root: Path | None = None,
    headless_server: bool = False,
) -> None:
    """Start ProbePilot local server and open a standalone desktop window (no browser tabs/address bar)."""
    root = (workspace_root or Path.cwd()).resolve()

    httpd = None
    actual_port = port
    if not headless_server and _is_probepilot_running(host, port):
        # Reuse existing running ProbePilot backend cleanly instead of failing with WinError 10048
        url = f"http://{host}:{port}"
    else:
        for candidate_port in range(port, port + 20):
            try:
                httpd = create_server(host=host, port=candidate_port, workspace_root=root)
                actual_port = candidate_port
                break
            except OSError:
                continue
        if httpd is None:
            raise OSError(f"Ports {port}-{port + 19} are all busy.")
        url = f"http://{host}:{actual_port}"

    if headless_server:
        assert httpd is not None
        print(f"ProbePilot Desktop Server listening at {url}", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return

    if httpd is not None:
        server_thread = threading.Thread(target=httpd.serve_forever, name="probepilot-http", daemon=True)
        server_thread.start()
        time.sleep(0.25)

    # Prefer native Edge/Chrome --app standalone desktop window (frameless chrome, zero address bar)
    app_browser = _find_edge_or_chrome()
    if app_browser:
        profile_dir = root / ".probepilot_profile"
        profile_dir.mkdir(exist_ok=True)
        print(f"ProbePilot Desktop Window launched: {url}", flush=True)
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
            if httpd is not None:
                httpd.shutdown()
                httpd.server_close()
        return

    # Fallback: pywebview if installed, else default browser
    try:
        import webview  # type: ignore

        webview.create_window("ProbePilot - AI Hardware Debug Copilot", url, width=1440, height=900)
        webview.start()
    except Exception:
        print(f"ProbePilot Workbench running at: {url}", flush=True)
        webbrowser.open(url)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
