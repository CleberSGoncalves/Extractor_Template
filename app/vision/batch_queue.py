"""Gerenciador de Fila em Lote (Batch Queue) para processar múltiplos vídeos sequencialmente."""
from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from app.core.database import Database
from app.core.log_manager import LogManager
from app.vision.hybrid_engine import HybridScanEngine
from app.vision.template_exporter import TemplateExporter
from app.vision.video_pipeline import probe_video_metadata


class BatchQueueManager:
    """Processa uma fila de vídeos automaticamente, com opção de gerar templates ao fim de cada vídeo."""

    def __init__(
        self,
        engine: HybridScanEngine,
        exporter: TemplateExporter,
        db: Database,
        logger: LogManager,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.engine = engine
        self.exporter = exporter
        self.db = db
        self.logger = logger
        self._emit = event_callback or (lambda evt: None)

        self._lock = threading.RLock()
        self._items: List[Dict[str, Any]] = []
        self._running = False
        self._stop_requested = False
        self._thread: Optional[threading.Thread] = None

    def set_event_callback(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        self._emit = callback

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            done = sum(1 for i in self._items if i["status"] == "completed")
            pending = sum(1 for i in self._items if i["status"] == "pending")
            return {
                "running": self._running,
                "total": len(self._items),
                "completed": done,
                "pending": pending,
                "items": [dict(i) for i in self._items],
            }

    def _broadcast(self) -> None:
        self._emit({"type": "queue_update", "queue": self.get_snapshot()})

    def add_videos(self, paths: List[str], source_type: str = "local", user: str = "sistema") -> Dict[str, Any]:
        added = []
        errors = []
        with self._lock:
            existing_paths = {i["video_path"] for i in self._items if i["status"] in ("pending", "running")}
        for raw in paths:
            try:
                meta = probe_video_metadata(raw)
                if meta["path"] in existing_paths:
                    continue
                item = {
                    "id": uuid.uuid4().hex[:10],
                    "video_name": meta["name"],
                    "video_path": meta["path"],
                    "source_type": source_type,
                    "duration_formatted": meta["duration_formatted"],
                    "width": meta["width"],
                    "height": meta["height"],
                    "size_mb": meta["size_mb"],
                    "status": "pending",  # pending | running | completed | error | cancelled
                    "detections_count": 0,
                    "templates_generated": 0,
                    "message": "Na fila",
                    "added_at": datetime.now().strftime("%H:%M:%S"),
                }
                with self._lock:
                    self._items.append(item)
                    existing_paths.add(meta["path"])
                added.append(item)
            except Exception as exc:
                errors.append({"path": raw, "error": str(exc)})
        if added:
            self.logger.log(
                f"{len(added)} vídeo(s) adicionado(s) à fila de processamento em lote.",
                "INFO",
                "QUEUE",
                user=user,
            )
            self._broadcast()
        return {"added": added, "errors": errors, "queue": self.get_snapshot()}

    def remove_item(self, item_id: str) -> bool:
        with self._lock:
            for idx, it in enumerate(self._items):
                if it["id"] == item_id and it["status"] != "running":
                    self._items.pop(idx)
                    self._broadcast()
                    return True
        return False

    def clear_finished_or_all(self, only_finished: bool = False) -> Dict[str, Any]:
        with self._lock:
            if only_finished or self._running:
                self._items = [i for i in self._items if i["status"] in ("pending", "running")]
            else:
                self._items = []
        self._broadcast()
        return self.get_snapshot()

    def start_queue(
        self,
        brand_ids: List[int],
        engine_mode: str,
        speed_profile: str,
        auto_generate_templates: bool,
        export_yolo: bool,
        user: str,
        discover_all_brands: bool = False,
    ) -> Dict[str, Any]:
        if discover_all_brands:
            brands = [b for b in self.db.list_brands() if b.get("active", True)]
        else:
            brands = self.db.get_brands_by_ids(brand_ids)
            if not brands:
                raise ValueError("Selecione pelo menos uma marca antes de iniciar a fila (ou ative 'Localizar qualquer marca').")
        with self._lock:
            if self._running:
                raise RuntimeError("A fila em lote já está em execução.")
            has_pending = any(i["status"] == "pending" for i in self._items)
            if not has_pending:
                raise ValueError("Não há vídeos pendentes na fila.")
            self._running = True
            self._stop_requested = False

        self._broadcast()
        self._thread = threading.Thread(
            target=self._worker,
            args=(brands, engine_mode, speed_profile, auto_generate_templates, export_yolo, user, discover_all_brands),
            daemon=True,
        )
        self._thread.start()
        return self.get_snapshot()

    def stop_queue(self, user: str = "sistema") -> Dict[str, Any]:
        with self._lock:
            self._stop_requested = True
        self.engine.cancel()
        self.logger.log("Parada da fila em lote solicitada pelo usuário.", "WARNING", "QUEUE", user=user)
        self._broadcast()
        return self.get_snapshot()

    def _worker(
        self,
        brands: List[Dict[str, Any]],
        engine_mode: str,
        speed_profile: str,
        auto_generate_templates: bool,
        export_yolo: bool,
        user: str,
        discover_all_brands: bool = False,
    ) -> None:
        self.logger.log("Processamento de fila em lote iniciado.", "INFO", "QUEUE", user=user)
        try:
            while not self._stop_requested:
                next_item = None
                with self._lock:
                    for it in self._items:
                        if it["status"] == "pending":
                            it["status"] = "running"
                            it["message"] = "Varrendo vídeo..."
                            next_item = it
                            break
                if not next_item:
                    break

                self._broadcast()
                try:
                    self.engine.start_scan(
                        video_path=next_item["video_path"],
                        source_type=next_item["source_type"],
                        brands=brands,
                        engine_mode=engine_mode,
                        user=user,
                        speed_profile=speed_profile,
                        discover_all_brands=discover_all_brands,
                    )
                    # Aguarda término do vídeo atual
                    while True:
                        snap = self.engine.get_snapshot()
                        if snap["state"] not in ("running", "paused"):
                            break
                        time.sleep(0.25)

                    snap = self.engine.get_snapshot()
                    dets_count = len(snap.get("detections") or [])
                    tpl_saved = 0

                    if snap["state"] == "completed" and auto_generate_templates and dets_count > 0:
                        approved = self.engine.get_approved_detections()
                        if approved:
                            gen = self.exporter.generate_templates(
                                detections=approved,
                                video_meta=snap.get("video_meta") or {},
                                engine_mode=engine_mode,
                                user=user,
                                export_yolo=export_yolo,
                            )
                            tpl_saved = int(gen.get("total_saved", 0))
                            self.db.increment_job_templates(snap.get("job_id", ""), tpl_saved)

                    with self._lock:
                        next_item["detections_count"] = dets_count
                        next_item["templates_generated"] = tpl_saved
                        if snap["state"] == "completed":
                            next_item["status"] = "completed"
                            next_item["message"] = (
                                f"Concluído ({dets_count} detecções, {tpl_saved} templates)"
                                if auto_generate_templates
                                else f"Concluído ({dets_count} detecções)"
                            )
                        elif snap["state"] == "cancelled":
                            next_item["status"] = "cancelled"
                            next_item["message"] = "Cancelado"
                        else:
                            next_item["status"] = "error"
                            next_item["message"] = snap.get("progress", {}).get("message", "Erro")
                except Exception as exc:
                    with self._lock:
                        next_item["status"] = "error"
                        next_item["message"] = str(exc)[:140]
                    self.logger.log(
                        f"Erro no vídeo '{next_item['video_name']}' da fila: {exc}",
                        "ERROR",
                        "QUEUE",
                        user=user,
                    )
                self._broadcast()
        finally:
            with self._lock:
                self._running = False
            self.logger.log("Processamento de fila em lote finalizado.", "SUCCESS", "QUEUE", user=user)
            self._broadcast()
