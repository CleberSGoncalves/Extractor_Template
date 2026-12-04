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
            "fallback_manifest_url": "",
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
                    "fallback_manifest_url": f"https://raw.githubusercontent.com/{repo}/updates/manifest.json",
                    "sha256": "",
                }
            elif resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code} ao consultar {url}")
            else:
                payload = resp.json()

            remote_ver = str(payload.get("version") or APP_VERSION).strip()
            has_update = parse_semver(remote_ver) > parse_semver(APP_VERSION)
            fallback_manifest = (
                payload.get("fallback_manifest_url")
                or f"https://raw.githubusercontent.com/{repo}/updates/manifest.json"
            )
            with self._lock:
                self._status.update(
                    {
                        "state": "available" if has_update else "up_to_date",
                        "current_version": APP_VERSION,
                        "remote_version": remote_ver,
                        "update_available": has_update,
                        "release_notes": payload.get("release_notes", ""),
                        "download_url": payload.get("download_url", ""),
                        "fallback_manifest_url": fallback_manifest,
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
            fallback_manifest = self._status.get("fallback_manifest_url", "")
            # Marca state='downloading' SINCRONAMENTE antes de responder (elimina race condition do polling na UI!)
            self._status.update(
                {
                    "state": "downloading",
                    "progress_pct": 1,
                    "downloaded_mb": 0.0,
                    "total_mb": 0.0,
                    "message": "Conectando ao GitHub para baixar a atualização...",
                }
            )
            snap = dict(self._status)

        t = threading.Thread(
            target=self._download_and_swap_worker,
            args=(dl_url, expected_sha, user, fallback_manifest),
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

    @staticmethod
    def _file_sha256(path: Path) -> str:
        hasher = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                hasher.update(chunk)
        return hasher.hexdigest().lower()

    @staticmethod
    def _looks_like_html(path: Path) -> bool:
        try:
            head = path.read_bytes()[:64].lstrip().lower()
            return head.startswith(b"<html") or head.startswith(b"<!doctype")
        except Exception:
            return False

    def _download_file_resilient(self, url: str, dest: Path) -> str:
        """
        Baixa atualização tentando múltiplos transportes corporativos:
        1) requests.get(..., stream=True, verify=False, timeout=600) com User-Agent Chrome;
        2) Windows nativo WinINet/urlmon (URLDownloadToFileW — usa proxy PAC e SSO do Edge/Windows);
        3) PowerShell/.NET DefaultWebProxy (PAC/WPAD + DefaultNetworkCredentials + TLS 1.2/1.3);
        4) curl.exe -sS -L -k --fail (com proxy Windows detectado, se houver).
        Preserva todos os erros para diagnóstico completo em Logs.
        """
        import urllib.request
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        dest.unlink(missing_ok=True)
        errors: list[str] = []

        # 1) Método principal (Monitor_Esportes)
        for attempt in range(1, 3):
            try:
                dest.unlink(missing_ok=True)
                with self._lock:
                    self._status["message"] = (
                        "Baixando nova versão do GitHub Releases..."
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

                if dest.exists() and dest.stat().st_size > 0 and not self._looks_like_html(dest):
                    if total == 0 or dest.stat().st_size >= total:
                        return self._file_sha256(dest)
                    raise RuntimeError(f"incompleto ({dest.stat().st_size}/{total} bytes)")
                raise RuntimeError("resposta vazia ou HTML de proxy")
            except Exception as exc:
                err_s = f"requests#{attempt}: {str(exc)[:140]}"
                errors.append(err_s)
                self.logger.log(f"[UPDATER] {err_s}", "WARNING", "UPDATER")
                time.sleep(1.0 * attempt)

        # 2) Windows nativo WinINet (urlmon.dll — herda exatamente proxy PAC/WPAD e sessão SSO do Edge/Windows)
        if os.name == "nt":
            try:
                dest.unlink(missing_ok=True)
                with self._lock:
                    self._status["message"] = "Tentando download via pilha nativa Windows (WinINet/Edge)..."
                import ctypes

                hr = ctypes.windll.urlmon.URLDownloadToFileW(None, str(url), str(dest), 0, None)
                if hr == 0 and dest.exists() and dest.stat().st_size > 1024 and not self._looks_like_html(dest):
                    return self._file_sha256(dest)
                err_s = f"WinINet: hr=0x{hr & 0xFFFFFFFF:08X}"
                errors.append(err_s)
                self.logger.log(f"[UPDATER] {err_s}", "WARNING", "UPDATER")
            except Exception as exc:
                err_s = f"WinINet: {str(exc)[:140]}"
                errors.append(err_s)
                self.logger.log(f"[UPDATER] {err_s}", "WARNING", "UPDATER")

        # 3) Fallback .NET DefaultWebProxy (suporta PAC scripts + Tls12/Tls13 + credenciais AD)
        dest.unlink(missing_ok=True)
        with self._lock:
            self._status["message"] = "Tentando download via .NET DefaultWebProxy (PAC/AD)..."
        ps_script = (
            "$sp = [Net.SecurityProtocolType]::Tls12; "
            "try { $sp = $sp -bor [Net.SecurityProtocolType]::Tls13 } catch {}; "
            "[Net.ServicePointManager]::SecurityProtocol = $sp; "
            "[System.Net.ServicePointManager]::ServerCertificateValidationCallback = {$true}; "
            "$wc = New-Object System.Net.WebClient; "
            "$px = [System.Net.WebRequest]::DefaultWebProxy; "
            "if ($px) { $px.Credentials = [System.Net.CredentialCache]::DefaultNetworkCredentials; $wc.Proxy = $px }; "
            f"$wc.Headers.Add('User-Agent', '{CHROME_UA}'); "
            f"$wc.DownloadFile('{url}', '{str(dest)}')"
        )
        try:
            proc_ps = subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=360,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc_ps.returncode == 0 and dest.exists() and dest.stat().st_size > 1024 and not self._looks_like_html(dest):
                return self._file_sha256(dest)
            err_ps = (proc_ps.stderr or proc_ps.stdout or f"exit={proc_ps.returncode}").strip().splitlines()
            err_s = f"WebClient: {(err_ps[0] if err_ps else 'falhou')[:140]}"
            errors.append(err_s)
            self.logger.log(f"[UPDATER] {err_s}", "WARNING", "UPDATER")
        except Exception as exc:
            err_s = f"WebClient: {str(exc)[:140]}"
            errors.append(err_s)
            self.logger.log(f"[UPDATER] {err_s}", "WARNING", "UPDATER")

        # 4) Fallback curl.exe (repassando proxy do Windows caso exista no Registro)
        dest.unlink(missing_ok=True)
        with self._lock:
            self._status["message"] = "Tentando download alternativo via curl (Chrome UA)..."
        curl_cmd = ["curl.exe", "-sS", "-L", "-k", "--fail", "-A", CHROME_UA, "--retry", "2"]
        try:
            win_proxies = urllib.request.getproxies()
            px_url = win_proxies.get("https") or win_proxies.get("http")
            if px_url:
                curl_cmd.extend(["-x", px_url, "--proxy-anyauth"])
        except Exception:
            pass
        curl_cmd.extend(["-o", str(dest), url])

        proc = subprocess.run(
            curl_cmd,
            capture_output=True,
            text=True,
            timeout=360,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0 and dest.exists() and dest.stat().st_size > 1024 and not self._looks_like_html(dest):
            return self._file_sha256(dest)

        err_curl = f"curl: {(proc.stderr or f'exit={proc.returncode}').strip()[:140]}"
        errors.append(err_curl)
        self.logger.log(f"[UPDATER] {err_curl}", "WARNING", "UPDATER")
        raise RuntimeError(" | ".join(errors[-3:]))

    def _download_from_chunked_manifest(self, manifest_url: str, staged_exe: Path) -> str:
        """
        Fallback corporativo via raw.githubusercontent.com (branch 'updates'):
        baixa o executável em partes pequenas (~22 MB cada, extensão .dat), valida SHA-256 de cada parte
        e remonta o executável final verificando o SHA-256 completo + cabeçalho PE 'MZ'.
        """
        with self._lock:
            self._status["message"] = "Conectando ao espelho corporativo (raw.githubusercontent.com)..."

        ts = int(time.time())
        sep = "&" if "?" in manifest_url else "?"
        m_resp = self._http_get(f"{manifest_url}{sep}_t={ts}", timeout=20)
        if m_resp.status_code != 200:
            raise RuntimeError(f"Espelho raw indisponível (HTTP {m_resp.status_code}).")
        manifest = m_resp.json()
        parts = manifest.get("parts") or []
        if not parts:
            raise RuntimeError("Manifesto do espelho corporativo vazio.")

        total_bytes = int(manifest.get("total_bytes") or sum(int(p.get("size", 0)) for p in parts) or 0)
        total_mb = round(total_bytes / (1024 * 1024), 1) if total_bytes > 0 else 0.0
        downloaded = 0
        tmp_out = staged_exe.with_suffix(".assembling")
        tmp_out.unlink(missing_ok=True)

        try:
            with tmp_out.open("wb") as out_fh:
                for idx, part in enumerate(parts, start=1):
                    purl = part["url"]
                    expected_part_sha = (part.get("sha256") or "").strip().lower()
                    part_ok = False
                    last_part_err = None

                    for attempt in range(1, 4):
                        try:
                            p_sep = "&" if "?" in purl else "?"
                            resp = self._http_get(f"{purl}{p_sep}_t={ts}", stream=True, timeout=180)
                            resp.raise_for_status()
                            buf = bytearray()
                            for chunk in resp.iter_content(chunk_size=512 * 1024):
                                if not chunk:
                                    continue
                                buf.extend(chunk)
                                cur_dl = downloaded + len(buf)
                                dl_mb = round(cur_dl / (1024 * 1024), 1)
                                pct = min(98, max(2, int(cur_dl * 100 / max(1, total_bytes)))) if total_bytes else int(idx * 95 / len(parts))
                                with self._lock:
                                    self._status["progress_pct"] = pct
                                    self._status["downloaded_mb"] = dl_mb
                                    self._status["total_mb"] = total_mb
                                    self._status["message"] = (
                                        f"Baixando via espelho GitHub ({idx}/{len(parts)})... {pct}% ({dl_mb:.1f} / {total_mb:.1f} MB)"
                                    )
                            if expected_part_sha:
                                got_sha = hashlib.sha256(buf).hexdigest().lower()
                                if got_sha != expected_part_sha:
                                    raise RuntimeError(f"SHA-256 inválido na parte {idx}")
                            out_fh.write(buf)
                            downloaded += len(buf)
                            part_ok = True
                            break
                        except Exception as exc:
                            last_part_err = exc
                            time.sleep(1.0 * attempt)

                    if not part_ok:
                        raise RuntimeError(f"Falha na parte {idx}/{len(parts)}: {last_part_err}")

            staged_exe.unlink(missing_ok=True)
            tmp_out.replace(staged_exe)
            exe_sha = (manifest.get("exe_sha256") or "").strip().lower()
            actual_sha = self._file_sha256(staged_exe)
            if exe_sha and actual_sha != exe_sha:
                staged_exe.unlink(missing_ok=True)
                raise RuntimeError("SHA-256 do executável remontado não confere com o manifesto.")
            return actual_sha
        finally:
            tmp_out.unlink(missing_ok=True)

    def _download_and_swap_worker(
        self, url: str, expected_sha256: str, user: str, fallback_manifest_url: str = ""
    ) -> None:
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

            used_mirror = False
            try:
                actual_sha = self._download_file_resilient(url, downloaded_path)
            except Exception as direct_err:
                if fallback_manifest_url:
                    self.logger.log(
                        f"Download direto bloqueado ({direct_err}). Acionando espelho em partes via raw.githubusercontent.com...",
                        "WARNING",
                        "UPDATER",
                        user=user,
                    )
                    actual_sha = self._download_from_chunked_manifest(fallback_manifest_url, staged_exe)
                    used_mirror = True
                    is_zip = False
                else:
                    raise

            if expected_sha256 and actual_sha != expected_sha256:
                downloaded_path.unlink(missing_ok=True)
                staged_exe.unlink(missing_ok=True)
                raise RuntimeError(
                    f"Falha na integridade SHA-256! Esperado {expected_sha256[:12]}..., obtido {actual_sha[:12]}..."
                )

            if is_zip and not used_mirror:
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
