"""Windows desktop shell launcher for FrameVault v2.0.

Starts the local FastAPI engine on an ephemeral localhost port and opens it inside
a native Windows desktop window:
1. PyWebView (Edge WebView2 native desktop window — zero browser chrome, zero terminal).
2. Fallback on Windows: Microsoft Edge chromeless --app mode with dedicated profile
   and process-wait so the backend stays alive until the user closes the app window.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.api.server import create_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_server(url: str, timeout: float = 12.0) -> bool:
    deadline = time.time() + timeout
    health_url = f"{url}/api/health"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=0.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def _launch_native_window(url: str) -> None:
    try:
        import webview  # type: ignore

        webview.create_window(
            title="FrameVault",
            url=url,
            width=1440,
            height=900,
            min_size=(1024, 680),
            background_color="#0e0f12",
        )
        webview.start()
        return
    except Exception:
        pass

    # Fallback on Windows: native Edge WebView chromeless app mode (wait until window closes!)
    if sys.platform == "win32":
        edge_candidates = [
            shutil.which("msedge"),
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ]
        for exe in edge_candidates:
            if exe and Path(exe).is_file():
                profile_dir = tempfile.mkdtemp(prefix="framevault_edge_")
                try:
                    proc = subprocess.Popen(
                        [
                            exe,
                            f"--app={url}",
                            "--window-size=1440,900",
                            f"--user-data-dir={profile_dir}",
                            "--no-first-run",
                            "--no-default-browser-check",
                        ]
                    )
                    proc.wait()
                finally:
                    shutil.rmtree(profile_dir, ignore_errors=True)
                return

    webbrowser.open(url)
    # Keep server alive until interrupted if opened in default browser
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass


def main() -> None:
    port = int(os.environ.get("FRAMEVAULT_PORT", _find_free_port()))
    app = create_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    url = f"http://127.0.0.1:{port}"
    _wait_for_server(url)

    if os.environ.get("FRAMEVAULT_HEADLESS") == "1":
        print(f"FrameVault running locally at {url}", flush=True)
        try:
            while thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            server.should_exit = True
    else:
        _launch_native_window(url)
        server.should_exit = True


if __name__ == "__main__":
    main()
