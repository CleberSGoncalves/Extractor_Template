"""Entrypoint Desktop Standalone do Extractor Template (FastAPI privado 127.0.0.1 + PyWebView)."""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
from pathlib import Path

# Garante raiz do projeto no sys.path em modo fonte
if not getattr(sys, "frozen", False):
    ROOT = Path(__file__).resolve().parent.parent
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

import uvicorn

from app.api.server import create_app
from app.version import APP_NAME, APP_VERSION, ORGANIZATION


def find_free_port(preferred: int = 18745) -> int:
    for port in [preferred] + list(range(preferred + 1, preferred + 40)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_for_server(port: int, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _ensure_stdio_for_noconsole() -> None:
    """Blindagem para PyInstaller --noconsole: impede sys.stdout/stderr None (quebra do Uvicorn isatty)."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        from app.version import get_app_dir

        log_dir = get_app_dir() / "data" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = open(log_dir / "runtime_stdio.log", "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh
        if sys.stderr is None:
            sys.stderr = fh
    except Exception:
        devnull = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = devnull
        if sys.stderr is None:
            sys.stderr = devnull


def run_desktop(headless: bool = False, port: int = 0) -> None:
    _ensure_stdio_for_noconsole()
    chosen_port = port if port > 0 else find_free_port()
    fastapi_app = create_app()

    server_config = uvicorn.Config(
        fastapi_app,
        host="127.0.0.1",
        port=chosen_port,
        log_level="warning",
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(server_config)

    if headless:
        print(f"[{APP_NAME} v{APP_VERSION}] Modo headless ativo em http://127.0.0.1:{chosen_port}")
        server.run()
        return

    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()
    wait_for_server(chosen_port, timeout=12.0)

    # Checagem silenciosa de atualizações no startup se habilitado
    ctx = fastapi_app.state.ctx
    if ctx.config.get_settings().get("updater", {}).get("check_on_startup", True):
        threading.Thread(target=ctx.updater.check_for_updates, daemon=True).start()

    try:
        import webview
    except Exception:
        # Fallback caso PyWebView não esteja disponível
        import webbrowser

        url = f"http://127.0.0.1:{chosen_port}"
        webbrowser.open(url)
        server_thread.join()
        return

    window_title = f"{APP_NAME} v{APP_VERSION} — {ORGANIZATION}"
    window = webview.create_window(
        title=window_title,
        url=f"http://127.0.0.1:{chosen_port}",
        width=1360,
        height=840,
        min_size=(1024, 660),
        maximized=True,
        background_color="#070B14",
        text_select=True,
    )

    def pick_local_video():
        result = window.create_file_dialog(
            webview.FileDialog.OPEN,
            allow_multiple=False,
            file_types=(
                "Vídeos (*.mp4;*.mkv;*.avi;*.mov;*.ts;*.m4v;*.wmv;*.webm)",
                "Todos os arquivos (*.*)",
            ),
        )
        if result and len(result) > 0:
            return str(result[0])
        return None

    def pick_multi_local_videos():
        result = window.create_file_dialog(
            webview.FileDialog.OPEN,
            allow_multiple=True,
            file_types=(
                "Vídeos (*.mp4;*.mkv;*.avi;*.mov;*.ts;*.m4v;*.wmv;*.webm)",
                "Todos os arquivos (*.*)",
            ),
        )
        return [str(p) for p in (result or [])]

    def pick_save_file(default_name: str, file_types: tuple = ("Todos os arquivos (*.*)",)):
        result = window.create_file_dialog(
            webview.FileDialog.SAVE,
            save_filename=default_name,
            file_types=file_types,
        )
        if isinstance(result, (list, tuple)):
            return str(result[0]) if result else None
        return str(result) if result else None

    ctx.native_file_picker = pick_local_video
    ctx.native_multi_file_picker = pick_multi_local_videos
    ctx.native_save_file_picker = pick_save_file

    try:
        webview.start(gui="edgechromium", debug=False)
    except Exception:
        webview.start(debug=False)
    finally:
        server.should_exit = True
        os._exit(0)


def main() -> None:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} — {ORGANIZATION}")
    parser.add_argument("--headless", action="store_true", help="Roda apenas o servidor local (para testes E2E)")
    parser.add_argument("--port", type=int, default=0, help="Porta fixa em 127.0.0.1")
    args = parser.parse_args()
    run_desktop(headless=args.headless, port=args.port)


if __name__ == "__main__":
    main()
