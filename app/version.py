"""Metadados de versão e paths base da aplicação (compatível com execução fonte e PyInstaller .exe)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

APP_NAME = "Extractor Template"
ORGANIZATION = "IBOPE Repucom"
DEFAULT_VERSION = "1.1.10"
DEFAULT_GITHUB_REPO = "CleberSGoncalves/Extractor_Template"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_bundle_dir() -> Path:
    """Diretório dos recursos embutidos (código/web) — _MEIPASS quando empacotado."""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent.parent


def get_app_dir() -> Path:
    """Diretório gravável ao lado do .exe (ou raiz do projeto em modo dev)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_version_info() -> dict:
    """Lê version.json embutido no executável (evita ficar preso a version.json antigo solto na pasta)."""
    candidates = [
        get_bundle_dir() / "version.json",
        get_app_dir() / "version.json",
    ]
    for path in candidates:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {
        "app_name": APP_NAME,
        "organization": ORGANIZATION,
        "version": DEFAULT_VERSION,
        "repo": DEFAULT_GITHUB_REPO,
        "release_notes": "",
    }


APP_VERSION: str = get_version_info().get("version", DEFAULT_VERSION)
