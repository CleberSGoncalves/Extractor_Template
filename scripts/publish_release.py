"""Publica nova release do Extractor_Template.exe no GitHub e atualiza version.json."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="Compila e publica Extractor_Template.exe no GitHub Releases")
    parser.add_argument("--version", required=True, help="Nova versão semântica (ex: 1.0.1)")
    parser.add_argument("--notes", default="", help="Notas da release")
    parser.add_argument("--skip-build", action="store_true", help="Não recompila o .exe")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    token_file = ROOT / "config" / "github_token.txt"
    if not token and token_file.exists():
        token = token_file.read_text(encoding="utf-8").strip()
    if not token:
        raise SystemExit("Defina GITHUB_TOKEN no ambiente ou em config/github_token.txt para publicar releases.")

    ver_file = ROOT / "version.json"
    ver_data = json.loads(ver_file.read_text(encoding="utf-8"))
    repo = ver_data.get("repo", "CleberSGoncalves/Extractor_Template")
    tag = f"v{args.version.lstrip('vV')}"
    ver_clean = tag.lstrip("v")

    ver_data["version"] = ver_clean
    ver_data["release_date"] = datetime.now().strftime("%Y-%m-%d")
    if args.notes:
        ver_data["release_notes"] = args.notes
    ver_data["download_url"] = f"https://github.com/{repo}/releases/download/{tag}/Extractor_Template.zip"
    ver_file.write_text(json.dumps(ver_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    exe_path = ROOT / "dist" / "Extractor_Template.exe"
    zip_path = ROOT / "dist" / "Extractor_Template.zip"
    if not args.skip_build:
        py = ROOT / ".venv" / "Scripts" / "python.exe"
        subprocess.run([str(py), str(ROOT / "scripts" / "build_exe.py")], check=True, cwd=str(ROOT))

    if not zip_path.exists():
        raise SystemExit(f"Pacote .zip não encontrado: {zip_path}")

    digest = sha256_file(zip_path)
    ver_data["sha256"] = digest
    ver_file.write_text(json.dumps(ver_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Commit e push do version.json
    subprocess.run(["git", "add", "version.json"], cwd=str(ROOT), check=False)
    subprocess.run(["git", "commit", "-m", f"release: {tag}"], cwd=str(ROOT), check=False)
    subprocess.run(["git", "-c", "http.sslVerify=false", "push", "origin", "main"], cwd=str(ROOT), check=False)

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    rel_resp = requests.post(
        f"https://api.github.com/repos/{repo}/releases",
        headers=headers,
        json={
            "tag_name": tag,
            "name": f"Extractor Template {tag}",
            "body": ver_data.get("release_notes", ""),
            "draft": False,
            "prerelease": False,
        },
        timeout=30,
        verify=False,
    )
    rel_resp.raise_for_status()
    upload_url = rel_resp.json()["upload_url"].split("{", 1)[0]

    print(f"[RELEASE] Enviando {zip_path.name} para {tag}...")
    with zip_path.open("rb") as fh:
        up = requests.post(
            f"{upload_url}?name=Extractor_Template.zip",
            headers={**headers, "Content-Type": "application/zip"},
            data=fh,
            timeout=300,
            verify=False,
        )
        up.raise_for_status()
    if exe_path.exists():
        print(f"[RELEASE] Enviando também {exe_path.name} (download manual)...")
        with exe_path.open("rb") as fh:
            up2 = requests.post(
                f"{upload_url}?name=Extractor_Template.exe",
                headers={**headers, "Content-Type": "application/octet-stream"},
                data=fh,
                timeout=300,
                verify=False,
            )
            up2.raise_for_status()
    print(f"[RELEASE] Publicado com sucesso: {ver_data['download_url']}")


if __name__ == "__main__":
    main()
