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

    # Mantém também o pacote .zip como backup, mas o auto-update baixa .exe direto (padrão comprovado do Monitor_Esportes)
    with zipfile.ZipFile(DIST_ZIP, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.write(DIST_EXE, arcname="Extractor_Template.exe")

    digest_exe = sha256_file(DIST_EXE)
    size_mb = round(DIST_EXE.stat().st_size / (1024 * 1024), 2)
    zip_mb = round(DIST_ZIP.stat().st_size / (1024 * 1024), 2)
    print(f"[BUILD] Sucesso! {DIST_EXE} ({size_mb} MB) | ZIP: {DIST_ZIP} ({zip_mb} MB) | SHA-256(exe): {digest_exe}")

    ver_file = ROOT / "version.json"
    ver_data = json.loads(ver_file.read_text(encoding="utf-8")) if ver_file.exists() else {}
    repo = ver_data.get("repo", "CleberSGoncalves/Extractor_Template")
    ver_str = str(ver_data.get("version", "1.0.0")).lstrip("vV")
    tag = f"v{ver_str}"

    # Gera pacote particionado (partXX.dat <= 22 MB) para espelho corporativo em raw.githubusercontent.com (branch updates)
    updates_dir = DIST_EXE.parent / "updates_stage"
    if updates_dir.exists():
        shutil.rmtree(updates_dir, ignore_errors=True)
    updates_dir.mkdir(parents=True, exist_ok=True)
    chunk_size = 22 * 1024 * 1024
    parts_meta = []
    with DIST_EXE.open("rb") as fh:
        idx = 1
        while data_chunk := fh.read(chunk_size):
            pname = f"Extractor_Template.part{idx:02d}.dat"
            pfile = updates_dir / pname
            pfile.write_bytes(data_chunk)
            parts_meta.append(
                {
                    "name": pname,
                    "url": f"https://raw.githubusercontent.com/{repo}/updates/{pname}",
                    "size": len(data_chunk),
                    "sha256": hashlib.sha256(data_chunk).hexdigest(),
                }
            )
            idx += 1

    manifest_payload = {
        "version": ver_str,
        "exe_sha256": digest_exe,
        "total_bytes": DIST_EXE.stat().st_size,
        "parts": parts_meta,
    }
    (updates_dir / "manifest.json").write_text(
        json.dumps(manifest_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"[BUILD] Espelho particionado gerado em {updates_dir}: {len(parts_meta)} partes (.dat <= 22 MB)")

    # Atualiza download_url, fallback_manifest_url e sha256 no version.json
    if ver_file.exists():
        ver_data["download_url"] = f"https://github.com/{repo}/releases/download/{tag}/Extractor_Template.exe"
        ver_data["fallback_manifest_url"] = f"https://raw.githubusercontent.com/{repo}/updates/manifest.json"
        ver_data["sha256"] = digest_exe
        ver_file.write_text(json.dumps(ver_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        shutil.copy2(str(ver_file), str(DIST_EXE.parent / "version.json"))

    (DIST_EXE.parent / "templates").mkdir(exist_ok=True)
    return DIST_EXE


if __name__ == "__main__":
    build()
