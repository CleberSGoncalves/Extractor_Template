"""Suíte de testes automatizados (unitários + integração + pipeline real de vídeo)."""
from __future__ import annotations

import io
import time
import zipfile
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.api.server import create_app
from app.core.auth_ad import DEFAULT_LOCAL_ADMIN_PASS, DEFAULT_LOCAL_ADMIN_USER, normalize_username
from app.core.auto_updater import parse_semver
from app.vision.local_detector import extract_discovered_brand, normalize_brand_text, score_text_against_brand
from app.vision.template_exporter import sanitize_folder_token


def _create_synthetic_sports_video(path: Path) -> Path:
    """Cria um vídeo MP4 curto (4s @ 10fps) simulando placas de estádio 'HAVAIANAS' e 'ITAU'."""
    w, h, fps = 640, 360, 10
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(path), fourcc, fps, (w, h))
    assert writer.isOpened(), "Falha ao criar vídeo sintético"

    for i in range(40):
        # Fundo gramado verde escuro + área de placas no topo
        frame = np.zeros((h, w, 3), dtype=np.uint8)
        frame[:, :] = (35, 110, 40)  # gramado
        cv2.rectangle(frame, (0, 0), (w, 120), (20, 25, 35), -1)  # arquibancada/placas

        if i < 20:
            # Placa HAVAIANAS bem nítida
            cv2.rectangle(frame, (80, 35), (560, 105), (255, 255, 255), -1)
            cv2.putText(frame, "HAVAIANAS", (125, 88), cv2.FONT_HERSHEY_SIMPLEX, 2.0, (20, 30, 210), 5, cv2.LINE_AA)
            # Movimento leve no campo para evitar dHash 100% congelado
            cv2.circle(frame, (100 + i * 20, 240), 18, (255, 255, 255), -1)
        else:
            # Duas placas simultâneas: ITAU e HAVAIANAS
            cv2.rectangle(frame, (40, 30), (300, 105), (0, 120, 255), -1)
            cv2.putText(frame, "ITAU", (95, 86), cv2.FONT_HERSHEY_SIMPLEX, 1.9, (255, 255, 255), 5, cv2.LINE_AA)
            cv2.rectangle(frame, (330, 30), (610, 105), (255, 255, 255), -1)
            cv2.putText(frame, "HAVAIANAS", (345, 82), cv2.FONT_HERSHEY_SIMPLEX, 1.25, (15, 20, 190), 4, cv2.LINE_AA)
            cv2.circle(frame, (500 - (i - 20) * 18, 250), 18, (240, 240, 240), -1)

        writer.write(frame)
    writer.release()
    return path


@pytest.fixture()
def client(tmp_path: Path):
    app = create_app(base_dir=tmp_path)
    with TestClient(app) as tc:
        yield tc, tmp_path


