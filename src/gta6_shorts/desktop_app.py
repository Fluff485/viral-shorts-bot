from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

logger = logging.getLogger(__name__)


def _install_win32_headless_subprocess_guard() -> None:
    """Prevent ANY child console process (ffmpeg, yt-dlp, imageio_ffmpeg, netsh) from flashing
    blank terminal windows when running inside pythonw.exe, and guard None stdio streams.
    """
    if sys.platform != "win32":
        return

    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    orig_popen_init = subprocess.Popen.__init__
    if getattr(orig_popen_init, "_vsb_patched", False):
        return

    def _patched_popen_init(self: subprocess.Popen, *args: object, **kwargs: object) -> None:  # type: ignore[type-arg]
        flags = int(kwargs.get("creationflags") or 0)  # type: ignore[arg-type]
        kwargs["creationflags"] = flags | create_no_window
        orig_popen_init(self, *args, **kwargs)

    _patched_popen_init._vsb_patched = True  # type: ignore[attr-defined]
    subprocess.Popen.__init__ = _patched_popen_init  # type: ignore[method-assign]


def _configure_desktop_logging() -> None:
    """Safe logging setup when launched under pythonw.exe (where sys.stderr may be None)."""
    log_path = Path(__file__).resolve().parents[2] / "data" / "desktop_app.log"
    handlers: list[logging.Handler] = []
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    except OSError:
        pass
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        handlers=handlers or [logging.NullHandler()],
        force=True,
    )


def launch_desktop_app(
    *,
    env_file: Path | None = None,
    host: str = "0.0.0.0",
    port: int = 8787,
    pin: str | None = None,
    use_browser_fallback: bool = False,
) -> int:
    """Start the local bot API server (accessible to Desktop & Android APK) and open the native window."""
    _install_win32_headless_subprocess_guard()

    from gta6_shorts.dashboard_server import (
        _is_our_dashboard_running,
        create_dashboard_server,
        detect_lan_ips,
    )

    server = None
    active_port = port

    if _is_our_dashboard_running(port):
        logger.info("Existing Viral Shorts Dashboard server detected on port %d; connecting window.", port)
    else:
        last_exc: Exception | None = None
        for candidate_port in range(port, port + 25):
            if _is_our_dashboard_running(candidate_port):
                active_port = candidate_port
                server = None
                break
            try:
                server, ctx = create_dashboard_server(
                    env_file=env_file, host=host, port=candidate_port, pin=pin
                )
                active_port = ctx.port
                break
            except OSError as exc:
                logger.warning("Port %d unavailable (%s); trying next port...", candidate_port, exc)
                last_exc = exc
        else:
            raise RuntimeError(f"Could not bind any dashboard port starting at {port}: {last_exc}")

    if server is not None:
        srv_thread = threading.Thread(target=server.serve_forever, name="dashboard-http", daemon=True)
        srv_thread.start()
        for _ in range(20):
            if _is_our_dashboard_running(active_port):
                break
            time.sleep(0.05)
        for ip in detect_lan_ips():
            logger.info("Android APK LAN URL: http://%s:%d", ip, active_port)

    url = f"http://127.0.0.1:{active_port}/?client=desktop"

    if use_browser_fallback:
        webbrowser.open(url)
        if server is not None:
            try:
                while True:
                    time.sleep(1.0)
            except KeyboardInterrupt:
                server.shutdown()
                server.server_close()
        return 0

    try:
        import webview  # type: ignore[import-untyped]
    except ImportError:
        logger.warning("pywebview is not installed; opening dashboard in default browser instead.")
        webbrowser.open(url)
        if server is not None:
            try:
                while True:
                    time.sleep(1.0)
            except KeyboardInterrupt:
                server.shutdown()
                server.server_close()
        return 0

    window = webview.create_window(
        title="Viral Shorts Bot — Command Center",
        url=url,
        width=1380,
        height=880,
        min_size=(960, 640),
        background_color="#0B0E14",
        resizable=True,
    )

    def _on_closed() -> None:
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass

    window.events.closed += _on_closed
    try:
        webview.start(gui="edgechromium" if sys.platform == "win32" else None, debug=False)
    finally:
        _on_closed()
    return 0


if __name__ == "__main__":
    _install_win32_headless_subprocess_guard()
    _configure_desktop_logging()
    sys.exit(launch_desktop_app())
