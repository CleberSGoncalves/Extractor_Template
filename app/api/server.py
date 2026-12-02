"""Aplicação FastAPI interna: Auth AD, Marcas, Servidor SMB, Motor de Visão, Templates, Logs e Updater."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import mimetypes
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.core.auth_ad import AuthManager
from app.core.auto_updater import AutoUpdater
from app.core.config_manager import ConfigManager
from app.core.database import Database
from app.core.log_manager import LogManager
from app.core.server_browser import ServerBrowser
from app.version import APP_NAME, APP_VERSION, ORGANIZATION, get_bundle_dir
from app.vision.batch_queue import BatchQueueManager
from app.vision.gemini_detector import GeminiBrandDetector
from app.vision.hybrid_engine import HybridScanEngine
from app.vision.local_detector import LocalBrandDetector
from app.vision.report_pdf import build_executive_pdf
from app.vision.template_exporter import TemplateExporter
from app.vision.video_pipeline import probe_video_metadata


# --- Schemas ---
class LoginRequest(BaseModel):
    username: str
    password: str


class BrandCreateRequest(BaseModel):
    name: str
    aliases: List[str] = []
    color: Optional[str] = None


class BrandBulkRequest(BaseModel):
    names: List[str]


class BrandUpdateRequest(BaseModel):
    name: Optional[str] = None
    aliases: Optional[List[str]] = None
    color: Optional[str] = None
    active: Optional[bool] = None


class ServerTestRequest(BaseModel):
    path: str
    use_session_credentials: bool = True
    custom_username: str = ""
    custom_password: str = ""


class VideoInspectRequest(BaseModel):
    path: str
    source_type: str = "local"


class GeminiTestRequest(BaseModel):
    api_key: Optional[str] = None
    model: Optional[str] = None


class ScanEstimateRequest(BaseModel):
    duration_sec: float
    brands_count: int = 1
    engine_mode: str = "gemini"
    sample_fps: Optional[float] = None


class ScanStartRequest(BaseModel):
    video_path: str
    source_type: str = "local"
    brand_ids: List[int] = []
    discover_all_brands: bool = False
    engine_mode: str = "local"
    sample_fps: Optional[float] = None
    min_confidence: Optional[float] = None
    max_duration_sec: Optional[float] = None
    speed_profile: Optional[str] = None
    start_sec: Optional[float] = None
    end_sec: Optional[float] = None


class DetectionUpdateRequest(BaseModel):
    approved: Optional[bool] = None
    box: Optional[List[int]] = None


class SelectBestRequest(BaseModel):
    max_per_brand: int = 12
    min_confidence: float = 0.0


class GenerateTemplatesRequest(BaseModel):
    detection_ids: Optional[List[str]] = None
    export_yolo: bool = False
    padding_pct: Optional[float] = None
    save_full_frame: Optional[bool] = None


class PromoteRefRequest(BaseModel):
    folder_name: str
    filename: str
    brand_name: str


class QueueAddRequest(BaseModel):
    paths: List[str]
    source_type: str = "local"


class QueueStartRequest(BaseModel):
    brand_ids: List[int] = []
    discover_all_brands: bool = False
    engine_mode: str = "local"
    speed_profile: str = "balanced"
    auto_generate_templates: bool = True
    export_yolo: bool = False


class ExportFileActionRequest(BaseModel):
    file_path: str


class WebSocketHub:
    """Gerencia conexões WebSocket ativas e faz broadcast thread-safe a partir de workers."""

    def __init__(self) -> None:
        self._connections: Set[WebSocket] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._connections.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._connections.discard(ws)

    def broadcast_threadsafe(self, payload: Dict[str, Any]) -> None:
        if not self._loop or not self._connections:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._broadcast(payload), self._loop)
        except Exception:
            pass

    async def _broadcast(self, payload: Dict[str, Any]) -> None:
        dead: List[WebSocket] = []
        for ws in list(self._connections):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._connections.discard(ws)


class AppContext:
    """Agrega todos os serviços do aplicativo (facilita testes isolados com base_dir temporário)."""

    def __init__(self, base_dir: Optional[Path] = None):
        self.config = ConfigManager(base_dir=base_dir)
        self.logger = LogManager(self.config.logs_dir)
        self.db = Database(self.config.data_dir / "extractor.db")
        self.auth = AuthManager(self.config, self.db, self.logger)
        self.server_browser = ServerBrowser(self.logger)
        self.local_detector = LocalBrandDetector(self.logger, self.config.brand_refs_dir)
        self.gemini_detector = GeminiBrandDetector(self.config, self.logger)
        self.exporter = TemplateExporter(self.config, self.logger)
        self.updater = AutoUpdater(self.config, self.logger)
        self.ws_hub = WebSocketHub()
        self.engine = HybridScanEngine(
            config=self.config,
            db=self.db,
            logger=self.logger,
            local_detector=self.local_detector,
            gemini_detector=self.gemini_detector,
            event_callback=self.ws_hub.broadcast_threadsafe,
        )
        self.queue = BatchQueueManager(
            engine=self.engine,
            exporter=self.exporter,
            db=self.db,
            logger=self.logger,
            event_callback=self.ws_hub.broadcast_threadsafe,
        )
        # Encaminha logs em tempo real para WebSocket
        self.logger.add_listener(lambda entry: self.ws_hub.broadcast_threadsafe({"type": "log", "entry": entry}))
        # Handler opcional injetado pelo PyWebView para diálogos nativos do Windows
        self.native_file_picker = None
        self.native_multi_file_picker = None
        self.native_folder_picker = None
        self.native_save_file_picker = None


def _extract_token(authorization: Optional[str], query_token: Optional[str]) -> str:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    return (query_token or "").strip()


def _stream_file_range(file_path: Path, request: Request) -> Response:
    """Streaming de vídeo com suporte completo a HTTP Range (seek instantâneo no <video>)."""
    file_size = file_path.stat().st_size
    content_type = mimetypes.guess_type(str(file_path))[0] or "video/mp4"
    range_header = request.headers.get("range")

    if not range_header:
        return FileResponse(str(file_path), media_type=content_type)

    # Parse 'bytes=start-end'
    try:
        units, rng = range_header.split("=", 1)
        if units.strip().lower() != "bytes":
            raise ValueError()
        start_s, end_s = rng.split("-", 1)
        start = int(start_s) if start_s.strip() else 0
        end = int(end_s) if end_s.strip() else min(start + 2 * 1024 * 1024 - 1, file_size - 1)
        end = min(end, file_size - 1)
        if start > end or start < 0:
            raise ValueError()
    except Exception:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})

    chunk_size = 512 * 1024
    content_length = end - start + 1

    def iter_bytes():
        with file_path.open("rb") as fh:
            fh.seek(start)
            remaining = content_length
            while remaining > 0:
                data = fh.read(min(chunk_size, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
    }
    return StreamingResponse(iter_bytes(), status_code=206, media_type=content_type, headers=headers)


def create_app(base_dir: Optional[Path] = None) -> FastAPI:
    ctx = AppContext(base_dir=base_dir)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        loop = asyncio.get_running_loop()
        ctx.ws_hub.bind_loop(loop)
        ctx.logger.bind_event_loop(loop)
        hw = ctx.config.get_hardware_info()
        ctx.logger.log(
            f"{APP_NAME} v{APP_VERSION} iniciado ({hw['acceleration_label']} | {hw['cpu_cores_logical']} threads | {hw['ram_gb']} GB RAM).",
            "SUCCESS",
            "SYSTEM",
        )
        yield

    app = FastAPI(title=f"{APP_NAME} ({ORGANIZATION})", version=APP_VERSION, lifespan=lifespan)
    app.state.ctx = ctx

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    web_dir = get_bundle_dir() / "app" / "web"
    if web_dir.exists():
        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

    def require_user(
        authorization: Optional[str] = Header(default=None),
        token: Optional[str] = Query(default=None),
    ) -> Dict[str, Any]:
        tok = _extract_token(authorization, token)
        sess = ctx.auth.validate_token(tok)
        if not sess:
            raise HTTPException(status_code=401, detail="Sessão inválida ou expirada. Faça login novamente.")
        return sess

    # --- Frontend Root ---
    @app.get("/", response_class=HTMLResponse)
    def serve_index():
        idx = web_dir / "index.html"
        if not idx.exists():
            return HTMLResponse("<h1>Extractor Template — Interface não encontrada</h1>", status_code=500)
        return HTMLResponse(idx.read_text(encoding="utf-8"))

    # --- Health & System ---
    @app.get("/api/health")
    def health():
        return {
            "status": "ok",
            "app_name": APP_NAME,
            "organization": ORGANIZATION,
            "version": APP_VERSION,
            "hardware": ctx.config.get_hardware_info(),
            "ad_status": ctx.auth.check_ad_reachability(),
            "allow_local_fallback": bool(ctx.config.get_ldap_config().get("allow_local_fallback", True)),
        }

    # --- Auth AD ---
    @app.post("/api/auth/login")
    def auth_login(req: LoginRequest):
        ok, sess, msg = ctx.auth.login(req.username, req.password)
        if not ok or not sess:
            raise HTTPException(status_code=401, detail=msg)
        return {
            "ok": True,
            "message": msg,
            "token": sess["token"],
            "user": {
                "username": sess["username"],
                "full_name": sess["full_name"],
                "email": sess["email"],
                "department": sess["department"],
                "auth_type": sess["auth_type"],
                "role": sess["role"],
                "server_verified": sess["server_verified"],
                "server_verified_path": sess["server_verified_path"],
            },
            "gemini_ready": ctx.config.is_gemini_ready(),
        }

    @app.get("/api/auth/me")
    def auth_me(sess: Dict[str, Any] = Depends(require_user)):
        return {
            "user": {
                "username": sess["username"],
                "full_name": sess["full_name"],
                "email": sess["email"],
                "department": sess["department"],
                "auth_type": sess["auth_type"],
                "role": sess["role"],
                "server_verified": sess["server_verified"],
                "server_verified_path": sess["server_verified_path"],
                "server_verified_at": sess.get("server_verified_at", ""),
            },
            "gemini_ready": ctx.config.is_gemini_ready(),
            "version": APP_VERSION,
            "hardware": ctx.config.get_hardware_info(),
        }

    @app.post("/api/auth/logout")
    def auth_logout(sess: Dict[str, Any] = Depends(require_user)):
        ctx.auth.logout(sess["token"])
        return {"ok": True}

    @app.get("/api/ldap/config")
    def ldap_get(sess: Dict[str, Any] = Depends(require_user)):
        return ctx.config.get_public_ldap_config()

    @app.post("/api/ldap/config")
    def ldap_update(payload: Dict[str, Any], sess: Dict[str, Any] = Depends(require_user)):
        updated = ctx.config.update_ldap_config(payload)
        ctx.logger.log("Configurações do Active Directory atualizadas.", "INFO", "AUTH", user=sess["username"])
        return updated

    @app.post("/api/ldap/test")
    def ldap_test(payload: Optional[Dict[str, Any]] = None, sess: Dict[str, Any] = Depends(require_user)):
        return ctx.auth.test_ldap_connection(override_cfg=payload)

    # --- Brands ---
    @app.get("/api/brands")
    def brands_list(active_only: bool = False, sess: Dict[str, Any] = Depends(require_user)):
        brands = ctx.db.list_brands(active_only=active_only)
        batches = ctx.exporter.list_batches()
        counts: Dict[str, int] = {}
        for b in batches:
            key = b["brand_name"].lower()
            counts[key] = counts.get(key, 0) + b["count"]
        for br in brands:
            br["templates_count"] = counts.get(br["name"].lower(), 0)
        return {"brands": brands}

    @app.post("/api/brands")
    def brands_create(req: BrandCreateRequest, sess: Dict[str, Any] = Depends(require_user)):
        try:
            brand = ctx.db.create_brand(
                name=req.name, aliases=req.aliases, color=req.color, created_by=sess["username"]
            )
            ctx.logger.log(f"Marca cadastrada: '{brand['name']}'.", "SUCCESS", "BRANDS", user=sess["username"])
            return {"ok": True, "brand": brand}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Não foi possível cadastrar a marca: {exc}")

    @app.post("/api/brands/bulk")
    def brands_bulk(req: BrandBulkRequest, sess: Dict[str, Any] = Depends(require_user)):
        created = []
        skipped = []
        for raw in req.names:
            name = " ".join(str(raw).strip().split())
            if not name:
                continue
            try:
                created.append(ctx.db.create_brand(name=name, created_by=sess["username"]))
            except Exception:
                skipped.append(name)
        ctx.logger.log(
            f"Importação em lote: {len(created)} marca(s) cadastrada(s), {len(skipped)} ignorada(s).",
            "INFO",
            "BRANDS",
            user=sess["username"],
        )
        return {"ok": True, "created": created, "skipped": skipped}

    @app.put("/api/brands/{brand_id}")
    def brands_update(brand_id: int, req: BrandUpdateRequest, sess: Dict[str, Any] = Depends(require_user)):
        try:
            updated = ctx.db.update_brand(
                brand_id=brand_id,
                name=req.name,
                aliases=req.aliases,
                color=req.color,
                active=req.active,
            )
            if not updated:
                raise HTTPException(status_code=404, detail="Marca não encontrada.")
            ctx.logger.log(f"Marca atualizada: '{updated['name']}'.", "INFO", "BRANDS", user=sess["username"])
            return {"ok": True, "brand": updated}
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/brands/{brand_id}")
    def brands_delete(brand_id: int, sess: Dict[str, Any] = Depends(require_user)):
        brand = ctx.db.get_brand(brand_id)
        if not brand:
            raise HTTPException(status_code=404, detail="Marca não encontrada.")
        ctx.db.delete_brand(brand_id)
        ctx.logger.log(f"Marca removida: '{brand['name']}'.", "WARNING", "BRANDS", user=sess["username"])
        return {"ok": True}

    @app.post("/api/brands/{brand_id}/reference")
    async def brand_upload_ref(
        brand_id: int, file: UploadFile = File(...), sess: Dict[str, Any] = Depends(require_user)
    ):
        brand = ctx.db.get_brand(brand_id)
        if not brand:
            raise HTTPException(status_code=404, detail="Marca não encontrada.")
        ext = Path(file.filename or "logo.png").suffix.lower() or ".png"
        if ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
            raise HTTPException(status_code=400, detail="Envie uma imagem PNG, JPG ou WEBP.")
        fname = f"ref_{brand_id}_{uuid.uuid4().hex[:8]}{ext}"
        dest = ctx.config.brand_refs_dir / fname
        content = await file.read()
        dest.write_bytes(content)
        refs = list(brand.get("reference_images") or []) + [fname]
        updated = ctx.db.update_brand(brand_id, reference_images=refs)
        ctx.logger.log(
            f"Logo de referência adicionado à marca '{brand['name']}'.", "SUCCESS", "BRANDS", user=sess["username"]
        )
        return {"ok": True, "brand": updated, "filename": fname}

    @app.delete("/api/brands/{brand_id}/reference/{filename}")
    def brand_delete_ref(brand_id: int, filename: str, sess: Dict[str, Any] = Depends(require_user)):
        brand = ctx.db.get_brand(brand_id)
        if not brand:
            raise HTTPException(status_code=404, detail="Marca não encontrada.")
        refs = [r for r in (brand.get("reference_images") or []) if r != filename]
        (ctx.config.brand_refs_dir / Path(filename).name).unlink(missing_ok=True)
        updated = ctx.db.update_brand(brand_id, reference_images=refs)
        return {"ok": True, "brand": updated}

    @app.get("/api/brand-refs/{filename}")
    def brand_ref_file(filename: str, sess: Dict[str, Any] = Depends(require_user)):
        target = (ctx.config.brand_refs_dir / Path(filename).name).resolve()
        if not target.exists():
            raise HTTPException(status_code=404, detail="Referência não encontrada.")
        return FileResponse(str(target))

    # --- Settings & Gemini ---
    @app.get("/api/settings")
    def settings_get(sess: Dict[str, Any] = Depends(require_user)):
        return {
            "settings": ctx.config.get_public_settings(),
            "gemini_ready": ctx.config.is_gemini_ready(),
            "server_verified": sess["server_verified"],
            "server_verified_path": sess["server_verified_path"],
        }

    @app.put("/api/settings")
    def settings_put(patch: Dict[str, Any], sess: Dict[str, Any] = Depends(require_user)):
        old_server_path = ctx.config.get_settings().get("server", {}).get("path", "")
        updated = ctx.config.update_settings(patch)
        new_server_path = updated.get("server", {}).get("path", "")
        # Se o caminho do servidor mudou, exige novo teste de permissão
        if new_server_path != old_server_path:
            ctx.db.update_session_server_status(sess["token"], False, "")
        ctx.logger.log("Configurações do sistema salvas.", "INFO", "CONFIG", user=sess["username"])
        return {
            "ok": True,
            "settings": updated,
            "gemini_ready": ctx.config.is_gemini_ready(),
            "server_verified": False if new_server_path != old_server_path else sess["server_verified"],
        }

    @app.post("/api/gemini/test")
    def gemini_test(req: GeminiTestRequest, sess: Dict[str, Any] = Depends(require_user)):
        res = ctx.gemini_detector.test_api_key(api_key_override=req.api_key, model_override=req.model)
        res["gemini_ready"] = ctx.config.is_gemini_ready()
        return res

    # --- Server SMB/UNC ---
    @app.post("/api/server/test")
    def server_test(req: ServerTestRequest, sess: Dict[str, Any] = Depends(require_user)):
        ldap_cfg = ctx.config.get_ldap_config()
        session_creds = (
            ctx.auth.get_session_credentials(sess["token"]) if req.use_session_credentials else None
        )
        res = ctx.server_browser.test_access(
            server_path=req.path,
            user_label=sess["username"],
            session_creds=session_creds,
            custom_username=req.custom_username,
            custom_password=req.custom_password,
            domain=ldap_cfg.get("netbios_domain", "GRUPOIBOPE"),
        )
        # Salva caminho nas configurações e grava aprovação na sessão do usuário
        ctx.config.update_settings(
            {
                "server": {
                    "path": req.path.strip(),
                    "use_session_credentials": req.use_session_credentials,
                    "custom_username": req.custom_username.strip(),
                }
            }
        )
        ctx.db.update_session_server_status(sess["token"], bool(res.get("ok")), res.get("path", ""))
        res["server_verified"] = bool(res.get("ok"))
        return res

    @app.get("/api/server/browse")
    def server_browse(
        subpath: str = "",
        search: str = "",
        sess: Dict[str, Any] = Depends(require_user),
    ):
        if not sess.get("server_verified") or not sess.get("server_verified_path"):
            raise HTTPException(
                status_code=403,
                detail="Servidor de vídeos ainda não foi testado e aprovado para o seu usuário. Vá em Configurações > Testar Permissão.",
            )
        try:
            return ctx.server_browser.list_directory(
                root_path=sess["server_verified_path"],
                rel_subpath=subpath,
                search=search,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # --- Video Selection & Streaming ---
    @app.post("/api/video/pick-local")
    def video_pick_local(sess: Dict[str, Any] = Depends(require_user)):
        """Abre seletor nativo de arquivos do Windows (PyWebView ou Tkinter fallback) sem fazer upload."""
        chosen: Optional[str] = None
        if callable(ctx.native_file_picker):
            chosen = ctx.native_file_picker()
        else:
            try:
                import tkinter as tk
                from tkinter import filedialog

                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                chosen = filedialog.askopenfilename(
                    title="Selecionar Vídeo para Extração de Templates",
                    filetypes=[
                        ("Vídeos", "*.mp4 *.mkv *.avi *.mov *.ts *.m4v *.wmv *.webm"),
                        ("Todos os arquivos", "*.*"),
                    ],
                )
                root.destroy()
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"Não foi possível abrir o seletor de arquivos: {exc}")

        if not chosen:
            return {"cancelled": True}
        try:
            meta = probe_video_metadata(chosen)
            ctx.logger.log(
                f"Vídeo local carregado: '{meta['name']}' ({meta['width']}x{meta['height']}, {meta['duration_formatted']}).",
                "INFO",
                "VIDEO",
                user=sess["username"],
            )
            return {"cancelled": False, "video": meta}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/video/upload")
    async def video_upload(file: UploadFile = File(...), sess: Dict[str, Any] = Depends(require_user)):
        """Fallback para carregar vídeo via input file (útil em testes automatizados/browser)."""
        uploads_dir = ctx.config.cache_dir / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(file.filename or "video.mp4").name
        dest = uploads_dir / f"{uuid.uuid4().hex[:6]}_{safe_name}"
        with dest.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                out.write(chunk)
        meta = probe_video_metadata(str(dest))
        ctx.logger.log(
            f"Vídeo enviado: '{meta['name']}' ({meta['width']}x{meta['height']}, {meta['duration_formatted']}).",
            "INFO",
            "VIDEO",
            user=sess["username"],
        )
        return {"ok": True, "video": meta}

    @app.post("/api/video/inspect")
    def video_inspect(req: VideoInspectRequest, sess: Dict[str, Any] = Depends(require_user)):
        try:
            meta = probe_video_metadata(req.path)
            ctx.logger.log(
                f"Vídeo ({req.source_type}) carregado: '{meta['name']}' ({meta['width']}x{meta['height']}, {meta['duration_formatted']}).",
                "INFO",
                "VIDEO",
                user=sess["username"],
            )
            return {"ok": True, "video": meta}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/video/stream")
    def video_stream(
        request: Request,
        path: str = Query(...),
        sess: Dict[str, Any] = Depends(require_user),
    ):
        p = Path(path)
        if not p.exists() or not p.is_file():
            raise HTTPException(status_code=404, detail="Vídeo não encontrado.")
        return _stream_file_range(p, request)

    # --- Scan / Processamento ---
    @app.post("/api/scan/estimate")
    def scan_estimate(req: ScanEstimateRequest, sess: Dict[str, Any] = Depends(require_user)):
        return ctx.gemini_detector.estimate_cost(
            duration_sec=req.duration_sec,
            brands_count=req.brands_count,
            engine_mode=req.engine_mode,
            sample_fps=req.sample_fps,
        )

    @app.post("/api/scan/start")
    def scan_start(req: ScanStartRequest, sess: Dict[str, Any] = Depends(require_user)):
        if req.discover_all_brands:
            # Usa todas as marcas ativas cadastradas como catálogo de referência + descobre marcas novas no vídeo
            brands = [b for b in ctx.db.list_brands() if b.get("active", True)]
        else:
            brands = ctx.db.get_brands_by_ids(req.brand_ids)
            if not brands:
                raise HTTPException(status_code=400, detail="Selecione pelo menos uma marca válida (ou ative 'Localizar qualquer marca').")
        try:
            snap = ctx.engine.start_scan(
                video_path=req.video_path,
                source_type=req.source_type,
                brands=brands,
                engine_mode=req.engine_mode,
                user=sess["username"],
                sample_fps_override=req.sample_fps,
                min_conf_override=req.min_confidence,
                max_duration_sec=req.max_duration_sec,
                speed_profile=req.speed_profile,
                start_sec=req.start_sec,
                end_sec=req.end_sec,
                discover_all_brands=req.discover_all_brands,
            )
            return {"ok": True, "scan": snap}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/scan/pause")
    def scan_pause(sess: Dict[str, Any] = Depends(require_user)):
        return {"ok": True, "scan": ctx.engine.pause()}

    @app.post("/api/scan/resume")
    def scan_resume(sess: Dict[str, Any] = Depends(require_user)):
        return {"ok": True, "scan": ctx.engine.resume()}

    @app.post("/api/scan/cancel")
    def scan_cancel(sess: Dict[str, Any] = Depends(require_user)):
        return {"ok": True, "scan": ctx.engine.cancel()}

    @app.get("/api/scan/state")
    def scan_state(sess: Dict[str, Any] = Depends(require_user)):
        return ctx.engine.get_snapshot()

    @app.patch("/api/scan/detection/{det_id}")
    def scan_update_detection(
        det_id: str, req: DetectionUpdateRequest, sess: Dict[str, Any] = Depends(require_user)
    ):
        updated = ctx.engine.update_detection(det_id, approved=req.approved, box=req.box)
        if not updated:
            raise HTTPException(status_code=404, detail="Detecção não encontrada.")
        return {"ok": True, "detection": updated}

    @app.post("/api/scan/select-best")
    def scan_select_best(req: SelectBestRequest, sess: Dict[str, Any] = Depends(require_user)):
        return ctx.engine.select_best_detections(
            max_per_brand=req.max_per_brand, min_confidence=req.min_confidence
        )

    @app.get("/api/scan/detection/{det_id}/frame")
    def scan_det_frame(det_id: str, sess: Dict[str, Any] = Depends(require_user)):
        det = ctx.engine.get_detection_by_id(det_id)
        if not det or not Path(det["frame_file"]).exists():
            raise HTTPException(status_code=404, detail="Frame não encontrado.")
        return FileResponse(det["frame_file"], media_type="image/jpeg")

    @app.get("/api/scan/detection/{det_id}/thumb")
    def scan_det_thumb(det_id: str, sess: Dict[str, Any] = Depends(require_user)):
        det = ctx.engine.get_detection_by_id(det_id)
        if not det or not Path(det["thumb_file"]).exists():
            raise HTTPException(status_code=404, detail="Miniatura não encontrada.")
        return FileResponse(det["thumb_file"], media_type="image/jpeg")

    @app.post("/api/scan/generate-templates")
    def scan_generate_templates(req: GenerateTemplatesRequest, sess: Dict[str, Any] = Depends(require_user)):
        approved = ctx.engine.get_approved_detections(det_ids=req.detection_ids)
        if not approved:
            raise HTTPException(status_code=400, detail="Nenhuma detecção aprovada selecionada para recorte.")
        snap = ctx.engine.get_snapshot()
        try:
            result = ctx.exporter.generate_templates(
                detections=approved,
                video_meta=snap.get("video_meta") or {},
                engine_mode=snap.get("engine_mode") or "local",
                user=sess["username"],
                export_yolo=req.export_yolo,
                padding_pct=req.padding_pct,
                save_full_frame=req.save_full_frame,
            )
            ctx.db.increment_job_templates(snap.get("job_id", ""), int(result.get("total_saved", 0)))
            return {"ok": True, "result": result}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # --- Relatório Executivo PDF ---
    def _sanitize_export_stem(raw: str, fallback: str = "relatorio") -> str:
        clean = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip()).strip("._-")
        return clean[:48] or fallback

    def _resolve_allowed_export_file(raw_path: str) -> Path:
        if not raw_path or not str(raw_path).strip():
            raise HTTPException(status_code=400, detail="Caminho do arquivo não informado.")
        target = Path(raw_path).resolve()
        allowed_roots = [
            ctx.config.get_reports_dir().resolve(),
            ctx.config.get_templates_dir().resolve(),
        ]
        if not any(target == r or r in target.parents for r in allowed_roots):
            raise HTTPException(status_code=403, detail="Acesso negado fora das pastas de relatórios/templates.")
        if not target.exists() or not target.is_file():
            raise HTTPException(status_code=404, detail="Arquivo exportado não encontrado no disco.")
        return target

    @app.post("/api/scan/report-pdf")
    def scan_report_pdf(sess: Dict[str, Any] = Depends(require_user)):
        snap = ctx.engine.get_snapshot()
        all_dets = ctx.engine.get_approved_detections(det_ids=[d["id"] for d in snap.get("detections") or []])
        if not all_dets:
            raise HTTPException(status_code=400, detail="Processe um vídeo com pelo menos 1 detecção antes de gerar o PDF.")
        try:
            pdf_bytes = build_executive_pdf(
                video_meta=snap.get("video_meta") or {},
                detections=all_dets,
                engine_mode=snap.get("engine_mode") or "local",
                progress=snap.get("progress") or {},
                user=sess.get("full_name") or sess["username"],
            )
            vid_stem = _sanitize_export_stem(Path(snap.get("video_meta", {}).get("name", "relatorio")).stem)
            ctx.logger.log(f"Relatório Executivo PDF gerado para '{vid_stem}'.", "SUCCESS", "REPORT", user=sess["username"])
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={"Content-Disposition": f'attachment; filename="Relatorio_Repucom_{vid_stem}.pdf"'},
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Erro ao gerar relatório PDF: {exc}")

    @app.post("/api/scan/report-pdf/save")
    def scan_report_pdf_save(sess: Dict[str, Any] = Depends(require_user)):
        """Gera e salva o Relatório Executivo PDF diretamente na pasta local 'relatorios/' e retorna o caminho completo."""
        snap = ctx.engine.get_snapshot()
        all_dets = ctx.engine.get_approved_detections(det_ids=[d["id"] for d in snap.get("detections") or []])
        if not all_dets:
            raise HTTPException(status_code=400, detail="Processe um vídeo com pelo menos 1 detecção antes de gerar o PDF.")
        try:
            pdf_bytes = build_executive_pdf(
                video_meta=snap.get("video_meta") or {},
                detections=all_dets,
                engine_mode=snap.get("engine_mode") or "local",
                progress=snap.get("progress") or {},
                user=sess.get("full_name") or sess["username"],
            )
            vid_stem = _sanitize_export_stem(Path(snap.get("video_meta", {}).get("name", "relatorio")).stem)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            reports_dir = ctx.config.get_reports_dir()
            out_path = (reports_dir / f"Relatorio_Repucom_{vid_stem}_{stamp}.pdf").resolve()
            out_path.write_bytes(pdf_bytes)
            ctx.logger.log(
                f"Relatório Executivo PDF salvo em '{out_path}' ({len(all_dets)} detecções, {round(len(pdf_bytes)/1024.0, 1)} KB).",
                "SUCCESS",
                "REPORT",
                user=sess["username"],
            )
            return {
                "ok": True,
                "kind": "pdf",
                "filename": out_path.name,
                "file_path": str(out_path),
                "folder_path": str(out_path.parent),
                "size_bytes": len(pdf_bytes),
                "size_kb": round(len(pdf_bytes) / 1024.0, 1),
                "detections_count": len(all_dets),
                "can_save_as": ctx.native_save_file_picker is not None,
            }
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Erro ao gerar/salvar relatório PDF: {exc}")

    @app.post("/api/exports/open-file")
    def exports_open_file(req: ExportFileActionRequest, sess: Dict[str, Any] = Depends(require_user)):
        target = _resolve_allowed_export_file(req.file_path)
        try:
            if os.name == "nt":
                os.startfile(str(target))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(target)])
            return {"ok": True, "file_path": str(target)}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Não foi possível abrir o arquivo: {exc}")

    @app.post("/api/exports/reveal-folder")
    def exports_reveal_folder(req: ExportFileActionRequest, sess: Dict[str, Any] = Depends(require_user)):
        target = _resolve_allowed_export_file(req.file_path)
        try:
            if os.name == "nt":
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target.parent)])
            return {"ok": True, "folder_path": str(target.parent)}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Não foi possível abrir a pasta: {exc}")

    @app.post("/api/exports/save-as")
    def exports_save_as(req: ExportFileActionRequest, sess: Dict[str, Any] = Depends(require_user)):
        target = _resolve_allowed_export_file(req.file_path)
        if ctx.native_save_file_picker is None:
            return {"ok": False, "fallback_download": True, "filename": target.name}
        ext = target.suffix.lower()
        if ext == ".pdf":
            ftypes = ("Relatório PDF (*.pdf)", "Todos os arquivos (*.*)")
        elif ext == ".zip":
            ftypes = ("Pacote ZIP (*.zip)", "Todos os arquivos (*.*)")
        else:
            ftypes = ("Todos os arquivos (*.*)",)
        try:
            chosen = ctx.native_save_file_picker(target.name, ftypes)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Erro ao abrir diálogo Salvar Como: {exc}")
        if not chosen:
            return {"ok": False, "cancelled": True}
        dest = Path(str(chosen))
        if ext and dest.suffix.lower() != ext:
            dest = dest.with_suffix(ext)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, dest)
        ctx.logger.log(f"Cópia de '{target.name}' salva em '{dest}'.", "SUCCESS", "REPORT", user=sess["username"])
        return {"ok": True, "saved_path": str(dest.resolve()), "folder_path": str(dest.parent.resolve())}

    @app.get("/api/exports/download")
    def exports_download(path: str = Query(...), sess: Dict[str, Any] = Depends(require_user)):
        target = _resolve_allowed_export_file(path)
        media = "application/pdf" if target.suffix.lower() == ".pdf" else "application/zip"
        return FileResponse(str(target), media_type=media, filename=target.name)

    # --- Dashboard Histórico & Custos Gemini ---
    @app.get("/api/dashboard/summary")
    def dashboard_summary(sess: Dict[str, Any] = Depends(require_user)):
        summary = ctx.db.get_dashboard_summary()
        batches = ctx.exporter.list_batches()
        summary["batches_on_disk"] = len(batches)
        summary["templates_on_disk"] = sum(b["count"] for b in batches)
        return summary

    # --- Fila em Lote (Batch Queue) ---
    @app.get("/api/queue")
    def queue_get(sess: Dict[str, Any] = Depends(require_user)):
        return ctx.queue.get_snapshot()

    @app.post("/api/queue/pick-local")
    def queue_pick_local(sess: Dict[str, Any] = Depends(require_user)):
        chosen: List[str] = []
        if callable(ctx.native_multi_file_picker):
            chosen = ctx.native_multi_file_picker() or []
        else:
            try:
                import tkinter as tk
                from tkinter import filedialog

                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                files = filedialog.askopenfilenames(
                    title="Selecionar Vídeos para a Fila em Lote",
                    filetypes=[
                        ("Vídeos", "*.mp4 *.mkv *.avi *.mov *.ts *.m4v *.wmv *.webm"),
                        ("Todos os arquivos", "*.*"),
                    ],
                )
                root.destroy()
                chosen = list(files or [])
            except Exception as exc:
                raise HTTPException(status_code=500, detail=str(exc))
        if not chosen:
            return {"cancelled": True, "queue": ctx.queue.get_snapshot()}
        res = ctx.queue.add_videos(chosen, source_type="local", user=sess["username"])
        return {"cancelled": False, **res}

    @app.post("/api/queue/add")
    def queue_add(req: QueueAddRequest, sess: Dict[str, Any] = Depends(require_user)):
        return ctx.queue.add_videos(req.paths, source_type=req.source_type, user=sess["username"])

    @app.delete("/api/queue/{item_id}")
    def queue_remove(item_id: str, sess: Dict[str, Any] = Depends(require_user)):
        ctx.queue.remove_item(item_id)
        return {"ok": True, "queue": ctx.queue.get_snapshot()}

    @app.post("/api/queue/clear")
    def queue_clear(sess: Dict[str, Any] = Depends(require_user)):
        return {"ok": True, "queue": ctx.queue.clear_finished_or_all()}

    @app.post("/api/queue/start")
    def queue_start(req: QueueStartRequest, sess: Dict[str, Any] = Depends(require_user)):
        try:
            q = ctx.queue.start_queue(
                brand_ids=req.brand_ids,
                engine_mode=req.engine_mode,
                speed_profile=req.speed_profile,
                auto_generate_templates=req.auto_generate_templates,
                export_yolo=req.export_yolo,
                user=sess["username"],
                discover_all_brands=req.discover_all_brands,
            )
            return {"ok": True, "queue": q}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/queue/stop")
    def queue_stop(sess: Dict[str, Any] = Depends(require_user)):
        return {"ok": True, "queue": ctx.queue.stop_queue(user=sess["username"])}

    # --- Consulta de Templates ---
    @app.get("/api/templates/batches")
    def templates_batches(
        brand: str = "",
        search: str = "",
        sess: Dict[str, Any] = Depends(require_user),
    ):
        return {
            "templates_root": str(ctx.config.get_templates_dir()),
            "batches": ctx.exporter.list_batches(brand_filter=brand, search=search),
        }

    @app.get("/api/templates/file/{folder}/{rel_path:path}")
    def templates_file(folder: str, rel_path: str, sess: Dict[str, Any] = Depends(require_user)):
        root = ctx.config.get_templates_dir().resolve()
        target = (root / folder / rel_path).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise HTTPException(status_code=403, detail="Acesso negado.")
        if not target.exists() or not target.is_file():
            raise HTTPException(status_code=404, detail="Arquivo de template não encontrado.")
        return FileResponse(str(target))

    @app.get("/api/templates/batch/{folder}/zip")
    def templates_batch_zip(folder: str, sess: Dict[str, Any] = Depends(require_user)):
        try:
            data = ctx.exporter.build_batch_zip(folder)
            return Response(
                content=data,
                media_type="application/zip",
                headers={"Content-Disposition": f'attachment; filename="{folder}.zip"'},
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/templates/batch/{folder}/save-zip")
    def templates_batch_save_zip(folder: str, sess: Dict[str, Any] = Depends(require_user)):
        """Salva o pacote ZIP do lote na pasta local 'relatorios/' e retorna o caminho completo."""
        try:
            data = ctx.exporter.build_batch_zip(folder)
            safe_name = _sanitize_export_stem(folder, fallback="templates")
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = (ctx.config.get_reports_dir() / f"{safe_name}_{stamp}.zip").resolve()
            out_path.write_bytes(data)
            ctx.logger.log(
                f"Pacote ZIP '{out_path.name}' salvo em '{out_path}' ({round(len(data)/1024.0, 1)} KB).",
                "SUCCESS",
                "TEMPLATES",
                user=sess["username"],
            )
            return {
                "ok": True,
                "kind": "zip",
                "filename": out_path.name,
                "file_path": str(out_path),
                "folder_path": str(out_path.parent),
                "size_bytes": len(data),
                "size_kb": round(len(data) / 1024.0, 1),
                "can_save_as": ctx.native_save_file_picker is not None,
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/templates/batch/{folder}/open-explorer")
    def templates_open_explorer(folder: str, sess: Dict[str, Any] = Depends(require_user)):
        root = ctx.config.get_templates_dir().resolve()
        target = (root / folder).resolve() if folder != "__root__" else root
        try:
            target.relative_to(root)
        except ValueError:
            raise HTTPException(status_code=403, detail="Acesso negado.")
        if not target.exists():
            raise HTTPException(status_code=404, detail="Pasta não encontrada.")
        try:
            subprocess.Popen(["explorer", str(target)])
            return {"ok": True}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.post("/api/templates/promote-ref")
    def templates_promote_ref(req: PromoteRefRequest, sess: Dict[str, Any] = Depends(require_user)):
        root = ctx.config.get_templates_dir().resolve()
        src = (root / req.folder_name / req.filename).resolve()
        try:
            src.relative_to(root)
        except ValueError:
            raise HTTPException(status_code=403, detail="Acesso negado.")
        if not src.exists():
            raise HTTPException(status_code=404, detail="Template não encontrado.")

        brands = ctx.db.list_brands()
        target_brand = next((b for b in brands if b["name"].lower() == req.brand_name.lower()), None)
        if not target_brand:
            target_brand = ctx.db.create_brand(name=req.brand_name, created_by=sess["username"])

        fname = f"ref_{target_brand['id']}_{uuid.uuid4().hex[:8]}{src.suffix.lower() or '.png'}"
        shutil.copy2(str(src), str(ctx.config.brand_refs_dir / fname))
        refs = list(target_brand.get("reference_images") or []) + [fname]
        ctx.db.update_brand(target_brand["id"], reference_images=refs)
        ctx.logger.log(
            f"Template '{req.filename}' promovido a Logo de Referência da marca '{target_brand['name']}'.",
            "SUCCESS",
            "TEMPLATE",
            user=sess["username"],
        )
        return {"ok": True, "brand": target_brand["name"]}

    @app.delete("/api/templates/item/{folder}/{filename}")
    def templates_delete_item(folder: str, filename: str, sess: Dict[str, Any] = Depends(require_user)):
        ok = ctx.exporter.delete_template_item(folder, filename, user=sess["username"])
        if not ok:
            raise HTTPException(status_code=404, detail="Template não encontrado.")
        return {"ok": True}

    @app.delete("/api/templates/batch/{folder}")
    def templates_delete_batch(folder: str, sess: Dict[str, Any] = Depends(require_user)):
        ok = ctx.exporter.delete_batch(folder, user=sess["username"])
        if not ok:
            raise HTTPException(status_code=404, detail="Pasta não encontrada.")
        return {"ok": True}

    # --- Logs ---
    @app.get("/api/logs")
    def logs_list(
        limit: int = 300,
        level: Optional[str] = None,
        module: Optional[str] = None,
        search: Optional[str] = None,
        sess: Dict[str, Any] = Depends(require_user),
    ):
        return {"logs": ctx.logger.get_recent(limit=limit, level=level, module=module, search=search)}

    @app.delete("/api/logs")
    def logs_clear(sess: Dict[str, Any] = Depends(require_user)):
        ctx.logger.clear_memory()
        ctx.logger.log("Visualização de logs limpa pelo usuário.", "INFO", "SYSTEM", user=sess["username"])
        return {"ok": True}

    @app.get("/api/logs/export")
    def logs_export(sess: Dict[str, Any] = Depends(require_user)):
        return PlainTextResponse(
            content=ctx.logger.export_text(),
            headers={"Content-Disposition": 'attachment; filename="extractor_template_logs.txt"'},
        )

    # --- Auto-Updater ---
    @app.get("/api/updater/status")
    def updater_status(sess: Dict[str, Any] = Depends(require_user)):
        return ctx.updater.get_status()

    @app.post("/api/updater/check")
    def updater_check(sess: Dict[str, Any] = Depends(require_user)):
        return ctx.updater.check_for_updates(user=sess["username"])

    @app.post("/api/updater/apply")
    def updater_apply(sess: Dict[str, Any] = Depends(require_user)):
        return ctx.updater.start_download_and_apply(user=sess["username"])

    # --- WebSocket Tempo Real ---
    @app.websocket("/ws/events")
    async def ws_events(websocket: WebSocket, token: str = Query(default="")):
        sess = ctx.auth.validate_token(token)
        if not sess:
            await websocket.close(code=4401)
            return
        await ctx.ws_hub.connect(websocket)
        try:
            while True:
                # Mantém conexão aberta recebendo pings do cliente
                await websocket.receive_text()
        except WebSocketDisconnect:
            ctx.ws_hub.disconnect(websocket)
        except Exception:
            ctx.ws_hub.disconnect(websocket)

    return app
