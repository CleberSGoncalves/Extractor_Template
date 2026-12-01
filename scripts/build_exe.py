"""Build oficial do executável standalone Extractor_Template.exe via PyInstaller."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST_EXE = ROOT / "dist" / "Extractor_Template.exe"
DIST_ZIP = ROOT / "dist" / "Extractor_Template.zip"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build() -> Path:
    pyinstaller = ROOT / ".venv" / "Scripts" / "pyinstaller.exe"
    if not pyinstaller.exists():
        pyinstaller = Path(shutil.which("pyinstaller") or "pyinstaller")

    cmd = [
        str(pyinstaller),
        "--noconfirm",
        "--onefile",
        "--noconsole",
        "--name",
        "Extractor_Template",
        "--add-data",
        f"{ROOT / 'app' / 'web'};app/web",
        "--add-data",
        f"{ROOT / 'version.json'};.",
        "--collect-all",
        "rapidocr_onnxruntime",
        "--collect-all",
        "onnxruntime",
        "--collect-all",
        "webview",
        "--collect-all",
        "pythonnet",
        "--collect-all",
        "clr_loader",
        "--collect-all",
        "reportlab",
        "--hidden-import",
        "uvicorn.logging",
        "--hidden-import",
        "uvicorn.loops.auto",
        "--hidden-import",
        "uvicorn.protocols.http.auto",
        "--hidden-import",
        "uvicorn.protocols.websockets.auto",
        "--hidden-import",
        "uvicorn.lifespan.on",
        "--hidden-import",
        "ldap3",
        "--hidden-import",
        "google.genai",
        "--hidden-import",
        "rapidfuzz",
        str(ROOT / "app" / "main.py"),
    ]

    print("[BUILD] Executando PyInstaller...")
    proc = subprocess.run(cmd, cwd=str(ROOT))
    if proc.returncode != 0 or not DIST_EXE.exists():
        raise SystemExit(f"[BUILD] Falha ao compilar Extractor_Template.exe (exit={proc.returncode})")

    # Empacota em .zip para compatibilidade com firewalls/proxies corporativos (que bloqueiam download direto de .exe)
    with zipfile.ZipFile(DIST_ZIP, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.write(DIST_EXE, arcname="Extractor_Template.exe")

    digest_zip = sha256_file(DIST_ZIP)
    size_mb = round(DIST_EXE.stat().st_size / (1024 * 1024), 2)
    zip_mb = round(DIST_ZIP.stat().st_size / (1024 * 1024), 2)
    print(f"[BUILD] Sucesso! {DIST_EXE} ({size_mb} MB) | ZIP: {DIST_ZIP} ({zip_mb} MB) | SHA-256(zip): {digest_zip}")

    # Atualiza sha256 e download_url (.zip) no version.json local para consistência com Auto-Updater
    ver_file = ROOT / "version.json"
    if ver_file.exists():
        data = json.loads(ver_file.read_text(encoding="utf-8"))
        repo = data.get("repo", "CleberSGoncalves/Extractor_Template")
        tag = f"v{str(data.get('version', '1.0.0')).lstrip('vV')}"
        data["download_url"] = f"https://github.com/{repo}/releases/download/{tag}/Extractor_Template.zip"
        data["sha256"] = digest_zip
        ver_file.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        shutil.copy2(str(ver_file), str(DIST_EXE.parent / "version.json"))

    (DIST_EXE.parent / "templates").mkdir(exist_ok=True)
    return DIST_EXE


if __name__ == "__main__":
    build()