def _login(tc: TestClient) -> dict:
    r = tc.post(
        "/api/auth/login",
        json={"username": DEFAULT_LOCAL_ADMIN_USER, "password": DEFAULT_LOCAL_ADMIN_PASS},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_unit_helpers():
    assert normalize_username("GRUPOIBOPE\\Cleber.Goncalves")[1] == "cleber.goncalves"
    assert normalize_username("cleber@grupoibope.corp")[1] == "cleber"
    assert normalize_brand_text("Itaú Unibanco!") == "itau unibanco"
    assert sanitize_folder_token("Itaú / Repucom") == "Itau_Repucom"
    assert parse_semver("v1.2.10") > parse_semver("1.2.2")

    s_exact, _ = score_text_against_brand("HAVAIANAS BRASIL", ["Havaianas"])
    assert s_exact >= 90.0
    s_short_false, _ = score_text_against_brand("website", ["Itaú"])
    assert s_short_false < 60.0

    # Proteção anti-colisão entre marcas de apostas esportivas (bug real reportado: 1xBet != Betano!)
    assert score_text_against_brand("XBET", ["Betano"])[0] == 0.0
    assert score_text_against_brand("1XBET", ["Betano"])[0] == 0.0
    assert score_text_against_brand("1XBET", ["Superbet"])[0] == 0.0
    assert score_text_against_brand("7KBETBR", ["Betano"])[0] == 0.0
    assert score_text_against_brand("7KBETBR", ["Betnacional"])[0] == 0.0
    # Verdadeiros positivos reais de placas devem continuar passando com alta nota!
    assert score_text_against_brand("BRASILEIRAO BETANO", ["Betano"])[0] >= 90.0
    assert score_text_against_brand("betnacionalgetnacnal", ["Betnacional"])[0] >= 90.0
    assert score_text_against_brand("LISUPERRETE", ["Superbet"])[0] >= 75.0
    assert score_text_against_brand("ASSAI ATACADISTA", ["Assaí"])[0] >= 90.0
    # Marcas longas distintivas (ex: quartzolite) mesmo parcialmente cortadas ou com ruído 0/1/5 em vídeo 240p
    assert score_text_against_brand("QUARTZOLITE", ["quartzolite"])[0] >= 95.0
    assert score_text_against_brand("QUARTZO", ["quartzolite"])[0] >= 80.0
    assert score_text_against_brand("OUARTZOL", ["quartzolite"])[0] >= 74.0
    assert score_text_against_brand("QUARTZ0L1TE", ["quartzolite"])[0] >= 95.0
    assert score_text_against_brand("WEBER QUARTZOLITE", ["quartzolite"])[0] >= 90.0

    # Filtro de descoberta aberta ("Localizar qualquer marca")
    assert extract_discovered_brand("SUPERBET", (50, 200, 220, 250), 640, 360, 0.92) == "SUPERBET"
    assert extract_discovered_brand("1XBET", (50, 200, 220, 250), 640, 360, 0.90) == "1XBET"
    assert extract_discovered_brand("QUARTZOLITE", (50, 200, 220, 250), 640, 360, 0.88) == "QUARTZOLITE"
    assert extract_discovered_brand("SP1-PR1-24/09/25 13:07:23-GSP", (5, 5, 400, 32), 640, 360, 0.98) is None
    assert extract_discovered_brand("2170", (50, 200, 120, 240), 640, 360, 0.95) is None
    assert extract_discovered_brand("XC01477", (50, 200, 140, 240), 640, 360, 0.91) is None
    assert extract_discovered_brand("SPORT", (50, 200, 140, 240), 640, 360, 0.95) is None
    assert extract_discovered_brand("ZACAOSCCSNONDAPENDE", (50, 200, 300, 240), 640, 360, 0.80) is None

    # Promoção canônica em clusters de descoberta (bug real: frame 1 leu 'Alfar', frame 2 leu 'Alfa' -> deve promover 'Alfa'!)
    from app.vision.hybrid_engine import HybridScanEngine

    _, best_alfa = HybridScanEngine._pick_canonical_variant(
        {
            "alfar": {"display": "Alfar", "count": 1, "conf_sum": 82.0},
            "alfa": {"display": "Alfa", "count": 1, "conf_sum": 75.5},
        }
    )
    assert best_alfa == "Alfa"
    _, best_sup = HybridScanEngine._pick_canonical_variant(
        {
            "superbeti": {"display": "SUPERBETI", "count": 1, "conf_sum": 85.0},
            "superbet": {"display": "SUPERBET", "count": 2, "conf_sum": 170.0},
        }
    )
    assert best_sup == "SUPERBET"


def test_auth_protection_and_login(client):
    tc, _ = client
    # Sem token -> bloqueado (401)
    assert tc.get("/api/brands").status_code == 401
    assert tc.get("/api/settings").status_code == 401

    # Senha errada -> 401
    bad = tc.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
    assert bad.status_code == 401

    # Login correto -> 200 e acesso liberado
    headers = _login(tc)
    me = tc.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["user"]["username"] == "admin"
    assert me.json()["gemini_ready"] is False
    assert me.json()["user"]["server_verified"] is False


def test_brands_crud_and_server_permission_flow(client):
    tc, tmp_path = client
    headers = _login(tc)

    # Cadastra marcas (individual + lote)
    r1 = tc.post("/api/brands", headers=headers, json={"name": "Itaú", "aliases": ["Itau"]})
    assert r1.status_code == 200
    b_itau = r1.json()["brand"]
    assert b_itau["name"] == "Itaú"

    r_bulk = tc.post("/api/brands/bulk", headers=headers, json={"names": ["Havaianas", "Betano", "Itaú"]})
    assert r_bulk.status_code == 200
    assert len(r_bulk.json()["created"]) == 2
    assert "Itaú" in r_bulk.json()["skipped"]

    # Navegação no servidor bloqueada antes do teste de permissão
    assert tc.get("/api/server/browse", headers=headers).status_code == 403

    # Cria pasta simulando servidor de vídeos com um mp4
    srv_dir = tmp_path / "fake_server_videos"
    srv_dir.mkdir()
    _create_synthetic_sports_video(srv_dir / "jogo_teste.mp4")

    # Testa permissão em caminho inválido -> ok=False
    bad_srv = tc.post("/api/server/test", headers=headers, json={"path": str(tmp_path / "nao_existe")})
    assert bad_srv.status_code == 200
    assert bad_srv.json()["ok"] is False

    # Testa permissão no diretório real -> ok=True e libera browse!
    ok_srv = tc.post("/api/server/test", headers=headers, json={"path": str(srv_dir)})
    assert ok_srv.status_code == 200
    assert ok_srv.json()["ok"] is True
    assert ok_srv.json()["stats"]["videos"] == 1

    browse = tc.get("/api/server/browse", headers=headers)
    assert browse.status_code == 200
    assert len(browse.json()["videos"]) == 1
    assert browse.json()["videos"][0]["name"] == "jogo_teste.mp4"


def test_gemini_cost_estimation_and_encryption(client):
    tc, tmp_path = client
    headers = _login(tc)

    # Estimativa dinâmica de custo para vídeo de 30 min (1800s)
    est_g = tc.post(
        "/api/scan/estimate",
        headers=headers,
        json={"duration_sec": 1800, "brands_count": 2, "engine_mode": "gemini", "sample_fps": 1.0},
    )
    assert est_g.status_code == 200
    eg = est_g.json()
    assert eg["estimated_cost_usd"] > 0
    assert eg["estimated_cost_brl"] > eg["estimated_cost_usd"]
    assert len(eg["advantages"]) >= 4

    # Híbrido deve ser mais barato que Gemini puro
    est_h = tc.post(
        "/api/scan/estimate",
        headers=headers,
        json={"duration_sec": 1800, "brands_count": 2, "engine_mode": "hybrid", "sample_fps": 1.0},
    )
    assert est_h.json()["estimated_cost_usd"] <= eg["estimated_cost_usd"]

    # Salva chave fake -> deve ser armazenada criptografada e mascarada
    tc.put("/api/settings", headers=headers, json={"gemini": {"api_key": "AIzaSyTestFakeKey123456"}})
    raw_settings = (tmp_path / "config" / "settings.json").read_text(encoding="utf-8")
    assert "AIzaSyTestFakeKey123456" not in raw_settings
    pub = tc.get("/api/settings", headers=headers).json()
    assert pub["settings"]["gemini"]["has_api_key"] is True
    assert pub["settings"]["gemini"]["api_key_masked"].endswith("3456")
    assert pub["gemini_ready"] is False  # Ainda não validada via /api/gemini/test!


def test_full_multibrand_scan_crop_yolo_and_templates_query(client):
    tc, tmp_path = client
    headers = _login(tc)

    # 1) Cadastra 2 marcas simultâneas
    b1 = tc.post("/api/brands", headers=headers, json={"name": "Havaianas"}).json()["brand"]
    b2 = tc.post("/api/brands", headers=headers, json={"name": "Itaú", "aliases": ["Itau"]}).json()["brand"]

    # 2) Cria vídeo sintético com placas das duas marcas
    vid_path = _create_synthetic_sports_video(tmp_path / "partida_repucom.mp4")

    # 3) Executa varredura real multi-marca via motor Local ONNX (RapidOCR)
    start = tc.post(
        "/api/scan/start",
        headers=headers,
        json={
            "video_path": str(vid_path),
            "source_type": "local",
            "brand_ids": [b1["id"], b2["id"]],
            "engine_mode": "local",
            "sample_fps": 2.0,
            "min_confidence": 55,
        },
    )
    assert start.status_code == 200, start.text

    # Aguarda conclusão da thread de varredura
    snap = {}
    for _ in range(120):
        snap = tc.get("/api/scan/state", headers=headers).json()
        if snap["state"] in ("completed", "error", "cancelled"):
            break
        time.sleep(0.25)

    assert snap["state"] == "completed", snap
    dets = snap["detections"]
    assert len(dets) >= 2, f"Esperava detectar Havaianas e Itaú, obteve: {dets}"

    found_brands = {d["brand_name"] for d in dets}
    assert "Havaianas" in found_brands, f"Havaianas não detectada: {found_brands}"
    assert "Itaú" in found_brands, f"Itaú não detectado: {found_brands}"

    # 4) Verifica frame e miniatura + ajuste manual de bbox
    first = dets[0]
    assert tc.get(first["frame_url"], headers=headers).status_code == 200
    assert tc.get(first["thumb_url"], headers=headers).status_code == 200

    adj = tc.patch(
        f"/api/scan/detection/{first['id']}",
        headers=headers,
        json={"approved": True, "box": [first["box"][0], first["box"][1], first["box"][2], first["box"][3]]},
    )
    assert adj.status_code == 200
    assert adj.json()["detection"]["manually_adjusted"] is True

    # 5) Gera Templates + anotações YOLO
    gen = tc.post("/api/scan/generate-templates", headers=headers, json={"export_yolo": True})
    assert gen.status_code == 200, gen.text
    res = gen.json()["result"]
    assert res["total_saved"] >= 2
    assert len(res["batches"]) == 2

    # 6) Valida pastas físicas templates/<marca>_<data>/, arquivos JPG padrão de importação e arquivos YOLO
    for b in res["batches"]:
        bdir = Path(b["path"])
        assert bdir.exists()
        assert (bdir / "metadata.json").exists()
        jpg_crops = list(bdir.glob("*.jpg"))
        assert len(jpg_crops) >= 1, f"Esperava templates .jpg na raiz de {bdir}, encontrado: {list(bdir.iterdir())}"
        assert not list(bdir.glob("*.png")), "Não deve gerar .png por padrão!"
        assert jpg_crops[0].read_bytes()[:3] == b"\xff\xd8\xff", "Cabeçalho JPEG inválido"
        # Verifica super-qualidade proporcional: recorte ampliado sem distorção (lado maior >= 320px) + frame YOLO >= 640px
        crop_img = cv2.imread(str(jpg_crops[0]))
        assert crop_img is not None and max(crop_img.shape[0], crop_img.shape[1]) >= 320, crop_img.shape if crop_img is not None else None
        yolo_frames = list((bdir / "frames").glob("*_frame.jpg"))
        assert len(yolo_frames) >= 1
        yf_img = cv2.imread(str(yolo_frames[0]))
        assert yf_img is not None and max(yf_img.shape[0], yf_img.shape[1]) >= 640, yf_img.shape if yf_img is not None else None
        # Garante preservação exata de proporção do vídeo original (640x360 -> 16:9)
        assert abs((yf_img.shape[1] / yf_img.shape[0]) - (640.0 / 360.0)) < 0.02
        assert (bdir / "yolo" / "classes.txt").exists()
        assert len(list((bdir / "yolo" / "labels").glob("*.txt"))) >= 1

    # 6b) Valida migração automática de settings.json legado ('png' <= v1.1.8 -> 'jpg')
    from app.core.config_manager import ConfigManager

    mig_dir = tmp_path / "legacy_cfg_test"
    (mig_dir / "config").mkdir(parents=True, exist_ok=True)
    (mig_dir / "config" / "settings.json").write_text('{"processing": {"image_format": "png"}}', encoding="utf-8")
    cm_mig = ConfigManager(base_dir=mig_dir)
    assert cm_mig.get_settings()["processing"]["image_format"] == "jpg"
    assert cm_mig.get_settings()["processing"]["image_format_migrated_jpg"] is True

    # 7) Consulta na aba Templates + Download ZIP
    batches_res = tc.get("/api/templates/batches", headers=headers).json()
    assert len(batches_res["batches"]) == 2
    first_folder = batches_res["batches"][0]["folder_name"]
    z = tc.get(f"/api/templates/batch/{first_folder}/zip", headers=headers)
    assert z.status_code == 200
    with zipfile.ZipFile(io.BytesIO(z.content)) as zf:
        assert any(name.endswith("metadata.json") for name in zf.namelist())

    # 8) Logs foram registrados
    logs = tc.get("/api/logs", headers=headers).json()["logs"]
    assert len(logs) >= 5


def test_real_sample_proxy_video_240x192(client):
    """Valida leitura, streaming Range HTTP e varredura parcial no vídeo real da pasta amostras/."""
    sample = Path(r"E:\desenvolvimento\Extractor_Template\amostras\H376_PV3445_20250924130000000_66_133000000_0_SZ17975247_CS1.mp4")
    if not sample.exists():
        pytest.skip("Vídeo de amostra não presente")

    tc, _ = client
    headers = _login(tc)
    b = tc.post("/api/brands", headers=headers, json={"name": "Itaú", "aliases": ["Itau"]}).json()["brand"]

    insp = tc.post("/api/video/inspect", headers=headers, json={"path": str(sample), "source_type": "local"})
    assert insp.status_code == 200
    meta = insp.json()["video"]
    assert meta["width"] == 240 and meta["height"] == 192
    assert meta["is_low_res_proxy"] is True

    # Testa streaming HTTP Range 206 para o player HTML5
    st = tc.get(
        f"/api/video/stream?path={sample}",
        headers={**headers, "Range": "bytes=0-65535"},
    )
    assert st.status_code == 206
    assert len(st.content) == 65536

    # Roda varredura rápida dos primeiros 6 segundos para provar estabilidade + auto-upscale
    r = tc.post(
        "/api/scan/start",
        headers=headers,
        json={
            "video_path": str(sample),
            "brand_ids": [b["id"]],
            "engine_mode": "local",
            "sample_fps": 0.5,
            "max_duration_sec": 6.0,
        },
    )
    assert r.status_code == 200
    for _ in range(80):
        snap = tc.get("/api/scan/state", headers=headers).json()
        if snap["state"] in ("completed", "error"):
            break
        time.sleep(0.25)
    assert snap["state"] == "completed"
    assert snap["progress"]["frames_analyzed"] >= 2


def test_acceleration_settings_range_and_stop_goal(client):
    """Valida toggles configuráveis de aceleração, trecho start/end e parada automática por meta."""
    tc, tmp_path = client
    headers = _login(tc)

    # Desativa e reativa toggles de aceleração nas configurações
    put1 = tc.put(
        "/api/settings",
        headers=headers,
        json={
            "processing": {
                "speed_profile": "fast",
                "enable_parallel_workers": True,
                "parallel_workers": 2,
                "enable_fast_sequential_read": True,
                "enable_scene_cut_boost": True,
                "skip_upside_down_ocr": True,
                "stop_after_per_brand": 1,
            }
        },
    )
    assert put1.status_code == 200
    proc = put1.json()["settings"]["processing"]
    assert proc["speed_profile"] == "fast"
    assert proc["parallel_workers"] == 2
    assert proc["stop_after_per_brand"] == 1
    assert proc["skip_upside_down_ocr"] is True

    # Testa varredura no trecho 1.8s -> 4.0s com parada automática após 1 detecção de Itaú
    b = tc.post("/api/brands", headers=headers, json={"name": "Itaú", "aliases": ["Itau"]}).json()["brand"]
    vid_path = _create_synthetic_sports_video(tmp_path / "meta_teste.mp4")

    r = tc.post(
        "/api/scan/start",
        headers=headers,
        json={
            "video_path": str(vid_path),
            "brand_ids": [b["id"]],
            "engine_mode": "local",
            "speed_profile": "detailed",
            "start_sec": 1.8,
            "end_sec": 4.0,
        },
    )
    assert r.status_code == 200
    for _ in range(80):
        snap = tc.get("/api/scan/state", headers=headers).json()
        if snap["state"] in ("completed", "error"):
            break
        time.sleep(0.2)
    assert snap["state"] == "completed"
    assert len(snap["detections"]) == 1
    assert snap["detections"][0]["brand_name"] == "Itaú"
    assert snap["detections"][0]["timestamp_sec"] >= 1.8


def test_auto_updater_version_check_and_sha256_integrity(tmp_path: Path, monkeypatch):
    """Valida checagem de versão remota, download .zip em streaming, SHA-256 e extração do .exe."""
    import hashlib
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from app.core.auto_updater import AutoUpdater
    from app.core.config_manager import ConfigManager
    from app.core.log_manager import LogManager

    fake_exe = b"MZ_FAKE_EXTRACTOR_V1_1_10_BINARY" * 1024
    valid_exe_sha = hashlib.sha256(fake_exe).hexdigest()
    fake_html = b"<html><body>Proxy Blocked</body></html>"
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Extractor_Template.exe", fake_exe)
    fake_zip = zip_buf.getvalue()
    valid_zip_sha = hashlib.sha256(fake_zip).hexdigest()
    mid1 = len(fake_exe) // 3
    mid2 = (len(fake_exe) * 2) // 3
    chunk_bytes = [fake_exe[:mid1], fake_exe[mid1:mid2], fake_exe[mid2:]]
    port_box = [0]

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/Extractor_Template.exe"):
                self.send_response(200)
                self.send_header("Content-Length", str(len(fake_exe)))
                self.end_headers()
                self.wfile.write(fake_exe)
            elif self.path.startswith("/blocked.exe"):
                self.send_response(200)
                self.send_header("Content-Length", str(len(fake_html)))
                self.end_headers()
                self.wfile.write(fake_html)
            elif self.path.startswith("/pkg.zip"):
                self.send_response(200)
                self.send_header("Content-Length", str(len(fake_zip)))
                self.end_headers()
                self.wfile.write(fake_zip)
            elif self.path.startswith("/manifest.json"):
                import json as _json

                manifest_obj = {
                    "version": "9.9.9",
                    "exe_sha256": valid_exe_sha,
                    "total_bytes": len(fake_exe),
                    "parts": [
                        {
                            "name": f"part{i+1}.dat",
                            "url": f"http://127.0.0.1:{port_box[0]}/part{i+1}.dat",
                            "size": len(cb),
                            "sha256": hashlib.sha256(cb).hexdigest(),
                        }
                        for i, cb in enumerate(chunk_bytes)
                    ],
                }
                raw_m = _json.dumps(manifest_obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw_m)))
                self.end_headers()
                self.wfile.write(raw_m)
            elif self.path.startswith("/part1.dat"):
                self.send_response(200)
                self.send_header("Content-Length", str(len(chunk_bytes[0])))
                self.end_headers()
                self.wfile.write(chunk_bytes[0])
            elif self.path.startswith("/part2.dat"):
                self.send_response(200)
                self.send_header("Content-Length", str(len(chunk_bytes[1])))
                self.end_headers()
                self.wfile.write(chunk_bytes[1])
            elif self.path.startswith("/part3.dat"):
                self.send_response(200)
                self.send_header("Content-Length", str(len(chunk_bytes[2])))
                self.end_headers()
                self.wfile.write(chunk_bytes[2])
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    port_box[0] = port
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        cfg = ConfigManager(base_dir=tmp_path)
        logger = LogManager(tmp_path / "logs")
        upd = AutoUpdater(cfg, logger)

        # 1) Simula resposta version.json com versão mais nova (v9.9.9) apontando para .exe direto (padrão Monitor_Esportes)
        class _MockResp:
            status_code = 200

            def json(self):
                return {
                    "version": "9.9.9",
                    "release_notes": "Teste automatizado exe direto",
                    "download_url": f"http://127.0.0.1:{port}/Extractor_Template.exe",
                    "sha256": valid_exe_sha,
                }

        monkeypatch.setattr(upd, "_http_get", lambda url, stream=False, timeout=15: _MockResp())
        st = upd.check_for_updates(user="tester")
        assert st["update_available"] is True
        assert st["remote_version"] == "9.9.9"
        assert st["state"] == "available"

        # 2) Valida transição síncrona anti-race-condition em start_download_and_apply()
        monkeypatch.undo()
        monkeypatch.setattr("app.core.auto_updater.get_app_dir", lambda: tmp_path)
        monkeypatch.setattr("app.core.auto_updater.is_frozen", lambda: True)
        swapped = []
        monkeypatch.setattr(upd, "_launch_swap_script", lambda cur, staged: swapped.append(staged))
        res_start = upd.start_download_and_apply(user="tester")
        assert res_start["ok"] is True
        assert res_start["status"]["state"] == "downloading"
        for _ in range(100):
            if len(swapped) >= 1 or upd.get_status()["state"] == "error":
                break
            time.sleep(0.05)
        assert upd.get_status()["state"] == "ready", upd.get_status()
        assert upd.get_status()["progress_pct"] == 100
        assert len(swapped) == 1 and swapped[0].read_bytes() == fake_exe

        # 3) Valida rejeição de página HTML (sem cabeçalho PE 'MZ') e rejeição de SHA-256 inválido
        upd._download_and_swap_worker(f"http://127.0.0.1:{port}/blocked.exe", "", "tester")
        assert upd.get_status()["state"] == "error"
        assert len(swapped) == 1

        upd._download_and_swap_worker(f"http://127.0.0.1:{port}/pkg.zip", "0" * 64, "tester")
        assert upd.get_status()["state"] == "error"
        assert len(swapped) == 1

        # 4) Valida compatibilidade retroativa com .zip
        upd._download_and_swap_worker(f"http://127.0.0.1:{port}/pkg.zip", valid_zip_sha, "tester")
        assert upd.get_status()["state"] == "ready"
        assert len(swapped) == 2 and swapped[1].read_bytes() == fake_exe

        # 5) Valida fallback corporativo em partes (.dat) via raw.githubusercontent.com quando Releases é resetado pelo proxy
        monkeypatch.setattr(
            upd,
            "_download_file_resilient",
            lambda url, dest: (_ for _ in ()).throw(RuntimeError("curl: (56) Recv failure: Connection was reset")),
        )
        upd._download_and_swap_worker(
            f"http://127.0.0.1:{port}/Extractor_Template.exe",
            valid_exe_sha,
            "tester",
            f"http://127.0.0.1:{port}/manifest.json",
        )
        assert upd.get_status()["state"] == "ready", upd.get_status()
        assert len(swapped) == 3 and swapped[2].read_bytes() == fake_exe
    finally:
        srv.shutdown()


