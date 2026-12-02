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


CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)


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
            "downloaded_mb": 0.0,
            "total_mb": 0.0,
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
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
            "User-Agent": CHROME_UA,
            "Cache-Control": "no-cache",
        }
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
                    if aname.endswith(".exe"):
                        dl_url = asset.get("browser_download_url", "")
                        break
                if not dl_url:
                    for asset in rel_data.get("assets") or []:
                        if str(asset.get("name", "")).lower().endswith(".zip"):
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
        with self._lock:
            if self._status.get("state") == "downloading":
                return {
                    "ok": True,
                    "already_running": True,
                    "message": self._status.get("message") or "Download já está em andamento...",
                    "status": dict(self._status),
                }
            if not self._status.get("update_available") or not self._status.get("download_url"):
                return {"ok": False, "message": "Nenhuma atualização disponível para download.", "status": dict(self._status)}
            if not is_frozen():
                return {
                    "ok": False,
                    "message": "Modo desenvolvimento detectado (Python fonte). Use git pull ou execute a partir do Extractor_Template.exe.",
                    "status": dict(self._status),
                }

            dl_url = self._status["download_url"]
            expected_sha = self._status.get("expected_sha256", "")
            # Marca state='downloading' SINCRONAMENTE antes de responder (elimina race condition do polling na UI!)
            self._status.update(
                {
                    "state": "downloading",
                    "progress_pct": 1,
                    "downloaded_mb": 0.0,
                    "total_mb": 0.0,
                    "message": "Conectando ao GitHub Releases para baixar a atualização...",
                }
            )
            snap = dict(self._status)

        t = threading.Thread(
            target=self._download_and_swap_worker,
            args=(dl_url, expected_sha, user),
            daemon=True,
        )
        t.start()
        return {"ok": True, "message": "Download da atualização iniciado!", "status": snap}

    def _download_headers(self) -> Dict[str, str]:
        # Exatamente o padrão comprovado na rede corporativa Grupo IBOPE (Monitor_Esportes/modules/auto_updater.py)
        return {
            "User-Agent": CHROME_UA,
            "Accept": "application/octet-stream,application/vnd.github.v3+json,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        }

    def _download_file_resilient(self, url: str, dest: Path) -> str:
        """
        Baixa atualização seguindo exatamente o padrão comprovado do Monitor_Esportes:
        1) requests.get(..., stream=True, verify=False, timeout=600, allow_redirects=True) com headers Chrome limpos;
        2) Fallback PowerShell/.NET WebClient (herda proxy corporativo PAC/NTLM do Windows);
        3) Fallback curl.exe -sS -L -k --fail com User-Agent Chrome.
        Retorna o SHA-256 hexadecimal do arquivo baixado.
        """
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        dest.unlink(missing_ok=True)
        last_exc: Optional[Exception] = None

        # 1) Método principal idêntico ao Monitor_Esportes (stream 1 MB, verify=False, timeout=600)
        for attempt in range(1, 3):
            try:
                dest.unlink(missing_ok=True)
                with self._lock:
                    self._status["message"] = (
                        "Baixando nova versão do GitHub..."
                        if attempt == 1
                        else f"Reconectando download (tentativa {attempt}/2)..."
                    )

                with requests.get(
                    url,
                    headers=self._download_headers(),
                    stream=True,
                    verify=False,
                    timeout=600,
                    allow_redirects=True,
                ) as resp:
                    resp.raise_for_status()
                    total = int(resp.headers.get("content-length", 0) or 0)
                    total_mb = round(total / (1024 * 1024), 1) if total > 0 else 0.0
                    downloaded = 0
                    with dest.open("wb") as fh:
                        for chunk in resp.iter_content(chunk_size=1024 * 1024):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            downloaded += len(chunk)
                            dl_mb = round(downloaded / (1024 * 1024), 1)
                            if total > 0:
                                pct = min(98, max(1, int(downloaded * 100 / total)))
                                msg = f"Baixando atualização... {pct}% ({dl_mb:.1f} / {total_mb:.1f} MB)"
                            else:
                                pct = min(95, max(5, int(dl_mb)))
                                msg = f"Baixando atualização... {dl_mb:.1f} MB"
                            with self._lock:
                                self._status["progress_pct"] = pct
                                self._status["downloaded_mb"] = dl_mb
                                self._status["total_mb"] = total_mb
                                self._status["message"] = msg

                if dest.exists() and dest.stat().st_size > 0:
                    if total == 0 or dest.stat().st_size >= total:
                        last_exc = None
                        break
                    raise RuntimeError(f"Download incompleto ({dest.stat().st_size}/{total} bytes).")
                raise RuntimeError("Arquivo baixado vazio (0 bytes).")
            except Exception as exc:
                last_exc = exc
                time.sleep(1.5 * attempt)

        # 2) Fallback via .NET WebClient (herda proxy corporativo PAC/NTLM e credenciais Windows do usuário)
        if last_exc is not None:
            dest.unlink(missing_ok=True)
            with self._lock:
                self._status["message"] = "Tentando download via pilha corporativa do Windows (.NET/WinHTTP)..."
            ps_script = (
                "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; "
                "[System.Net.ServicePointManager]::ServerCertificateValidationCallback = {$true}; "
                "$wc = New-Object System.Net.WebClient; "
                "$wc.Proxy = [System.Net.WebRequest]::GetSystemWebProxy(); "
                "$wc.Proxy.Credentials = [System.Net.CredentialCache]::DefaultNetworkCredentials; "
                f"$wc.Headers.Add('User-Agent', '{CHROME_UA}'); "
                f"$wc.DownloadFile('{url}', '{str(dest)}')"
            )
            proc_ps = subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=360,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc_ps.returncode == 0 and dest.exists() and dest.stat().st_size > 0:
                last_exc = None
            else:
                last_exc = RuntimeError((proc_ps.stderr or proc_ps.stdout or str(last_exc)).strip()[:240])

        # 3) Fallback final via curl.exe silencioso (-sS) com User-Agent Chrome
        if last_exc is not None:
            dest.unlink(missing_ok=True)
            with self._lock:
                self._status["message"] = "Tentando download alternativo via curl (Chrome UA)..."
            proc = subprocess.run(
                [
                    "curl.exe",
                    "-sS",
                    "-L",
                    "-k",
                    "--fail",
                    "-A",
                    CHROME_UA,
                    "--retry",
                    "2",
                    "-o",
                    str(dest),
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=360,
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
                    {
                        "state": "downloading",
                        "progress_pct": max(1, int(self._status.get("progress_pct", 1))),
                        "message": "Baixando nova versão...",
                    }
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

            # Garante que o arquivo baixado é realmente um executável Windows válido (cabeçalho PE 'MZ')
            with staged_exe.open("rb") as fh:
                magic = fh.read(2)
            if magic != b"MZ":
                staged_exe.unlink(missing_ok=True)
                raise RuntimeError("Arquivo baixado não é um executável Windows válido (possível bloqueio/página HTML do proxy).")

            with self._lock:
                self._status.update(
                    {
                        "state": "ready",
                        "progress_pct": 100,
                        "message": "Download concluído e validado! Substituindo executável e reiniciando...",
                    }
                )
            self.logger.log("Atualização validada. Iniciando substituição segura do executável.", "UPDATE", "UPDATER", user=user)
            # Dá tempo para o polling da UI exibir 100% antes de encerrar
            time.sleep(0.8)
            self._launch_swap_script(current_exe, staged_exe)
        except Exception as exc:
            downloaded_path.unlink(missing_ok=True)
            if staged_exe != downloaded_path:
                staged_exe.unlink(missing_ok=True)
            msg = f"Falha ao baixar/aplicar atualização: {exc}"
            with self._lock:
                self._status.update({"state": "error", "message": msg})
            self.logger.log(msg, "ERROR", "UPDATER", user=user)

    def _launch_swap_script(self, current_exe: Path, staged_exe: Path) -> None:
        """Swap atômico idêntico ao padrão comprovado do Monitor_Esportes (chcp 65001, tasklist, 30 retries, explorer.exe)."""
        old_exe = current_exe.with_name(f"{current_exe.stem}_old.exe")
        old_exe_name = old_exe.name
        bat_path = current_exe.parent / "update_launcher.bat"
        swap_log = self.config.logs_dir / "update_swap.log"
        exe_name = current_exe.name
        pid = os.getpid()

        script = f"""@echo off
setlocal enabledelayedexpansion
chcp 65001 > NUL

set "_MEIPASS="
set "_MEIPASS2="
set "PYTHONHOME="
set "PYTHONPATH="

echo [AUTO-UPDATE] %DATE% %TIME% - Encerrando PID {pid} ({exe_name})... > "{swap_log}"
timeout /t 3 /nobreak > NUL

if not "{pid}"=="" taskkill /F /PID {pid} > NUL 2>&1
taskkill /F /T /IM "{exe_name}" > NUL 2>&1
timeout /t 2 /nobreak > NUL

set /a pcount=0
:CHECK_PROCESS
tasklist /FI "IMAGENAME eq {exe_name}" 2>NUL | find /I "{exe_name}" > NUL
if "%ERRORLEVEL%"=="0" (
    set /a pcount+=1
    if !pcount! LSS 10 (
        taskkill /F /T /IM "{exe_name}" > NUL 2>&1
        timeout /t 1 /nobreak > NUL
        goto CHECK_PROCESS
    )
)

if exist "{old_exe}" del /f /q /a "{old_exe}" > NUL 2>&1

set /a count=0
:RETRY_SWAP
set /a count+=1

move /y "{current_exe}" "{old_exe}" > NUL 2>&1
if not exist "{current_exe}" goto DO_REPLACE

ren "{current_exe}" "{old_exe_name}" > NUL 2>&1
if not exist "{current_exe}" goto DO_REPLACE

del /f /q /a "{current_exe}" > NUL 2>&1
if not exist "{current_exe}" goto DO_REPLACE

if !count! LSS 30 (
    timeout /t 1 /nobreak > NUL
    goto RETRY_SWAP
)

:DO_REPLACE
echo [AUTO-UPDATE] Substituindo executavel (tentativas=!count!)... >> "{swap_log}"
if exist "{staged_exe}" (
    move /y "{staged_exe}" "{current_exe}" > NUL 2>&1
    if not exist "{current_exe}" (
        copy /y "{staged_exe}" "{current_exe}" > NUL 2>&1
        del /f /q /a "{staged_exe}" > NUL 2>&1
    )
)

if exist "{current_exe}" (
    echo [AUTO-UPDATE] Atualizacao concluida com sucesso! Relancando {exe_name}... >> "{swap_log}"
    if exist "{staged_exe}" del /f /q /a "{staged_exe}" > NUL 2>&1
    if exist "{old_exe}" del /f /q /a "{old_exe}" > NUL 2>&1
    timeout /t 3 /nobreak > NUL
    set "_MEIPASS="
    set "_MEIPASS2="
    set "PYTHONHOME="
    set "PYTHONPATH="
    explorer.exe "{current_exe}"
) else (
    echo [AUTO-UPDATE] ERRO: Falha ao substituir executavel. Restaurando backup... >> "{swap_log}"
    timeout /t 2 /nobreak > NUL
    set "_MEIPASS="
    set "_MEIPASS2="
    set "PYTHONHOME="
    set "PYTHONPATH="
    if exist "{old_exe}" (
        copy /y "{old_exe}" "{current_exe}" > NUL 2>&1
        explorer.exe "{current_exe}"
    ) else if exist "{staged_exe}" (
        copy /y "{staged_exe}" "{current_exe}" > NUL 2>&1
        explorer.exe "{current_exe}"
    )
)

timeout /t 2 /nobreak > NUL
(goto) 2>nul & del /F /Q "%~f0" > NUL 2>&1
"""
        bat_path.write_text(script, encoding="utf-8")

        DETACHED_PROCESS = 0x00000008
        CREATE_NO_WINDOW = 0x08000000
        clean_env = os.environ.copy()
        for var in ("_MEIPASS", "_MEIPASS2", "PYTHONHOME", "PYTHONPATH"):
            clean_env.pop(var, None)
        if "PATH" in clean_env:
            clean_env["PATH"] = os.pathsep.join(p for p in clean_env["PATH"].split(os.pathsep) if "_MEI" not in p)

        subprocess.Popen(
            f'cmd.exe /c "{bat_path}"',
            creationflags=CREATE_NO_WINDOW | DETACHED_PROCESS,
            close_fds=True,
            env=clean_env,
            shell=True,
        )
        time.sleep(0.5)
        os._exit(0)
