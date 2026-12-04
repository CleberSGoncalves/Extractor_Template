"""Gerenciamento de configurações, criptografia Fernet e detecção automática de hardware."""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict

import psutil
from cryptography.fernet import Fernet

from app.version import DEFAULT_GITHUB_REPO, get_app_dir


DEFAULT_LDAP_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "domain": "grupoibope.corp",
    "netbios_domain": "GRUPOIBOPE",
    "server": "10.1.0.1",
    "port": 389,
    "use_ssl": False,
    "fallback_servers": ["grupoibope.corp", "10.1.0.10", "10.1.0.11", "10.1.0.2"],
    "base_dn": "OU=Users Accounts,OU=KIM Users,DC=grupoibope,DC=corp",
    "bind_user": "usr.media.dna@grupoibope",
    "bind_password_enc": "",
    "timeout_sec": 4,
    "allow_local_fallback": True,
}

DEFAULT_SETTINGS: Dict[str, Any] = {
    "processing": {
        "speed_profile": "balanced",  # fast (0.33fps) | balanced (0.5fps) | detailed (1.0fps) | custom
        "sample_fps": 0.5,
        "min_confidence": 55,
        "crop_padding_pct": 14,
        "min_crop_size": 24,
        "dedup_interval_sec": 1.5,
        "dedup_hash_threshold": 8,
        "enable_blur_filter": True,
        "blur_threshold": 22.0,
        "enable_auto_upscale": True,
        "upscale_min_height": 480,
        "enable_parallel_workers": True,
        "parallel_workers": 0,  # 0 = auto
        "enable_fast_sequential_read": True,
        "enable_scene_cut_boost": True,
        "skip_upside_down_ocr": True,
        "stop_after_per_brand": 0,  # 0 = desativado (varre vídeo inteiro)
        "export_yolo_by_default": False,
        "save_full_frame_with_template": True,
        "templates_dir": "templates",
        "image_format": "jpg",
        "image_format_migrated_jpg": True,
        "template_quality": "high",  # original | balanced | high | ultra
        "template_target_size": 420,  # lado maior minimo em px (proporcional, sem distorcer)
        "template_jpeg_quality": 96,  # qualidade JPG (75..100)
        "yolo_upscale_frames": True,  # amplia frames proxy (<640px) proporcionalmente para YOLO
    },
    "gemini": {
        "api_key_enc": "",
        "api_key_validated": False,
        "api_key_validated_at": "",
        "model": "gemini-2.5-flash",
        "price_input_per_1m_usd": 0.30,
        "price_output_per_1m_usd": 2.50,
        "usd_to_brl": 5.80,
        "batch_size": 4,
        "max_frames_per_run": 180,
        "hybrid_low_conf": 40,
        "hybrid_high_conf": 78,
    },
    "server": {
        "path": "",
        "use_session_credentials": True,
        "custom_username": "",
    },
    "updater": {
        "github_repo": DEFAULT_GITHUB_REPO,
        "check_on_startup": True,
        "github_token_enc": "",
    },
    "ui": {
        "theme": "dark",
        "auto_open_frame_inspector": False,
    },
}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def mask_secret(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 6:
        return "•" * len(secret)
    return "•" * 10 + secret[-4:]


class ConfigManager:
    """Gerencia settings.json, ldap_config.json e cofre Fernet local."""

    def __init__(self, base_dir: Path | None = None):
        self._lock = threading.RLock()
        self.base_dir = Path(base_dir) if base_dir else get_app_dir()
        self.config_dir = self.base_dir / "config"
        self.data_dir = self.base_dir / "data"
        self.logs_dir = self.data_dir / "logs"
        self.brand_refs_dir = self.data_dir / "brand_refs"
        self.cache_dir = self.data_dir / "cache"

        for d in (self.config_dir, self.data_dir, self.logs_dir, self.brand_refs_dir, self.cache_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._key_path = self.config_dir / "secret.key"
        self._settings_path = self.config_dir / "settings.json"
        self._ldap_path = self.config_dir / "ldap_config.json"

        self._fernet = self._init_fernet()
        raw_has_jpg_mig = True
        if self._settings_path.exists():
            try:
                raw_loaded = json.loads(self._settings_path.read_text(encoding="utf-8"))
                raw_has_jpg_mig = bool(
                    (raw_loaded.get("processing") or {}).get("image_format_migrated_jpg", False)
                )
            except Exception:
                raw_has_jpg_mig = False
        self._settings = self._load_json(self._settings_path, DEFAULT_SETTINGS)
        # Migração única de instalações antigas (<= v1.1.8) que herdaram o padrão anterior 'png':
        # o fluxo de importação oficial usa JPG por padrão.
        proc_cfg = self._settings.setdefault("processing", {})
        if not raw_has_jpg_mig:
            proc_cfg["image_format"] = "jpg"
            proc_cfg["image_format_migrated_jpg"] = True
            self._save_json(self._settings_path, self._settings)
        self._ldap = self._load_json(self._ldap_path, DEFAULT_LDAP_CONFIG)
        self._hardware_cache: Dict[str, Any] | None = None

        # Garante pasta de templates padrão
        self.get_templates_dir().mkdir(parents=True, exist_ok=True)

    def _init_fernet(self) -> Fernet:
        if self._key_path.exists():
            key = self._key_path.read_bytes().strip()
        else:
            key = Fernet.generate_key()
            self._key_path.write_bytes(key)
        return Fernet(key)

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except Exception:
            return ""

    def _load_json(self, path: Path, defaults: Dict[str, Any]) -> Dict[str, Any]:
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                return _deep_merge(defaults, loaded)
            except Exception:
                pass
        merged = copy.deepcopy(defaults)
        self._save_json(path, merged)
        return merged

    def _save_json(self, path: Path, payload: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    # --- Settings ---
    def get_settings(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._settings)

    def get_public_settings(self) -> Dict[str, Any]:
        """Retorna configurações sanitizadas (nunca expõe chaves criptografadas em claro)."""
        with self._lock:
            data = copy.deepcopy(self._settings)
            gem_key = self.get_gemini_api_key()
            gh_tok = self.get_github_token()
            data["gemini"].pop("api_key_enc", None)
            data["gemini"]["has_api_key"] = bool(gem_key)
            data["gemini"]["api_key_masked"] = mask_secret(gem_key)
            data["updater"].pop("github_token_enc", None)
            data["updater"]["has_github_token"] = bool(gh_tok)
            data["updater"]["github_token_masked"] = mask_secret(gh_tok)
            data["hardware"] = self.get_hardware_info()
            data["resolved_templates_dir"] = str(self.get_templates_dir())
            return data

    def update_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            patch = copy.deepcopy(patch or {})

            # Trata chave Gemini se enviada
            gem_patch = patch.get("gemini")
            if isinstance(gem_patch, dict):
                if "api_key" in gem_patch:
                    raw_key = (gem_patch.pop("api_key") or "").strip()
                    if raw_key and not raw_key.startswith("•"):
                        old_key = self.get_gemini_api_key()
                        gem_patch["api_key_enc"] = self.encrypt(raw_key)
                        if raw_key != old_key:
                            gem_patch["api_key_validated"] = False
                            gem_patch["api_key_validated_at"] = ""
                    elif raw_key == "":
                        gem_patch["api_key_enc"] = ""
                        gem_patch["api_key_validated"] = False
                        gem_patch["api_key_validated_at"] = ""
                gem_patch.pop("has_api_key", None)
                gem_patch.pop("api_key_masked", None)

            # Trata token GitHub se enviado
            upd_patch = patch.get("updater")
            if isinstance(upd_patch, dict):
                if "github_token" in upd_patch:
                    raw_tok = (upd_patch.pop("github_token") or "").strip()
                    if raw_tok and not raw_tok.startswith("•"):
                        upd_patch["github_token_enc"] = self.encrypt(raw_tok)
                    elif raw_tok == "":
                        upd_patch["github_token_enc"] = ""
                upd_patch.pop("has_github_token", None)
                upd_patch.pop("github_token_masked", None)

            patch.pop("hardware", None)
            patch.pop("resolved_templates_dir", None)

            self._settings = _deep_merge(self._settings, patch)
            self._save_json(self._settings_path, self._settings)
            self.get_templates_dir().mkdir(parents=True, exist_ok=True)
            return self.get_public_settings()

    def get_gemini_api_key(self) -> str:
        with self._lock:
            enc = self._settings.get("gemini", {}).get("api_key_enc", "")
            return self.decrypt(enc)

    def set_gemini_validation(self, validated: bool, validated_at: str = "") -> None:
        with self._lock:
            self._settings["gemini"]["api_key_validated"] = bool(validated)
            self._settings["gemini"]["api_key_validated_at"] = validated_at
            self._save_json(self._settings_path, self._settings)

    def is_gemini_ready(self) -> bool:
        with self._lock:
            return bool(self.get_gemini_api_key()) and bool(
                self._settings.get("gemini", {}).get("api_key_validated", False)
            )

    def get_github_token(self) -> str:
        with self._lock:
            env_tok = os.environ.get("GITHUB_TOKEN", "").strip()
            if env_tok:
                return env_tok
            enc = self._settings.get("updater", {}).get("github_token_enc", "")
            return self.decrypt(enc)

    def get_templates_dir(self) -> Path:
        with self._lock:
            raw = self._settings.get("processing", {}).get("templates_dir", "templates") or "templates"
            p = Path(raw)
            if not p.is_absolute():
                p = self.base_dir / p
            return p.resolve()

    def get_reports_dir(self) -> Path:
        with self._lock:
            p = (self.base_dir / "relatorios").resolve()
            p.mkdir(parents=True, exist_ok=True)
            return p

    # --- LDAP ---
    def get_ldap_config(self) -> Dict[str, Any]:
        with self._lock:
            cfg = copy.deepcopy(self._ldap)
            cfg["bind_password"] = self.decrypt(cfg.get("bind_password_enc", ""))
            return cfg

    def get_public_ldap_config(self) -> Dict[str, Any]:
        with self._lock:
            cfg = copy.deepcopy(self._ldap)
            pw = self.decrypt(cfg.pop("bind_password_enc", ""))
            cfg["has_bind_password"] = bool(pw)
            cfg["bind_password_masked"] = mask_secret(pw)
            return cfg

    def update_ldap_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            patch = copy.deepcopy(patch or {})
            if "bind_password" in patch:
                raw_pw = (patch.pop("bind_password") or "").strip()
                if raw_pw and not raw_pw.startswith("•"):
                    patch["bind_password_enc"] = self.encrypt(raw_pw)
                elif raw_pw == "":
                    patch["bind_password_enc"] = ""
            patch.pop("has_bind_password", None)
            patch.pop("bind_password_masked", None)
            self._ldap = _deep_merge(self._ldap, patch)
            self._save_json(self._ldap_path, self._ldap)
            return self.get_public_ldap_config()

    # --- Hardware Auto-Detection ---
    def get_hardware_info(self) -> Dict[str, Any]:
        if self._hardware_cache is not None:
            return copy.deepcopy(self._hardware_cache)

        providers = ["CPUExecutionProvider"]
        accel = "CPU (ONNX Multi-Thread)"
        has_gpu = False
        try:
            import onnxruntime as ort

            providers = list(ort.get_available_providers())
            if "CUDAExecutionProvider" in providers:
                accel = "NVIDIA CUDA GPU (Acelerado)"
                has_gpu = True
            elif "DmlExecutionProvider" in providers:
                accel = "Windows DirectML GPU (Acelerado)"
                has_gpu = True
        except Exception:
            pass

        mem_gb = round(psutil.virtual_memory().total / (1024**3), 1)
        info = {
            "cpu_cores_physical": psutil.cpu_count(logical=False) or 2,
            "cpu_cores_logical": psutil.cpu_count(logical=True) or 4,
            "ram_gb": mem_gb,
            "onnx_providers": providers,
            "acceleration_label": accel,
            "has_gpu_acceleration": has_gpu,
        }
        self._hardware_cache = info
        return copy.deepcopy(info)