def test_v110_pdf_report_batch_queue_and_dashboard_history(client):
    """Valida Fila em Lote (2 vídeos), geração automática de templates, Dashboard de Histórico e Relatório PDF."""
    tc, tmp_path = client
    headers = _login(tc)

    b1 = tc.post("/api/brands", headers=headers, json={"name": "Havaianas"}).json()["brand"]
    b2 = tc.post("/api/brands", headers=headers, json={"name": "Itaú", "aliases": ["Itau"]}).json()["brand"]

    v1 = _create_synthetic_sports_video(tmp_path / "lote_jogo_1.mp4")
    v2 = _create_synthetic_sports_video(tmp_path / "lote_jogo_2.mp4")

    # 1) Adiciona 2 vídeos na Fila em Lote
    add = tc.post("/api/queue/add", headers=headers, json={"paths": [str(v1), str(v2)], "source_type": "local"})
    assert add.status_code == 200
    assert add.json()["queue"]["total"] == 2

    # 2) Inicia processamento automático da fila com geração automática de templates
    st = tc.post(
        "/api/queue/start",
        headers=headers,
        json={
            "brand_ids": [b1["id"], b2["id"]],
            "engine_mode": "local",
            "speed_profile": "detailed",
            "auto_generate_templates": True,
            "export_yolo": True,
        },
    )
    assert st.status_code == 200

    q = {}
    for _ in range(180):
        q = tc.get("/api/queue", headers=headers).json()
        if not q["running"] and q["pending"] == 0:
            break
        time.sleep(0.25)

    assert q["completed"] == 2, q
    assert all(it["detections_count"] >= 2 and it["templates_generated"] >= 2 for it in q["items"])

    # 3) Valida Relatório Executivo PDF (stream direto + salvamento local em relatorios/ + Salvar Como + segurança)
    pdf = tc.post("/api/scan/report-pdf", headers=headers)
    assert pdf.status_code == 200, pdf.text
    assert pdf.headers["content-type"].startswith("application/pdf")
    assert pdf.content.startswith(b"%PDF-")
    assert len(pdf.content) > 3000

    saved_pdf = tc.post("/api/scan/report-pdf/save", headers=headers)
    assert saved_pdf.status_code == 200, saved_pdf.text
    sp = saved_pdf.json()
    assert sp["ok"] is True and sp["kind"] == "pdf"
    saved_path = Path(sp["file_path"])
    assert saved_path.exists() and saved_path.suffix == ".pdf"
    assert saved_path.read_bytes().startswith(b"%PDF-")
    assert sp["detections_count"] >= 2

    # Download via fallback endpoint e bloqueio de path traversal fora de relatorios/templates
    dl = tc.get("/api/exports/download", headers=headers, params={"path": str(saved_path)})
    assert dl.status_code == 200 and dl.content.startswith(b"%PDF-")
    bad = tc.post("/api/exports/open-file", headers=headers, json={"file_path": r"C:\Windows\System32\notepad.exe"})
    assert bad.status_code == 403

    # Salvar Cópia com diálogo nativo simulado
    copy_dest = tmp_path / "copia_usuario" / "meu_relatorio"
    tc.app.state.ctx.native_save_file_picker = lambda default_name, ftypes: str(copy_dest)
    sa = tc.post("/api/exports/save-as", headers=headers, json={"file_path": str(saved_path)})
    assert sa.status_code == 200 and sa.json()["ok"] is True
    assert Path(sa.json()["saved_path"]).read_bytes() == saved_path.read_bytes()

    # 4) Valida Dashboard Histórico & Gasto IA
    dash = tc.get("/api/dashboard/summary", headers=headers)
    assert dash.status_code == 200
    d = dash.json()
    assert d["total_jobs"] >= 2
    assert d["total_detections"] >= 4
    assert d["templates_on_disk"] >= 4
    assert len(d["recent_jobs"]) >= 2
    assert len(d["top_brands"]) >= 2


