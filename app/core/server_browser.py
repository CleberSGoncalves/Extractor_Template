"""Acesso a servidor de vídeos (SMB/UNC ou diretório de rede) com teste real de permissão."""
from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.core.log_manager import LogManager

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".ts", ".m4v", ".wmv", ".webm", ".mpg", ".mpeg"}


def is_unc_path(path_str: str) -> bool:
    p = (path_str or "").strip()
    return p.startswith("\\\\") or p.startswith("//")


def extract_unc_share(path_str: str) -> Optional[str]:
    """De \\\\server\\share\\sub\\dir retorna \\\\server\\share."""
    norm = (path_str or "").strip().replace("/", "\\")
    if not norm.startswith("\\\\"):
        return None
    parts = [p for p in norm.lstrip("\\").split("\\") if p]
    if len(parts) < 2:
        return None
    return f"\\\\{parts[0]}\\{parts[1]}"


def _try_net_use_connect(share: str, username: str, password: str, domain: str = "") -> Tuple[bool, str]:
    """Conecta ao compartilhamento SMB usando credenciais em RAM (nunca registra senha em logs)."""
    if not share or not username or not password:
        return False, "Credenciais incompletas."
    user_arg = f"{domain}\\{username}" if domain and "\\" not in username and "@" not in username else username
    try:
        proc = subprocess.run(
            ["net", "use", share, password, f"/user:{user_arg}", "/persistent:no"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            return True, "OK"
        err = (proc.stderr or proc.stdout or "").strip()
        # Erro 1219 = já existe sessão aberta no servidor com outro usuário; tentar usar a sessão atual
        if "1219" in err:
            return False, "Já existe uma sessão Windows ativa nesse servidor com outro usuário (Erro 1219)."
        return False, err or f"Código de saída {proc.returncode}"
    except Exception as exc:
        return False, str(exc)


class ServerBrowser:
    """Valida permissões de leitura em pastas de servidor (UNC/rede) e navega pelos vídeos."""

    def __init__(self, logger: LogManager):
        self.logger = logger

    def test_access(
        self,
        server_path: str,
        user_label: str = "usuario",
        session_creds: Optional[Dict[str, str]] = None,
        custom_username: str = "",
        custom_password: str = "",
        domain: str = "GRUPOIBOPE",
    ) -> Dict[str, Any]:
        raw_path = (server_path or "").strip()
        if not raw_path:
            return {
                "ok": False,
                "path": "",
                "message": "Informe o caminho do servidor (ex: \\\\servidor\\pasta_videos).",
            }

        norm_path = os.path.normpath(raw_path)
        auth_note = "sessão Windows atual"

        def _probe() -> Tuple[bool, Dict[str, Any], str]:
            p = Path(norm_path)
            if not p.exists():
                return False, {}, f"Caminho não encontrado ou inacessível: {norm_path}"
            if not p.is_dir():
                return False, {}, f"O caminho informado não é uma pasta: {norm_path}"
            entries = list(os.scandir(norm_path))
            folders = sum(1 for e in entries if e.is_dir())
            videos = sum(
                1 for e in entries if e.is_file() and Path(e.name).suffix.lower() in VIDEO_EXTENSIONS
            )
            return True, {"folders": folders, "videos": videos, "total_entries": len(entries)}, "OK"

        # 1) Primeiro tenta acesso direto (Kerberos/sessão Windows ou pasta local/mapeada)
        try:
            ok, stats, err = _probe()
            if ok:
                msg = (
                    f"Acesso aprovado para '{user_label}' ({auth_note}) — "
                    f"{stats['folders']} pasta(s) e {stats['videos']} vídeo(s) encontrados na raiz."
                )
                self.logger.log(f"Teste de servidor OK: {norm_path} ({msg})", "SUCCESS", "SERVER", user=user_label)
                return {"ok": True, "path": norm_path, "stats": stats, "message": msg}
            first_error = err
        except PermissionError:
            first_error = "Acesso negado pela permissão atual do Windows (PermissionError)."
        except OSError as exc:
            first_error = str(exc)

        # 2) Se for caminho UNC e falhou direto, tenta autenticar via SMB com credencial custom ou da sessão AD
        if is_unc_path(norm_path):
            share = extract_unc_share(norm_path)
            cred_user = custom_username.strip() if custom_username and custom_password else ""
            cred_pass = custom_password if custom_username and custom_password else ""
            cred_dom = domain
            if not cred_user and session_creds:
                cred_user = session_creds.get("username", "")
                cred_pass = session_creds.get("password", "")
                cred_dom = session_creds.get("domain", domain)

            if share and cred_user and cred_pass:
                connected, conn_msg = _try_net_use_connect(share, cred_user, cred_pass, cred_dom)
                if connected:
                    auth_note = f"SMB autenticado como {cred_user}"
                    try:
                        ok, stats, err = _probe()
                        if ok:
                            msg = (
                                f"Acesso aprovado para '{cred_user}' ({auth_note}) — "
                                f"{stats['folders']} pasta(s) e {stats['videos']} vídeo(s) encontrados na raiz."
                            )
                            self.logger.log(
                                f"Teste de servidor OK via SMB: {norm_path}",
                                "SUCCESS",
                                "SERVER",
                                user=user_label,
                            )
                            return {"ok": True, "path": norm_path, "stats": stats, "message": msg}
                        first_error = err
                    except Exception as exc:
                        first_error = str(exc)
                else:
                    first_error = f"{first_error} | Falha na autenticação SMB: {conn_msg}"

        self.logger.log(
            f"Teste de permissão do servidor NEGADO em '{norm_path}': {first_error}",
            "WARNING",
            "SERVER",
            user=user_label,
        )
        return {
            "ok": False,
            "path": norm_path,
            "message": f"Sem permissão ou servidor inacessível: {first_error}",
        }

    def list_directory(
        self,
        root_path: str,
        rel_subpath: str = "",
        search: str = "",
    ) -> Dict[str, Any]:
        """Lista pastas e vídeos dentro da raiz aprovada (protegido contra path traversal)."""
        root = Path(os.path.normpath(root_path)).resolve()
        sub = (rel_subpath or "").strip().lstrip("\\/")
        target = (root / sub).resolve() if sub else root

        # Impede sair da raiz configurada
        try:
            target.relative_to(root)
        except ValueError:
            raise PermissionError("Navegação fora da pasta raiz do servidor não é permitida.")

        if not target.exists() or not target.is_dir():
            raise FileNotFoundError(f"Pasta inacessível: {target}")

        q = (search or "").strip().lower()
        folders: List[Dict[str, Any]] = []
        videos: List[Dict[str, Any]] = []

        for entry in os.scandir(str(target)):
            name = entry.name
            if q and q not in name.lower():
                continue
            try:
                stat = entry.stat()
                mod_str = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
                rel = str(Path(entry.path).resolve().relative_to(root)).replace("\\", "/")
                if entry.is_dir():
                    folders.append(
                        {
                            "name": name,
                            "rel_path": rel,
                            "modified": mod_str,
                        }
                    )
                elif entry.is_file() and Path(name).suffix.lower() in VIDEO_EXTENSIONS:
                    size_mb = round(stat.st_size / (1024 * 1024), 2)
                    videos.append(
                        {
                            "name": name,
                            "rel_path": rel,
                            "full_path": str(Path(entry.path).resolve()),
                            "size_bytes": stat.st_size,
                            "size_mb": size_mb,
                            "modified": mod_str,
                            "ext": Path(name).suffix.lower(),
                        }
                    )
            except OSError:
                continue

        folders.sort(key=lambda x: x["name"].lower())
        videos.sort(key=lambda x: x["modified"], reverse=True)

        current_rel = "" if target == root else str(target.relative_to(root)).replace("\\", "/")
        parent_rel = ""
        if target != root:
            parent = target.parent
            parent_rel = "" if parent == root else str(parent.relative_to(root)).replace("\\", "/")

        return {
            "root": str(root),
            "current_rel": current_rel,
            "parent_rel": parent_rel,
            "can_go_up": target != root,
            "folders": folders,
            "videos": videos,
        }
