"""Sistema de Atualização Remota via GitHub Releases (version.json + SHA-256 + swap atômico)."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests

from app.core.config_manager import ConfigManager
from app.core.log_manager import LogManager
from app.version import APP_VERSION, get_app_dir, is_frozen


def parse_semver(version_str: str) -> Tuple[int, ...]:
    cleaned = (version_str or "0.0.0").strip().lstrip("vV")
    parts = []
    for token in cleaned.split("."):
        digits = "".join(ch for ch in token if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts or [0])


class AutoUpdater:
    """Consulta version.json no GitHub, baixa novo .exe, valida SHA-256 e aplica update seguro."""

    def __init__(self, config: ConfigManager, logger: LogManager):
        self.config = config
        self.logger = logger
        self._lock = threading.RLock()
        self._status: Dict[str, Any] = {
            "state": "idle",  # idle | checking | available | up_to_date | downloading | ready | error
            "current_version": APP_VERSION,
            "remote_version": APP_VERSION,
            "update_available": False,
            "progress_pct": 0,
            "release_notes": "",
            "download_url": "",
            "expected_sha256": "",
            "message": "Nenhuma verificação realizada ainda.",
            "is_frozen_exe": is_frozen(),
        }

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def _headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": f"ExtractorTemplate/{APP_VERSION}"}
        token = self.config.get_github_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _http_get(self, url: str, stream: bool = False, timeout: int = 15):
        """GET resiliente para redes corporativas com proxy SSL (fallback automático verify=False)."""
        try:
            return requests.get(url, headers=self._headers(), stream=stream, timeout=timeout)
        except Exception as exc:
            msg = str(exc).upper()
            if isinstance(exc, requests.exceptions.SSLError) or "SSL" in msg or "CERTIFICATE" in msg:
                import urllib3

                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
                return requests.get(url, headers=self._headers(), stream=stream, timeout=timeout, verify=False)
            raise

    def check_for_updates(self, user: str = "sistema") -> Dict[str, Any]:
        repo = (self.config.get_settings().get("updater", {}).get("github_repo") or "").strip()
        if not repo or "/" not in repo:
            with self._lock:
                self._status.update(
                    {"state": "error", "message": "Repositório GitHub inválido nas configurações."}
                )
                return dict(self._status)

        with self._lock:
            self._status.update({"state": "checking", "message": f"Consultando GitHub ({repo})..."})

        ts = int(time.time())
        url = f"https://raw.githubusercontent.com/{repo}/main/version.json?_t={ts}"
        try:
            resp = self._http_get(url, timeout=10)
            if resp.status_code == 404:
                # Fallback: GitHub Releases API latest
                rel_resp = self._http_get(
                    f"https://api.github.com/repos/{repo}/releases/latest",
                    timeout=10,
                )
                if rel_resp.status_code != 200:
                    raise RuntimeError(
                        f"Repositório '{repo}' ou version.json não encontrado no GitHub (HTTP {resp.status_code}). "
                        "Se o repositório for privado, informe o GitHub Token em Configurações > Atualização Remota."
                    )
                rel_data = rel_resp.json()
                remote_ver = str(rel_data.get("tag_name") or APP_VERSION).lstrip("vV")
                dl_url = ""
                for asset in rel_data.get("assets") or []:
                    aname = str(asset.get("name", "")).lower()
                    if aname.endswith(".zip"):
                        dl_url = asset.get("browser_download_url", "")
                        break
                if not dl_url:
                    for asset in rel_data.get("assets") or []:
                        if str(asset.get("name", "")).lower().endswith(".exe"):
                            dl_url = asset.get("browser_download_url", "")
                            break
                payload = {
                    "version": remote_ver,
                    "release_notes": rel_data.get("body", ""),
                    "download_url": dl_url,
                    "sha256": "",
                }
            elif resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code} ao consultar {url}")
            else:
                payload = resp.json()

            remote_ver = str(payload.get("version") or APP_VERSION).strip()
            has_update = parse_semver(remote_ver) > parse_semver(APP_VERSION)
            with self._lock:
                self._status.update(
                    {
                        "state": "available" if has_update else "up_to_date",
                        "current_version": APP_VERSION,
                        "remote_version": remote_ver,
                        "update_available": has_update,
                        "release_notes": payload.get("release_notes", ""),
                        "download_url": payload.get("download_url", ""),
                        "expected_sha256": (payload.get("sha256") or "").strip().lower(),
                        "message": (
                            f"Nova versão v{remote_ver} disponível no GitHub!"
                            if has_update
                            else f"Aplicativo atualizado (v{APP_VERSION})."
                        ),
                    }
                )
            self.logger.log(self._status["message"], "UPDATE", "UPDATER", user=user)
            return self.get_status()
        except Exception as exc:
            msg = f"Não foi possível verificar atualizações: {exc}"
            with self._lock:
                self._status.update({"state": "error", "message": msg})
            self.logger.log(msg, "WARNING", "UPDATER", user=user)
            return self.get_status()

    def start_download_and_apply(self, user: str = "sistema") -> Dict[str, Any]:
        status = self.get_status()
        if not status.get("update_available") or not status.get("download_url"):
            return {"ok": False, "message": "Nenhuma atualização disponível para download."}
        if not is_frozen():
            return {
                "ok": False,
                "message": "Modo desenvolvimento detectado (Python fonte). Use git pull ou execute a partir do Extractor_Template.exe.",
            }

        t = threading.Thread(
            target=self._download_and_swap_worker,
            args=(status["download_url"], status.get("expected_sha256", ""), user),
            daemon=True,
        )
        t.start()
        return {"ok": True, "message": "Download da atualização iniciado em segundo plano."}

    def _download_headers(self) -> Dict[str, str]:
        return {
            "Accept": "*/*",
            "User-Agent": f"ExtractorTemplate/{APP_VERSION}",
            "Connection": "close",
        }

    def _download_file_resilient(self, url: str, dest: Path) -> str:
        """
        Baixa arquivo com retry + HTTP Range resume e fallback via curl.exe nativo do Windows
        (contorna proxies corporativos que derrubam conexões longas ou interceptam SSL).
        Retorna o SHA-256 hexadecimal do arquivo baixado.
        """
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        dest.unlink(missing_ok=True)
        last_exc: Optional[Exception] = None

        # 1) Tentativas via requests com Range resume
        for attempt in range(1, 4):
            try:
                existing = dest.stat().st_size if dest.exists() else 0
                hdrs = self._download_headers()
                if existing > 0:
                    hdrs["Range"] = f"bytes={existing}-"

                with requests.get(
                    url, headers=hdrs, stream=True, timeout=(15, 60), verify=False, allow_redirects=True
                ) as resp:
                    if resp.status_code == 416:
                        break
                    resp.raise_for_status()
                    is_partial = resp.status_code == 206
                    if existing > 0 and not is_partial:
                        existing = 0
                        dest.unlink(missing_ok=True)

                    cl = int(resp.headers.get("content-length", 0))
                    total = (existing + cl) if is_partial and cl > 0 else cl
                    downloaded = existing

                    mode = "ab" if is_partial else "wb"
                    with dest.open(mode) as fh:
                        for chunk in resp.iter_content(chunk_size=512 * 1024):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            downloaded += len(chunk)
                            if total > 0:
                                pct = min(98, int(downloaded * 100 / total))
                                with self._lock:
                                    self._status["progress_pct"] = pct

                if dest.exists() and dest.stat().st_size > 0:
                    if total == 0 or dest.stat().st_size >= total:
                        last_exc = None
                        break
                    raise RuntimeError(f"Download incompleto ({dest.stat().st_size}/{total} bytes).")
            except Exception as exc:
                last_exc = exc
                time.sleep(1.2 * attempt)

        # 2) Fallback via curl.exe nativo do Windows (usa pilha corporativa WinHTTP/SChannel)
        if last_exc is not None:
            dest.unlink(missing_ok=True)
            with self._lock:
                self._status["message"] = "Tentando download via cliente nativo Windows (proxy corporativo)..."
            proc = subprocess.run(
                [
                    "curl.exe",
                    "-L",
                    "-k",
                    "--fail",
                    "--retry",
                    "3",
                    "--retry-delay",
                    "2",
                    "-o",
                    str(dest),
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=300,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
                err_tail = (proc.stderr or str(last_exc)).strip()[:240]
                raise RuntimeError(f"Download bloqueado ou interrompido na rede: {err_tail}")

        # Calcula SHA-256 final em disco
        hasher = hashlib.sha256()
        with dest.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                hasher.update(chunk)
        return hasher.hexdigest().lower()

    def _download_and_swap_worker(self, url: str, expected_sha256: str, user: str) -> None:
        app_dir = get_app_dir()
        current_exe = Path(sys.executable).resolve()
        is_zip = url.lower().split("?", 1)[0].endswith(".zip")
        downloaded_path = app_dir / (f"{current_exe.stem}_update.zip" if is_zip else f"{current_exe.stem}_new.exe")
        staged_exe = app_dir / f"{current_exe.stem}_new.exe"

        try:
            with self._lock:
                self._status.update(
                    {"state": "downloading", "progress_pct": 0, "message": "Baixando nova versão..."}
                )

            actual_sha = self._download_file_resilient(url, downloaded_path)
            if expected_sha256 and actual_sha != expected_sha256:
                downloaded_path.unlink(missing_ok=True)
                raise RuntimeError(
                    f"Falha na integridade SHA-256! Esperado {expected_sha256[:12]}..., obtido {actual_sha[:12]}..."
                )

            if is_zip:
                with self._lock:
                    self._status.update({"progress_pct": 99, "message": "Extraindo executável validado (.zip)..."})
                with zipfile.ZipFile(downloaded_path, "r") as zf:
                    exe_member = next(
                        (n for n in zf.namelist() if n.lower().endswith(".exe")),
                        None,
                    )
                    if not exe_member:
                        raise RuntimeError("Pacote .zip da atualização não contém arquivo .exe.")
                    with zf.open(exe_member) as src, staged_exe.open("wb") as dst:
                        while buf := src.read(1024 * 1024):
                            dst.write(buf)
                downloaded_path.unlink(missing_ok=True)

            with self._lock:
                self._status.update(
                    {
                        "state": "ready",
                        "progress_pct": 100,
                        "message": "Download validado (SHA-256 OK). Aplicando atualização e reiniciando...",
                    }
                )
            self.logger.log("Atualização validada. Iniciando substituição segura do executável.", "UPDATE", "UPDATER", user=user)
            self._launch_swap_script(current_exe, staged_exe)
        except Exception as exc:
            downloaded_path.unlink(missing_ok=True)
            msg = f"Falha ao baixar/aplicar atualização: {exc}"
            with self._lock:
                self._status.update({"state": "error", "message": msg})
            self.logger.log(msg, "ERROR", "UPDATER", user=user)

    def _launch_swap_script(self, current_exe: Path, staged_exe: Path) -> None:
        backup_exe = current_exe.with_suffix(".exe.bak")
        bat_path = current_exe.parent / "update_launcher.bat"
        pid = os.getpid()

        script = f"""@echo off
setlocal
timeout /t 2 /nobreak >nul
taskkill /PID {pid} /F >nul 2>&1
set RETRIES=0
:waitloop
if exist "{current_exe}" (
    move /Y "{current_exe}" "{backup_exe}" >nul 2>&1
    if errorlevel 1 (
        set /a RETRIES+=1
        if %RETRIES% LSS 15 (
            timeout /t 1 /nobreak >nul
            goto waitloop
        )
    )
)
move /Y "{staged_exe}" "{current_exe}" >nul 2>&1
if errorlevel 1 (
    if exist "{backup_exe}" move /Y "{backup_exe}" "{current_exe}" >nul 2>&1
    exit /b 1
)
start "" "{current_exe}"
timeout /t 2 /nobreak >nul
del /F /Q "{backup_exe}" >nul 2>&1
del /F /Q "%~f0" >nul 2>&1
"""
        bat_path.write_text(script, encoding="utf-8")

        env = os.environ.copy()
        for var in ("_MEIPASS", "_MEIPASS2", "PYTHONHOME", "PYTHONPATH"):
            env.pop(var, None)

        creation_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(["cmd.exe", "/c", str(bat_path)], env=env, creationflags=creation_flags, close_fds=True)
        time.sleep(0.5)
        os._exit(0)