def test_v116_discover_all_brands_mode(client):
    """Valida modo 'Localizar qualquer marca' (brand_ids=[], discover_all_brands=True) descobrindo marcas não cadastradas."""
    tc, tmp_path = client
    headers = _login(tc)

    # Cadastra apenas 1 marca (Havaianas) e NÃO cadastra 'QUARTZOLITE' nem 'ITAU'
    tc.post("/api/brands", headers=headers, json={"name": "Havaianas"})

    # Cria vídeo curto com HAVAIANAS (cadastrada) e QUARTZOLITE (não cadastrada!)
    vid_path = tmp_path / "discover_all_test.mp4"
    w, h, fps = 640, 360, 10
    writer = cv2.VideoWriter(str(vid_path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
    for i in range(24):
        frame = np.zeros((h, w, 3), dtype=np.uint8)
        frame[:, :] = (35, 110, 40)
        cv2.rectangle(frame, (0, 0), (w, 120), (20, 25, 35), -1)
        # Simula header técnico no topo (deve ser ignorado pela descoberta!)
        cv2.putText(frame, "SP1-PR1-24/09/25 13:07:23-GSP", (10, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
        if i < 12:
            cv2.rectangle(frame, (80, 42), (560, 112), (255, 255, 255), -1)
            cv2.putText(frame, "HAVAIANAS", (125, 95), cv2.FONT_HERSHEY_SIMPLEX, 1.9, (20, 30, 210), 5, cv2.LINE_AA)
        else:
            # Simula troca de placa LED (fundo amarelo vibrante estilo Quartzolite)
            cv2.rectangle(frame, (30, 42), (610, 112), (30, 220, 250), -1)
            cv2.putText(frame, "QUARTZOLITE", (65, 95), cv2.FONT_HERSHEY_SIMPLEX, 1.7, (15, 70, 15), 5, cv2.LINE_AA)
            cv2.rectangle(frame, (0, 200), (640, 360), (25, 95, 55), -1)
        cv2.circle(frame, (100 + i * 18, 250), 16, (255, 255, 255), -1)
        writer.write(frame)
    writer.release()

    # Inicia varredura com brand_ids=[] e discover_all_brands=True
    r = tc.post(
        "/api/scan/start",
        headers=headers,
        json={
            "video_path": str(vid_path),
            "source_type": "local",
            "brand_ids": [],
            "discover_all_brands": True,
            "engine_mode": "local",
            "sample_fps": 2.0,
        },
    )
    assert r.status_code == 200, r.text
    snap = {}
    for _ in range(120):
        snap = tc.get("/api/scan/state", headers=headers).json()
        if snap["state"] in ("completed", "error", "cancelled"):
            break
        time.sleep(0.2)

    assert snap["state"] == "completed", snap
    assert snap["discover_all_brands"] is True
    found_names = {d["brand_name"].lower() for d in snap["detections"]}
    assert "havaianas" in found_names, f"Marca cadastrada não encontrada: {found_names}"
    assert any("quartz" in n for n in found_names), f"Marca não cadastrada QUARTZOLITE não descoberta: {found_names}"
    assert not any("sp1" in n for n in found_names), f"Header técnico vazou na descoberta: {found_names}"

    # Gera templates inclusive da marca descoberta automaticamente!
    gen = tc.post("/api/scan/generate-templates", headers=headers, json={"export_yolo": False})
    assert gen.status_code == 200, gen.text
    assert gen.json()["result"]["total_saved"] >= 2
