"""Windows desktop shell launcher for FrameVault v2.0.

Starts the local FastAPI engine on an ephemeral localhost port and opens it inside
a native Windows desktop window:
1. PyWebView (Edge WebView2 native desktop window — zero browser chrome, zero terminal).
2. Fallback on Windows: Microsoft Edge chromeless --app mode with dedicated profile
   and process-wait so the backend stays alive until the user closes the app window.
"""

from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
import webbrowser
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.core.config import AppPaths


def _ensure_safe_stdio() -> Path | None:
    """Redirect None stdout/stderr in PyInstaller console=False builds to a log file.

    Without this, uvicorn and standard libraries calling sys.stderr.isatty() crash
    silently in windowless Windows .exe builds.
    """
    log_file: Path | None = None
    try:
        paths = AppPaths()
        paths.ensure_dirs()
        log_file = paths.logs_dir / "startup.log"
    except Exception:
        log_file = None

    if sys.stdout is None or sys.stderr is None:
        target = str(log_file) if log_file else os.devnull
        try:
            stream = open(target, "a", encoding="utf-8", buffering=1)
        except Exception:
            stream = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream
    return log_file


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_server(url: str, timeout: float = 15.0) -> bool:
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
            background_color="#0c0d10",
        )
        webview.start()
        return
    except Exception:
        pass

    # Fallback on Windows: native Edge WebView chromeless app mode (wait until window closes)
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
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass


def main() -> None:
    log_file = _ensure_safe_stdio()
    if log_file:
        logging.basicConfig(
            filename=str(log_file),
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
        )

    try:
        import uvicorn
        from backend.api.server import create_app

        port = int(os.environ.get("FRAMEVAULT_PORT", _find_free_port()))
        app = create_app()
        # log_config=None is mandatory for PyInstaller console=False builds on Windows
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_config=None,
            access_log=False,
        )
        server = uvicorn.Server(config)

        def _run_server() -> None:
            try:
                server.run()
            except Exception:
                logging.error("Uvicorn server crashed:\n%s", traceback.format_exc())

        thread = threading.Thread(target=_run_server, daemon=True)
        thread.start()

        url = f"http://127.0.0.1:{port}"
        _wait_for_server(url)

        if os.environ.get("FRAMEVAULT_HEADLESS") == "1":
            logging.info("FrameVault headless server listening at %s", url)
            try:
                while thread.is_alive():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                server.should_exit = True
        else:
            _launch_native_window(url)
            server.should_exit = True
    except Exception:
        logging.error("Fatal startup error:\n%s", traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
