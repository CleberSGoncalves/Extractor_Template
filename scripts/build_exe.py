"""Build oficial do executável standalone Extractor_Template.exe via PyInstaller."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST_EXE = ROOT / "dist" / "Extractor_Template.exe"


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

    digest = sha256_file(DIST_EXE)
    size_mb = round(DIST_EXE.stat().st_size / (1024 * 1024), 2)
    print(f"[BUILD] Sucesso! {DIST_EXE} ({size_mb} MB) | SHA-256: {digest}")

    # Atualiza sha256 no version.json local para consistência com Auto-Updater
    ver_file = ROOT / "version.json"
    if ver_file.exists():
        data = json.loads(ver_file.read_text(encoding="utf-8"))
        data["sha256"] = digest
        ver_file.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        shutil.copy2(str(ver_file), str(DIST_EXE.parent / "version.json"))

    (DIST_EXE.parent / "templates").mkdir(exist_ok=True)
    return DIST_EXE


if __name__ == "__main__":
    build()
