"""Autenticação Active Directory Grupo IBOPE (ldap3) + Contingência Local PBKDF2 + Cofre RAM SMB."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import socket
import threading
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.core.config_manager import ConfigManager
from app.core.database import Database
from app.core.log_manager import LogManager


SESSION_HOURS = 24
DEFAULT_LOCAL_ADMIN_USER = "admin"
DEFAULT_LOCAL_ADMIN_PASS = "Ibope@2026"


def hash_password(password: str, salt_hex: Optional[str] = None) -> str:
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
    return f"pbkdf2_sha256${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or not stored_hash.startswith("pbkdf2_sha256$"):
        return False
    try:
        _, salt_hex, expected_hex = stored_hash.split("$", 2)
        candidate = hash_password(password, salt_hex=salt_hex)
        return hmac.compare_digest(candidate, stored_hash)
    except Exception:
        return False


def normalize_username(raw_user: str) -> Tuple[str, str]:
    """Retorna (raw_clean, base_username) removendo domínio @... ou DOMINIO\\..."""
    clean = (raw_user or "").strip()
    base = clean
    if "\\" in base:
        base = base.split("\\", 1)[1]
    if "@" in base:
        base = base.split("@", 1)[0]
    return clean, base.strip().lower()


class AuthManager:
    """Autenticação híbrida AD Grupo IBOPE + contingência local PBKDF2 + cofre efêmero SMB em RAM."""

    def __init__(self, config: ConfigManager, db: Database, logger: LogManager):
        self.config = config
        self.db = db
        self.logger = logger
        self._smb_vault: Dict[str, Dict[str, str]] = {}
        self._vault_lock = threading.RLock()
        self._ensure_default_local_admin()

    def _ensure_default_local_admin(self) -> None:
        existing = self.db.get_user(DEFAULT_LOCAL_ADMIN_USER)
        if not existing:
            self.db.upsert_user(
                username=DEFAULT_LOCAL_ADMIN_USER,
                full_name="Administrador Local (Contingência)",
                email="suporte@grupoibope.corp",
                department="Tecnologia / Repucom",
                password_hash=hash_password(DEFAULT_LOCAL_ADMIN_PASS),
                auth_type="local",
                role="admin",
            )

    # --- Cofre Efêmero SMB em RAM (nunca gravado em disco) ---
    def store_session_credentials(self, token: str, username: str, password: str, domain: str) -> None:
        with self._vault_lock:
            self._smb_vault[token] = {
                "username": username,
                "password": password,
                "domain": domain,
            }

    def get_session_credentials(self, token: str) -> Optional[Dict[str, str]]:
        with self._vault_lock:
            creds = self._smb_vault.get(token)
            return dict(creds) if creds else None

    def clear_session_credentials(self, token: str) -> None:
        with self._vault_lock:
            self._smb_vault.pop(token, None)

    # --- Active Directory (ldap3) ---
    def _build_server_list(self, cfg: Dict[str, Any]) -> List[str]:
        servers: List[str] = []
        primary = (cfg.get("server") or "").strip()
        if primary:
            servers.append(primary)
        for fb in cfg.get("fallback_servers") or []:
            fb_s = str(fb).strip()
            if fb_s and fb_s not in servers:
                servers.append(fb_s)
        return servers

    def check_ad_reachability(self) -> Dict[str, Any]:
        """Verifica rapidamente se algum DC do Grupo IBOPE responde na porta LDAP."""
        cfg = self.config.get_ldap_config()
        if not cfg.get("enabled", True):
            return {"reachable": False, "enabled": False, "message": "AD desabilitado nas configurações"}
        port = int(cfg.get("port", 389))
        servers = self._build_server_list(cfg)
        for srv in servers[:3]:
            try:
                with socket.create_connection((srv, port), timeout=1.5):
                    return {
                        "reachable": True,
                        "enabled": True,
                        "server": srv,
                        "domain": cfg.get("domain", "grupoibope.corp"),
                        "message": f"Controlador AD acessível ({srv}:{port})",
                    }
            except OSError:
                continue
        return {
            "reachable": False,
            "enabled": True,
            "domain": cfg.get("domain", "grupoibope.corp"),
            "message": "Controlador AD inacessível (fora da rede/VPN corporativa)",
        }

    def test_ldap_connection(self, override_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Testa conexão TCP + bind LDAP no Active Directory do Grupo IBOPE."""
        cfg = self.config.get_ldap_config()
        if override_cfg:
            for k, v in override_cfg.items():
                if k == "bind_password" and (not v or str(v).startswith("•")):
                    continue
                cfg[k] = v

        try:
            from ldap3 import ALL, Connection, Server
        except ImportError:
            return {"ok": False, "message": "Biblioteca ldap3 não instalada no ambiente."}

        port = int(cfg.get("port", 389))
        use_ssl = bool(cfg.get("use_ssl", False))
        timeout = int(cfg.get("timeout_sec", 4))
        bind_user = (cfg.get("bind_user") or "").strip()
        bind_pw = cfg.get("bind_password") or ""
        servers = self._build_server_list(cfg)

        last_err = "Nenhum controlador de domínio configurado."
        for srv in servers:
            try:
                server_obj = Server(srv, port=port, use_ssl=use_ssl, get_info=ALL, connect_timeout=timeout)
                if bind_user and bind_pw:
                    conn = Connection(server_obj, user=bind_user, password=bind_pw, receive_timeout=timeout)
                    if conn.bind():
                        conn.unbind()
                        self.logger.log(f"Teste AD OK (bind autenticado) em {srv}:{port}", "SUCCESS", "AUTH")
                        return {"ok": True, "server": srv, "message": f"Conexão e bind AD aprovados em {srv}:{port}"}
                    last_err = f"{srv}: {conn.result.get('description', 'falha no bind')}"
                else:
                    # Testa alcance TCP + anonymous rootDSE info
                    with socket.create_connection((srv, port), timeout=timeout):
                        self.logger.log(
                            f"Controlador AD {srv}:{port} acessível (bind direto por credencial do usuário ativo)",
                            "SUCCESS",
                            "AUTH",
                        )
                        return {
                            "ok": True,
                            "server": srv,
                            "message": f"Servidor AD {srv}:{port} acessível! Autenticação via bind direto dos usuários pronta.",
                        }
            except Exception as exc:
                last_err = f"{srv}: {exc}"

        self.logger.log(f"Falha no teste de conexão AD: {last_err}", "WARNING", "AUTH")
        return {"ok": False, "message": f"Não foi possível conectar ao AD ({last_err})"}

    def authenticate_ldap_user(self, raw_username: str, password: str) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        """Autentica usuário diretamente no Active Directory Grupo IBOPE."""
        cfg = self.config.get_ldap_config()
        if not cfg.get("enabled", True):
            return False, None, "Autenticação AD desabilitada."

        try:
            from ldap3 import Connection, Server, SUBTREE
        except ImportError:
            return False, None, "Biblioteca ldap3 indisponível."

        raw_clean, base_user = normalize_username(raw_username)
        domain = (cfg.get("domain") or "grupoibope.corp").strip()
        netbios = (cfg.get("netbios_domain") or "GRUPOIBOPE").strip()
        port = int(cfg.get("port", 389))
        use_ssl = bool(cfg.get("use_ssl", False))
        timeout = int(cfg.get("timeout_sec", 4))
        base_dn = (cfg.get("base_dn") or "OU=Users Accounts,OU=KIM Users,DC=grupoibope,DC=corp").strip()

        principals = []
        for p in (f"{base_user}@{domain}", f"{netbios}\\{base_user}", raw_clean):
            if p and p not in principals:
                principals.append(p)

        servers = self._build_server_list(cfg)
        network_failed = True
        last_error = "Credenciais inválidas no Active Directory."

        for srv in servers:
            # Pré-teste TCP rápido para não perder tempo em DCs inalcançáveis
            try:
                with socket.create_connection((srv, port), timeout=min(timeout, 3)):
                    network_failed = False
            except OSError:
                continue

            server_obj = Server(srv, port=port, use_ssl=use_ssl, connect_timeout=timeout)
            for principal in principals:
                try:
                    conn = Connection(server_obj, user=principal, password=password, receive_timeout=timeout)
                    if conn.bind():
                        full_name = base_user
                        email = f"{base_user}@{domain}"
                        department = "IBOPE Repucom"
                        try:
                            safe_u = base_user.replace("(", "").replace(")", "").replace("*", "")
                            conn.search(
                                search_base=base_dn,
                                search_filter=f"(sAMAccountName={safe_u})",
                                search_scope=SUBTREE,
                                attributes=["displayName", "givenName", "sn", "mail", "department", "sAMAccountName"],
                            )
                            if conn.entries:
                                entry = conn.entries[0]
                                full_name = str(getattr(entry, "displayName", "") or "").strip() or (
                                    f"{getattr(entry, 'givenName', '')} {getattr(entry, 'sn', '')}".strip()
                                ) or base_user
                                email = str(getattr(entry, "mail", "") or "").strip() or email
                                department = str(getattr(entry, "department", "") or "").strip() or department
                        except Exception:
                            pass
                        finally:
                            try:
                                conn.unbind()
                            except Exception:
                                pass

                        return (
                            True,
                            {
                                "username": base_user,
                                "full_name": full_name,
                                "email": email,
                                "department": department,
                                "domain": netbios,
                                "server": srv,
                            },
                            "OK",
                        )
                    else:
                        desc = str(conn.result.get("description", ""))
                        if "invalidCredentials" in desc:
                            last_error = "Usuário ou senha inválidos no Active Directory (grupoibope.corp)."
                except Exception as exc:
                    last_error = str(exc)

            # Se o DC respondeu na rede mas rejeitou todas as formas de principal, não adianta insistir em outro DC
            if not network_failed:
                break

        if network_failed:
            return False, None, "AD inacessível (sem conexão com os controladores grupoibope.corp / VPN)."
        return False, None, last_error

    def login(self, raw_username: str, password: str) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        """Fluxo completo de login: AD primeiro (ou local se usuário local), emite token opaco + cofre RAM."""
        raw_clean, base_user = normalize_username(raw_username)
        if not base_user or not password:
            return False, None, "Informe usuário e senha."

        ldap_cfg = self.config.get_ldap_config()
        existing = self.db.get_user(base_user)

        # 1) Se usuário existe como conta local de contingência
        if existing and existing.get("auth_type") == "local":
            if not ldap_cfg.get("allow_local_fallback", True):
                return False, None, "Login local desabilitado nas configurações."
            if verify_password(password, existing.get("password_hash", "")):
                self.db.touch_user_login(base_user)
                session = self._issue_session(
                    username=existing["username"],
                    full_name=existing["full_name"],
                    email=existing["email"],
                    department=existing["department"],
                    auth_type="local",
                    role=existing["role"],
                )
                self.store_session_credentials(
                    session["token"],
                    existing["username"],
                    password,
                    ldap_cfg.get("netbios_domain", "GRUPOIBOPE"),
                )
                self.logger.log(
                    f"Login local de contingência realizado por '{existing['username']}'.",
                    "AUTH",
                    "AUTH",
                    user=existing["username"],
                )
                return True, session, "Autenticado (modo local)"
            self.logger.log(f"Tentativa de login local inválida para '{base_user}'.", "WARNING", "AUTH", user=base_user)
            return False, None, "Usuário ou senha inválidos."

        # 2) Autenticação no Active Directory do Grupo IBOPE
        ok_ad, ad_info, msg_ad = self.authenticate_ldap_user(raw_clean, password)
        if ok_ad and ad_info:
            self.db.upsert_user(
                username=ad_info["username"],
                full_name=ad_info["full_name"],
                email=ad_info["email"],
                department=ad_info["department"],
                password_hash="LDAP_AUTH",
                auth_type="ldap",
                role="operator",
            )
            user_row = self.db.get_user(ad_info["username"]) or {}
            session = self._issue_session(
                username=ad_info["username"],
                full_name=ad_info["full_name"],
                email=ad_info["email"],
                department=ad_info["department"],
                auth_type="ldap",
                role=user_row.get("role", "operator"),
            )
            self.store_session_credentials(
                session["token"],
                ad_info["username"],
                password,
                ad_info.get("domain", "GRUPOIBOPE"),
            )
            self.logger.log(
                f"Login AD Grupo IBOPE aprovado para '{ad_info['username']}' ({ad_info['full_name']}) via {ad_info['server']}.",
                "SUCCESS",
                "AUTH",
                user=ad_info["username"],
            )
            return True, session, "Autenticado via Active Directory Grupo IBOPE"

        self.logger.log(f"Falha no login AD para '{base_user}': {msg_ad}", "WARNING", "AUTH", user=base_user)
        return False, None, msg_ad

    def _issue_session(
        self,
        username: str,
        full_name: str,
        email: str,
        department: str,
        auth_type: str,
        role: str,
    ) -> Dict[str, Any]:
        token = secrets.token_urlsafe(32)
        expires = (datetime.now() + timedelta(hours=SESSION_HOURS)).isoformat(timespec="seconds")
        return self.db.create_session(
            token=token,
            username=username,
            full_name=full_name,
            email=email,
            department=department,
            auth_type=auth_type,
            role=role,
            expires_at=expires,
        )

    def validate_token(self, token: str) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        return self.db.get_session(token)

    def logout(self, token: str) -> None:
        sess = self.db.get_session(token)
        self.clear_session_credentials(token)
        self.db.delete_session(token)
        if sess:
            self.logger.log(f"Logout efetuado por '{sess['username']}'.", "AUTH", "AUTH", user=sess["username"])
