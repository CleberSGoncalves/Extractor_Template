"""Orquestrador em tempo real da varredura multi-marca (Local / Híbrido / Gemini Vision)."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from app.core.config_manager import ConfigManager
from app.core.database import Database
from app.core.log_manager import LogManager
from app.vision.gemini_detector import GeminiBrandDetector
from app.vision.local_detector import LocalBrandDetector, normalize_brand_text
from rapidfuzz import fuzz
from app.vision.video_pipeline import (
    clamp_box,
    compute_dhash,
    compute_scene_delta,
    compute_sharpness,
    enhance_frame_for_detection,
    format_timestamp,
    hamming_distance,
    probe_video_metadata,
)

SPEED_PROFILES: Dict[str, float] = {
    "fast": 0.33,
    "balanced": 0.5,
    "detailed": 1.0,
}


def _hex_to_bgr(hex_color: str) -> Tuple[int, int, int]:
    h = (hex_color or "#06B6D4").lstrip("#")
    if len(h) != 6:
        return (212, 182, 6)
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return (b, g, r)


def classify_sharpness(sharpness: float, is_proxy: bool = False) -> str:
    """Classifica nitidez em 'high' (Nítido), 'medium' (Médio) ou 'low' (Borrado)."""
    if is_proxy:
        if sharpness >= 55.0:
            return "high"
        if sharpness >= 24.0:
            return "medium"
        return "low"
    if sharpness >= 95.0:
        return "high"
    if sharpness >= 40.0:
        return "medium"
    return "low"


def draw_detections_overlay(
    frame_bgr: np.ndarray, detections: List[Dict[str, Any]], scan_pct: float = 0.0
) -> np.ndarray:
    """Desenha bounding boxes, rótulo da marca + confiança % e linha sutil de varredura."""
    canvas = frame_bgr.copy()
    fh, fw = canvas.shape[:2]
    # Garante visualização legível mesmo em vídeo proxy 240x192
    scale = 1.0
    if fw < 640:
        scale = 640.0 / float(max(1, fw))
        canvas = cv2.resize(canvas, (640, max(1, int(round(fh * scale)))), interpolation=cv2.INTER_CUBIC)
    elif fw > 960:
        scale = 960.0 / float(fw)
        canvas = cv2.resize(canvas, (960, max(1, int(round(fh * scale)))), interpolation=cv2.INTER_AREA)

    ch, cw = canvas.shape[:2]
    # Linha horizontal sutil de varredura
    scan_y = int((scan_pct % 100.0) / 100.0 * ch)
    cv2.line(canvas, (0, scan_y), (cw, scan_y), (212, 182, 6), 1, cv2.LINE_AA)

    for det in detections:
        x1, y1, x2, y2 = [int(round(v * scale)) for v in det["box"]]
        color = _hex_to_bgr(det.get("color", "#06B6D4"))
        cv2.rectangle(canvas, (x1, y1), (x2, y2), color, 2, cv2.LINE_AA)
        label = f"{det['brand_name']} {int(round(det['confidence']))}%"
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.55, 2)
        ly = max(th + 8, y1)
        cv2.rectangle(canvas, (x1, ly - th - 8), (x1 + tw + 10, ly), color, -1)
        cv2.putText(
            canvas,
            label,
            (x1 + 5, ly - 5),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (10, 15, 25),
            2,
            cv2.LINE_AA,
        )
    return canvas


class HybridScanEngine:
    """Gerencia o processamento de vídeo ativo, pausa/retomada, streaming ao vivo e detecções."""

    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        logger: LogManager,
        local_detector: LocalBrandDetector,
        gemini_detector: GeminiBrandDetector,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.config = config
        self.db = db
        self.logger = logger
        self.local_detector = local_detector
        self.gemini_detector = gemini_detector
        self._emit = event_callback or (lambda evt: None)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._job_id: str = ""
        self._state: str = "idle"  # idle | running | paused | completed | cancelled | error
        self._video_meta: Dict[str, Any] = {}
        self._engine_mode: str = "local"
        self._brands: List[Dict[str, Any]] = []
        self._discover_all: bool = False
        self._discovered_registry: List[Dict[str, Any]] = []
        self._detections: List[Dict[str, Any]] = []
        self._progress: Dict[str, Any] = {
            "percent": 0.0,
            "current_sec": 0.0,
            "current_time": "00:00",
            "frames_analyzed": 0,
            "total_estimated_samples": 0,
            "eta_sec": 0,
            "rate_fps": 0.0,
            "scene_cuts_detected": 0,
            "skipped_frames": 0,
            "brand_counts": {},
            "tokens_in": 0,
            "tokens_out": 0,
            "message": "Pronto para iniciar.",
        }
        self._job_cache_dir: Optional[Path] = None

    def set_event_callback(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        self._emit = callback

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "job_id": self._job_id,
                "state": self._state,
                "engine_mode": self._engine_mode,
                "discover_all_brands": self._discover_all,
                "video_meta": dict(self._video_meta),
                "brands": list(self._brands),
                "progress": dict(self._progress),
                "detections": [self._public_detection(d) for d in self._detections],
            }

    @staticmethod
    def _public_detection(d: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(d)
        out.pop("frame_file", None)
        out.pop("thumb_file", None)
        return out

    def get_detection_by_id(self, det_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for d in self._detections:
                if d["id"] == det_id:
                    return dict(d)
        return None

    def update_detection(
        self,
        det_id: str,
        approved: Optional[bool] = None,
        box: Optional[List[int]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Permite aprovar/reprovar ou ajustar manualmente a bounding box antes de gerar o template."""
        with self._lock:
            for d in self._detections:
                if d["id"] == det_id:
                    if approved is not None:
                        d["approved"] = bool(approved)
                    if box and len(box) == 4:
                        fw = int(d.get("frame_width", 1))
                        fh = int(d.get("frame_height", 1))
                        new_box = list(clamp_box((int(box[0]), int(box[1]), int(box[2]), int(box[3])), fw, fh))
                        d["box"] = new_box
                        d["manually_adjusted"] = True
                        # Atualiza thumbnail recortada
                        self._refresh_detection_thumb(d)
                    return self._public_detection(d)
        return None

    def _refresh_detection_thumb(self, d: Dict[str, Any]) -> None:
        try:
            frame_p = Path(d.get("frame_file", ""))
            thumb_p = Path(d.get("thumb_file", ""))
            if not frame_p.exists() or not thumb_p:
                return
            img = cv2.imread(str(frame_p))
            if img is None:
                return
            x1, y1, x2, y2 = clamp_box(tuple(d["box"]), img.shape[1], img.shape[0], padding_pct=10)
            crop = img[y1:y2, x1:x2]
            if crop.size > 0:
                cv2.imwrite(str(thumb_p), crop, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
        except Exception:
            pass

    def get_approved_detections(self, det_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        with self._lock:
            if det_ids is not None:
                id_set = set(det_ids)
                return [dict(d) for d in self._detections if d["id"] in id_set]
            return [dict(d) for d in self._detections if d.get("approved", True)]

    def select_best_detections(self, max_per_brand: int = 12, min_confidence: float = 0.0) -> Dict[str, Any]:
        """Seleciona automaticamente os melhores frames (mais nítidos + confiáveis + diversos no tempo)."""
        with self._lock:
            by_brand: Dict[int, List[Dict[str, Any]]] = {}
            for d in self._detections:
                d["approved"] = False
                if d["confidence"] >= min_confidence:
                    by_brand.setdefault(d["brand_id"], []).append(d)

            selected_count = 0
            for _, items in by_brand.items():
                # Ranqueia combinando confiança e nitidez normalizada
                ranked = sorted(
                    items,
                    key=lambda x: (x["confidence"] * 0.72 + min(100.0, x.get("sharpness", 0.0) / 2.5) * 0.28),
                    reverse=True,
                )
                chosen: List[Dict[str, Any]] = []
                for cand in ranked:
                    if len(chosen) >= max_per_brand:
                        break
                    # Garante diversidade temporal (>= 3s de distância quando possível)
                    if any(abs(cand["timestamp_sec"] - c["timestamp_sec"]) < 3.0 for c in chosen):
                        continue
                    cand["approved"] = True
                    chosen.append(cand)
                    selected_count += 1
            return {
                "selected_count": selected_count,
                "detections": [self._public_detection(d) for d in self._detections],
            }

    def start_scan(
        self,
        video_path: str,
        source_type: str,
        brands: List[Dict[str, Any]],
        engine_mode: str,
        user: str,
        sample_fps_override: Optional[float] = None,
        min_conf_override: Optional[float] = None,
        max_duration_sec: Optional[float] = None,
        speed_profile: Optional[str] = None,
        start_sec: Optional[float] = None,
        end_sec: Optional[float] = None,
        discover_all_brands: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            if self._state in ("running", "paused"):
                raise RuntimeError("Já existe um processamento em andamento. Pare-o antes de iniciar outro.")
            if not brands and not discover_all_brands:
                raise ValueError("Selecione pelo menos uma marca para processar (ou ative 'Localizar qualquer marca').")
            if engine_mode in ("gemini", "hybrid") and not self.config.is_gemini_ready():
                raise ValueError("Chave API do Google Gemini não está configurada e testada nas Configurações.")

            video_meta = probe_video_metadata(video_path)
            self._job_id = uuid.uuid4().hex[:12]
            self._state = "running"
            self._video_meta = video_meta
            self._engine_mode = engine_mode
            self._brands = list(brands)
            self._discover_all = bool(discover_all_brands)
            self._discovered_registry = []
            self._detections = []
            self._stop_event.clear()
            self._pause_event.clear()

            # Limpa caches antigos (mantém últimos 2 jobs)
            self._cleanup_old_caches()
            self._job_cache_dir = self.config.cache_dir / f"job_{self._job_id}"
            self._job_cache_dir.mkdir(parents=True, exist_ok=True)

            self._progress = {
                "percent": 0.0,
                "current_sec": 0.0,
                "current_time": "00:00",
                "frames_analyzed": 0,
                "total_estimated_samples": 0,
                "eta_sec": 0,
                "rate_fps": 0.0,
                "scene_cuts_detected": 0,
                "skipped_frames": 0,
                "brand_counts": {} if discover_all_brands else {b["name"]: 0 for b in brands},
                "tokens_in": 0,
                "tokens_out": 0,
                "message": "Iniciando varredura aberta (qualquer marca)..." if discover_all_brands else "Iniciando leitura do vídeo...",
            }

            self.db.save_job(
                {
                    "id": self._job_id,
                    "video_name": video_meta["name"],
                    "video_path": video_meta["path"],
                    "source_type": source_type,
                    "brands": ["[Qualquer Marca]"] if discover_all_brands else [b["name"] for b in brands],
                    "engine_mode": engine_mode,
                    "status": "running",
                    "created_by": user,
                }
            )

            self._thread = threading.Thread(
                target=self._run_worker,
                args=(
                    video_meta,
                    brands,
                    engine_mode,
                    user,
                    sample_fps_override,
                    min_conf_override,
                    max_duration_sec,
                    speed_profile,
                    start_sec,
                    end_sec,
                    discover_all_brands,
                ),
                daemon=True,
            )
            self._thread.start()
            return self.get_snapshot()

    def pause(self) -> Dict[str, Any]:
        with self._lock:
            if self._state == "running":
                self._pause_event.set()
                self._state = "paused"
                self._progress["message"] = "Processamento pausado pelo usuário."
                self._emit({"type": "scan_status", "state": "paused", "progress": dict(self._progress)})
            return self.get_snapshot()

    def resume(self) -> Dict[str, Any]:
        with self._lock:
            if self._state == "paused":
                self._pause_event.clear()
                self._state = "running"
                self._progress["message"] = "Processamento retomado."
                self._emit({"type": "scan_status", "state": "running", "progress": dict(self._progress)})
            return self.get_snapshot()

    def cancel(self) -> Dict[str, Any]:
        with self._lock:
            if self._state in ("running", "paused"):
                self._stop_event.set()
                self._pause_event.clear()
                self._state = "cancelled"
                self._progress["message"] = "Cancelando processamento..."
                self._emit({"type": "scan_status", "state": "cancelled", "progress": dict(self._progress)})
            return self.get_snapshot()

    def _cleanup_old_caches(self) -> None:
        try:
            dirs = sorted(
                [p for p in self.config.cache_dir.glob("job_*") if p.is_dir()],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in dirs[2:]:
                shutil.rmtree(old, ignore_errors=True)
        except Exception:
            pass

    def _resolve_worker_plan(self, proc: Dict[str, Any]) -> Tuple[int, int]:
        """Calcula (num_workers, intra_threads_per_worker) evitando contenção de CPU."""
        if not proc.get("enable_parallel_workers", True):
            hw = self.config.get_hardware_info()
            return 1, max(1, min(4, int(hw.get("cpu_cores_physical", 2))))
        hw = self.config.get_hardware_info()
        phys = max(1, int(hw.get("cpu_cores_physical", 2)))
        logi = max(2, int(hw.get("cpu_cores_logical", 4)))
        cfg_w = int(proc.get("parallel_workers", 0) or 0)
        if cfg_w > 0:
            workers = max(1, min(8, cfg_w))
        else:
            workers = max(2, min(4, phys))
        intra = max(1, logi // workers)
        return workers, intra

    def _run_worker(
        self,
        video_meta: Dict[str, Any],
        brands: List[Dict[str, Any]],
        engine_mode: str,
        user: str,
        sample_fps_override: Optional[float],
        min_conf_override: Optional[float],
        max_duration_sec: Optional[float],
        speed_profile: Optional[str] = None,
        start_sec: Optional[float] = None,
        end_sec: Optional[float] = None,
        discover_all_brands: bool = False,
    ) -> None:
        settings = self.config.get_settings()
        proc = settings.get("processing", {})
        gem = settings.get("gemini", {})

        profile_key = (speed_profile or proc.get("speed_profile") or "balanced").lower()
        if sample_fps_override is not None:
            sample_fps = float(sample_fps_override)
        elif profile_key in SPEED_PROFILES:
            sample_fps = SPEED_PROFILES[profile_key]
        else:
            sample_fps = float(proc.get("sample_fps", 0.5))
        sample_fps = max(0.1, min(5.0, sample_fps))

        min_conf = float(min_conf_override if min_conf_override is not None else proc.get("min_confidence", 55))
        dedup_interval = float(proc.get("dedup_interval_sec", 1.5))
        dedup_hash_thr = int(proc.get("dedup_hash_threshold", 8))
        enable_blur = bool(proc.get("enable_blur_filter", True))
        blur_thr = float(proc.get("blur_threshold", 22.0))
        enable_upscale = bool(proc.get("enable_auto_upscale", True))
        upscale_min_h = int(proc.get("upscale_min_height", 480))
        fast_seq_read = bool(proc.get("enable_fast_sequential_read", True))
        scene_cut_boost = bool(proc.get("enable_scene_cut_boost", True))
        skip_upside_down = bool(proc.get("skip_upside_down_ocr", True))
        stop_after_per_brand = max(0, int(proc.get("stop_after_per_brand", 0) or 0))
        num_workers, intra_threads = self._resolve_worker_plan(proc)

        gem_batch_size = max(1, int(gem.get("batch_size", 4)))
        gem_max_frames = max(1, int(gem.get("max_frames_per_run", 180)))
        hybrid_low = float(gem.get("hybrid_low_conf", 40))
        hybrid_high = float(gem.get("hybrid_high_conf", 78))

        vid_fps = float(video_meta["fps"] or 25.0)
        total_frames = int(video_meta["total_frames"] or 0)
        total_dur = float(video_meta["duration_sec"] or 0.0)

        win_start = max(0.0, float(start_sec or 0.0))
        win_end = total_dur
        if end_sec is not None and end_sec > win_start:
            win_end = min(win_end, float(end_sec))
        if max_duration_sec and max_duration_sec > 0:
            win_end = min(win_end, win_start + float(max_duration_sec))

        start_frame_idx = int(win_start * vid_fps)
        max_frame_idx = int(win_end * vid_fps) if win_end > 0 else total_frames
        max_frame_idx = min(max_frame_idx, total_frames) if total_frames > 0 else max_frame_idx
        span_frames = max(1, max_frame_idx - start_frame_idx)

        step_frames = max(1, int(round(vid_fps / sample_fps)))
        # Se scene_cut_boost ativo e passo > ~1s, checa cortes de câmera a cada ~1s com custo mínimo
        probe_step = max(1, int(round(vid_fps))) if (scene_cut_boost and step_frames > int(vid_fps * 1.3)) else step_frames
        est_samples = max(1, int(span_frames / step_frames))

        brand_names_str = "QUALQUER MARCA (Descoberta Aberta)" if discover_all_brands else ", ".join(b["name"] for b in brands)
        range_txt = f" | Trecho: {format_timestamp(win_start)}-{format_timestamp(win_end)}" if (win_start > 0 or win_end < total_dur - 1) else ""
        self.logger.log(
            f"Varredura iniciada: '{video_meta['name']}' | Marcas: [{brand_names_str}] | Motor: {engine_mode.upper()} | "
            f"{sample_fps:.2f} fps | {num_workers} worker(s) | SeqGrab={'ON' if fast_seq_read else 'OFF'} | "
            f"CortesCena={'ON' if scene_cut_boost else 'OFF'}{range_txt}.",
            "INFO",
            "SCAN",
            user=user,
        )

        cap = cv2.VideoCapture(video_meta["path"])
        if not cap.isOpened():
            self._finish_with_error("Não foi possível abrir o vídeo para leitura.", user)
            return

        if start_frame_idx > 0:
            cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame_idx)

        start_wall = time.time()
        with self._lock:
            self._progress["total_estimated_samples"] = est_samples

        prev_dhash: Optional[int] = None
        prev_hist: Optional[np.ndarray] = None
        last_brand_ts: Dict[int, float] = {}
        gemini_queue: List[Tuple[int, float, np.ndarray, float]] = []
        gemini_frames_sent = 0
        analyzed_count = 0
        scene_cuts_count = 0
        skipped_count = 0
        last_preview_emit = 0.0
        target_reached = False
        cur_pos = start_frame_idx
        next_regular_idx = start_frame_idx

        def _read_frame_at(target_idx: int) -> Tuple[bool, Optional[np.ndarray]]:
            nonlocal cur_pos
            if fast_seq_read and target_idx >= cur_pos and (target_idx - cur_pos) <= int(vid_fps * 8):
                # Avança rapidamente com cap.grab() sem re-decodificar keyframes H.264
                while cur_pos < target_idx:
                    if not cap.grab():
                        return False, None
                    cur_pos += 1
                if not cap.grab():
                    return False, None
                ok_r, fr = cap.retrieve()
                cur_pos += 1
                return ok_r, fr
            cap.set(cv2.CAP_PROP_POS_FRAMES, target_idx)
            ok_r, fr = cap.read()
            cur_pos = target_idx + 1
            return ok_r, fr

        def _infer_one(item: Tuple[int, float, np.ndarray, float, float]):
            f_idx, ts_s, f_bgr, sharp, s_delta = item
            work_f, up_sc = enhance_frame_for_detection(
                f_bgr, enable_auto_upscale=enable_upscale, upscale_min_height=upscale_min_h
            )
            if engine_mode == "local":
                raw_d = self.local_detector.detect_frame(
                    work_f,
                    brands,
                    min_confidence=min_conf,
                    skip_upside_down=skip_upside_down,
                    intra_threads=intra_threads,
                    discover_all=discover_all_brands,
                )
                return f_idx, ts_s, f_bgr, sharp, s_delta, work_f, up_sc, self._rescale_boxes(raw_d, up_sc, f_bgr.shape[1], f_bgr.shape[0]), False
            if engine_mode == "hybrid":
                raw_d = self.local_detector.detect_frame(
                    work_f,
                    brands,
                    min_confidence=hybrid_low,
                    skip_upside_down=skip_upside_down,
                    intra_threads=intra_threads,
                    discover_all=discover_all_brands,
                )
                scaled = self._rescale_boxes(raw_d, up_sc, f_bgr.shape[1], f_bgr.shape[0])
                conf_d = [d for d in scaled if d["confidence"] >= max(min_conf, hybrid_high)]
                unc_d = [d for d in scaled if d["confidence"] < max(min_conf, hybrid_high)]
                needs_ai = bool(unc_d) or (s_delta >= 0.45)
                return f_idx, ts_s, f_bgr, sharp, s_delta, work_f, up_sc, conf_d, needs_ai
            # gemini puro
            return f_idx, ts_s, f_bgr, sharp, s_delta, work_f, up_sc, [], True

        executor = ThreadPoolExecutor(max_workers=num_workers) if (num_workers > 1 and engine_mode != "gemini") else None
        pending_batch: List[Tuple[int, float, np.ndarray, float, float]] = []
        batch_chunk = max(1, num_workers * 2) if executor else 1

        def _process_batch(items_batch: List[Tuple[int, float, np.ndarray, float, float]]) -> None:
            nonlocal gemini_frames_sent, last_preview_emit, target_reached
            if not items_batch or self._stop_event.is_set():
                return
            results = list(executor.map(_infer_one, items_batch)) if executor else [_infer_one(it) for it in items_batch]
            for f_idx, ts_s, f_bgr, sharp, _s_delta, work_f, up_sc, frame_dets, needs_ai in results:
                if self._stop_event.is_set():
                    break
                if frame_dets:
                    self._register_detections(
                        f_bgr, f_idx, ts_s, sharp, frame_dets, last_brand_ts, dedup_interval
                    )
                if needs_ai and engine_mode in ("hybrid", "gemini") and gemini_frames_sent < gem_max_frames:
                    gemini_queue.append((f_idx, ts_s, work_f, up_sc))
                if len(gemini_queue) >= gem_batch_size and gemini_frames_sent < gem_max_frames:
                    gemini_frames_sent += self._flush_gemini_batch(
                        gemini_queue, brands, min_conf, last_brand_ts, dedup_interval, user, discover_all_brands
                    )
                    gemini_queue.clear()

                pct_local = min(99.0, ((f_idx - start_frame_idx) / float(span_frames)) * 100.0)
                now_wall = time.time()
                if now_wall - last_preview_emit >= 0.35 or frame_dets:
                    self._emit_progress_if_due(
                        f_bgr, frame_dets, pct_local, ts_s, analyzed_count, est_samples, start_wall, last_preview_emit, force=True
                    )
                    last_preview_emit = now_wall

                if stop_after_per_brand > 0 and not discover_all_brands and brands:
                    with self._lock:
                        counts = self._progress.get("brand_counts") or {}
                        if all(counts.get(b["name"], 0) >= stop_after_per_brand for b in brands):
                            target_reached = True
                            break

        try:
            probe_idx = start_frame_idx
            while probe_idx < max_frame_idx and not self._stop_event.is_set() and not target_reached:
                while self._pause_event.is_set() and not self._stop_event.is_set():
                    time.sleep(0.15)
                if self._stop_event.is_set():
                    break

                ok, frame_bgr = _read_frame_at(probe_idx)
                if not ok or frame_bgr is None:
                    break

                is_regular = probe_idx >= next_regular_idx
                scene_delta, prev_hist = compute_scene_delta(prev_hist, frame_bgr)
                is_scene_cut = scene_cut_boost and (scene_delta >= 0.40)

                if not is_regular and not is_scene_cut:
                    probe_idx += probe_step
                    continue

                if is_scene_cut and not is_regular:
                    scene_cuts_count += 1
                    with self._lock:
                        self._progress["scene_cuts_detected"] = scene_cuts_count

                if is_regular:
                    next_regular_idx = probe_idx + step_frames

                ts_sec = probe_idx / vid_fps
                analyzed_count += 1

                # Deduplicação por cena/dHash (evita reprocessar frames congelados)
                cur_hash = compute_dhash(frame_bgr)
                if prev_dhash is not None and scene_delta < 0.22 and hamming_distance(cur_hash, prev_dhash) <= dedup_hash_thr:
                    skipped_count += 1
                    with self._lock:
                        self._progress["skipped_frames"] = skipped_count
                    probe_idx += probe_step
                    pct = min(99.0, ((probe_idx - start_frame_idx) / float(span_frames)) * 100.0)
                    self._emit_progress_if_due(
                        frame_bgr, [], pct, ts_sec, analyzed_count, est_samples, start_wall, last_preview_emit, force=False
                    )
                    continue
                prev_dhash = cur_hash

                # Mede nitidez e pula frames extremamente borrados (exceto vídeo proxy 240p)
                sharpness = compute_sharpness(frame_bgr)
                if enable_blur and not video_meta.get("is_low_res_proxy") and sharpness < blur_thr:
                    skipped_count += 1
                    with self._lock:
                        self._progress["skipped_frames"] = skipped_count
                    probe_idx += probe_step
                    continue

                pending_batch.append((probe_idx, ts_sec, frame_bgr, sharpness, scene_delta))
                if len(pending_batch) >= batch_chunk:
                    _process_batch(pending_batch)
                    pending_batch.clear()

                probe_idx += probe_step

            if pending_batch and not self._stop_event.is_set() and not target_reached:
                _process_batch(pending_batch)
                pending_batch.clear()

            if gemini_queue and not self._stop_event.is_set():
                gemini_frames_sent += self._flush_gemini_batch(
                    gemini_queue, brands, min_conf, last_brand_ts, dedup_interval, user, discover_all_brands
                )
                gemini_queue.clear()

            cap.release()
            if executor:
                executor.shutdown(wait=False)

            elapsed_total = round(time.time() - start_wall, 1)
            with self._lock:
                final_state = "cancelled" if self._stop_event.is_set() else "completed"
                self._state = final_state
                self._progress["percent"] = 100.0 if final_state == "completed" else self._progress["percent"]
                self._progress["eta_sec"] = 0
                det_total = len(self._detections)
                meta_txt = f" (meta de {stop_after_per_brand}/marca atingida!)" if target_reached else ""
                self._progress["message"] = (
                    f"Varredura concluída em {elapsed_total}s! {det_total} aparição(ões) em {analyzed_count} frames{meta_txt}."
                    if final_state == "completed"
                    else f"Varredura cancelada pelo usuário ({det_total} aparições mantidas)."
                )
                tok_in = int(self._progress.get("tokens_in", 0))
                tok_out = int(self._progress.get("tokens_out", 0))
                p_in = float(gem.get("price_input_per_1m_usd", 0.30))
                p_out = float(gem.get("price_output_per_1m_usd", 2.50))
                fx = float(gem.get("usd_to_brl", 5.80))
                cost_usd = (tok_in / 1_000_000.0) * p_in + (tok_out / 1_000_000.0) * p_out
                cost_brl = cost_usd * fx

                self.db.save_job(
                    {
                        "id": self._job_id,
                        "video_name": video_meta["name"],
                        "video_path": video_meta["path"],
                        "source_type": "local",
                        "brands": list(self._progress.get("brand_counts", {}).keys()) if discover_all_brands else [b["name"] for b in brands],
                        "engine_mode": engine_mode,
                        "status": final_state,
                        "frames_analyzed": analyzed_count,
                        "detections_count": det_total,
                        "estimated_cost_usd": round(cost_usd, 5),
                        "estimated_cost_brl": round(cost_brl, 4),
                        "tokens_in": tok_in,
                        "tokens_out": tok_out,
                        "created_by": user,
                        "finished_at": datetime.now().isoformat(timespec="seconds"),
                    }
                )
                self._emit(
                    {
                        "type": "scan_complete",
                        "state": final_state,
                        "progress": dict(self._progress),
                        "detections_count": det_total,
                    }
                )

            self.logger.log(self._progress["message"], "SUCCESS" if final_state == "completed" else "WARNING", "SCAN", user=user)
        except Exception as exc:
            try:
                cap.release()
            except Exception:
                pass
            if executor:
                executor.shutdown(wait=False)
            self._finish_with_error(f"Erro durante processamento do vídeo: {exc}", user)

    def _flush_gemini_batch(
        self,
        queue_items: List[Tuple[int, float, np.ndarray, float]],
        brands: List[Dict[str, Any]],
        min_conf: float,
        last_brand_ts: Dict[int, float],
        dedup_interval: float,
        user: str,
        discover_all_brands: bool = False,
    ) -> int:
        payload = [(fidx, ts, img) for (fidx, ts, img, _) in queue_items]
        try:
            res_map, usage = self.gemini_detector.detect_frames_batch(
                payload, brands, min_confidence=min_conf, discover_all=discover_all_brands
            )
            with self._lock:
                self._progress["tokens_in"] += usage.get("tokens_in", 0)
                self._progress["tokens_out"] += usage.get("tokens_out", 0)
            for fidx, ts, img, up_scale in queue_items:
                dets = res_map.get(fidx, [])
                if dets:
                    sharp = compute_sharpness(img)
                    self._register_detections(img, fidx, ts, sharp, dets, last_brand_ts, dedup_interval)
            return len(queue_items)
        except Exception as exc:
            self.logger.log(f"Aviso na chamada Gemini Vision: {exc}", "WARNING", "AI", user=user)
            return len(queue_items)

    @staticmethod
    def _rescale_boxes(
        dets: List[Dict[str, Any]], up_scale: float, orig_w: int, orig_h: int
    ) -> List[Dict[str, Any]]:
        if up_scale == 1.0:
            return dets
        out = []
        for d in dets:
            nd = dict(d)
            bx = d["box"]
            nd["box"] = clamp_box(
                (
                    int(round(bx[0] / up_scale)),
                    int(round(bx[1] / up_scale)),
                    int(round(bx[2] / up_scale)),
                    int(round(bx[3] / up_scale)),
                ),
                orig_w,
                orig_h,
            )
            out.append(nd)
        return out

    @staticmethod
    def _pick_canonical_variant(variants: Dict[str, Dict[str, Any]]) -> Tuple[str, str]:
        """
        Escolhe o nome mais limpo e representativo de um grupo de marca descoberta:
        1) Variante mais frequente;
        2) Em empate, prefere prefixo limpo mais curto quando outra variante só acrescenta 1 caractere de ruído OCR
           (ex: 'Alfa' vence 'Alfar'; 'Superbet' vence 'Superbeti'; 'Assai' vence 'Assaii');
        3) Em seguida maior confiança média e menor comprimento.
        """
        items = list(variants.items())
        if len(items) == 1:
            n0, d0 = items[0]
            return n0, d0["display"]

        norms = [n for n, _ in items]

        def _score_key(item: Tuple[str, Dict[str, Any]]):
            norm, info = item
            cnt = int(info.get("count", 1))
            avg_conf = float(info.get("conf_sum", 0.0)) / float(max(1, cnt))
            # Bônus se for prefixo limpo de outra variante com +1 char (artefato clássico de OCR 240p tipo Alfar/Superbeti)
            is_clean_prefix = any(
                other != norm and other.startswith(norm) and (len(other) - len(norm)) == 1
                for other in norms
            )
            return (cnt, 1 if is_clean_prefix else 0, round(avg_conf, 1), -len(norm))

        best_norm, best_info = max(items, key=_score_key)
        return best_norm, best_info["display"]

    def _register_detections(
        self,
        frame_bgr: np.ndarray,
        frame_idx: int,
        ts_sec: float,
        sharpness: float,
        detections: List[Dict[str, Any]],
        last_brand_ts: Dict[int, float],
        dedup_interval: float,
    ) -> None:
        if not self._job_cache_dir:
            return
        fh, fw = frame_bgr.shape[:2]
        frame_file = self._job_cache_dir / f"frame_{frame_idx}.jpg"
        frame_saved = False

        for det in detections:
            renamed_evt: Optional[Dict[str, Any]] = None
            # No modo descoberta aberta, agrupa variações mínimas de OCR (ex: Alfar + Alfa -> Alfa; SUPERBETI + SUPERBET -> SUPERBET)
            if det.get("is_discovered"):
                d_norm = normalize_brand_text(det["brand_name"]).replace(" ", "")
                d_conf = float(det.get("confidence", 0.0))
                with self._lock:
                    merged = None
                    for reg in self._discovered_registry:
                        if d_norm in reg["variants"] or any(
                            abs(len(vn) - len(d_norm)) <= 2 and fuzz.ratio(vn, d_norm) >= 84.0
                            for vn in reg["variants"].keys()
                        ):
                            merged = reg
                            break
                    if merged:
                        v_entry = merged["variants"].get(d_norm)
                        if v_entry:
                            v_entry["count"] += 1
                            v_entry["conf_sum"] += d_conf
                        else:
                            merged["variants"][d_norm] = {
                                "display": det["brand_name"],
                                "count": 1,
                                "conf_sum": d_conf,
                            }
                        old_name = merged["brand_name"]
                        best_norm, best_display = self._pick_canonical_variant(merged["variants"])
                        if best_display != old_name:
                            merged["norm"] = best_norm
                            merged["brand_name"] = best_display
                            for rec in self._detections:
                                if rec["brand_id"] == merged["brand_id"]:
                                    rec["brand_name"] = best_display
                            old_cnt = self._progress["brand_counts"].pop(old_name, 0)
                            if old_cnt > 0:
                                self._progress["brand_counts"][best_display] = (
                                    self._progress["brand_counts"].get(best_display, 0) + old_cnt
                                )
                            renamed_evt = {
                                "type": "brand_renamed",
                                "brand_id": merged["brand_id"],
                                "old_name": old_name,
                                "new_name": best_display,
                            }
                        det = dict(det)
                        det["brand_id"] = merged["brand_id"]
                        det["brand_name"] = merged["brand_name"]
                        det["color"] = merged["color"]
                    else:
                        self._discovered_registry.append(
                            {
                                "norm": d_norm,
                                "brand_id": int(det["brand_id"]),
                                "brand_name": det["brand_name"],
                                "color": det.get("color", "#F59E0B"),
                                "variants": {
                                    d_norm: {"display": det["brand_name"], "count": 1, "conf_sum": d_conf}
                                },
                            }
                        )

            if renamed_evt:
                self._emit(renamed_evt)

            bid = int(det["brand_id"])
            # Evita spam de frames idênticos para a mesma marca em intervalo curto
            if bid in last_brand_ts and abs(ts_sec - last_brand_ts[bid]) < dedup_interval:
                continue
            last_brand_ts[bid] = ts_sec

            if not frame_saved:
                cv2.imwrite(str(frame_file), frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
                frame_saved = True

            det_id = uuid.uuid4().hex[:10]
            thumb_file = self._job_cache_dir / f"thumb_{det_id}.jpg"
            x1, y1, x2, y2 = clamp_box(tuple(det["box"]), fw, fh, padding_pct=12)
            crop = frame_bgr[y1:y2, x1:x2]
            if crop.size > 0:
                if min(crop.shape[0], crop.shape[1]) < 48:
                    scale = 48.0 / float(max(1, min(crop.shape[0], crop.shape[1])))
                    crop = cv2.resize(
                        crop,
                        (int(crop.shape[1] * scale), int(crop.shape[0] * scale)),
                        interpolation=cv2.INTER_CUBIC,
                    )
                cv2.imwrite(str(thumb_file), crop, [int(cv2.IMWRITE_JPEG_QUALITY), 88])

            record = {
                "id": det_id,
                "job_id": self._job_id,
                "frame_idx": frame_idx,
                "timestamp_sec": round(ts_sec, 2),
                "timestamp_formatted": format_timestamp(ts_sec),
                "brand_id": bid,
                "brand_name": det["brand_name"],
                "color": det.get("color", "#06B6D4"),
                "box": list(det["box"]),
                "frame_width": fw,
                "frame_height": fh,
                "confidence": round(float(det["confidence"]), 1),
                "sharpness": round(float(sharpness), 1),
                "sharpness_label": classify_sharpness(sharpness, bool(self._video_meta.get("is_low_res_proxy"))),
                "method": det.get("method", self._engine_mode),
                "placement": det.get("placement", ""),
                "matched_text": det.get("matched_text", ""),
                "is_discovered": bool(det.get("is_discovered", False)),
                "approved": True,
                "manually_adjusted": False,
                "frame_file": str(frame_file),
                "thumb_file": str(thumb_file),
                "frame_url": f"/api/scan/detection/{det_id}/frame",
                "thumb_url": f"/api/scan/detection/{det_id}/thumb",
            }
            with self._lock:
                self._detections.append(record)
                self._progress["brand_counts"][det["brand_name"]] = (
                    self._progress["brand_counts"].get(det["brand_name"], 0) + 1
                )

            self._emit({"type": "detection_found", "detection": self._public_detection(record)})

    def _emit_progress_if_due(
        self,
        frame_bgr: np.ndarray,
        frame_detections: List[Dict[str, Any]],
        pct: float,
        ts_sec: float,
        analyzed_count: int,
        est_samples: int,
        start_wall: float,
        last_preview_emit: float,
        force: bool,
    ) -> None:
        if not force and (time.time() - last_preview_emit) < 0.5:
            return
        elapsed = max(0.01, time.time() - start_wall)
        rate = analyzed_count / elapsed
        remaining_samples = max(0, est_samples - analyzed_count)
        eta_sec = int(remaining_samples / max(0.05, rate))

        preview_b64 = ""
        try:
            overlay = draw_detections_overlay(frame_bgr, frame_detections, scan_pct=pct * 3.0)
            ok, buf = cv2.imencode(".jpg", overlay, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
            if ok:
                preview_b64 = "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")
        except Exception:
            pass

        with self._lock:
            self._progress.update(
                {
                    "percent": round(pct, 1),
                    "current_sec": round(ts_sec, 2),
                    "current_time": format_timestamp(ts_sec),
                    "frames_analyzed": analyzed_count,
                    "eta_sec": eta_sec,
                    "rate_fps": round(rate, 2),
                    "message": f"Varrendo {format_timestamp(ts_sec)} ({round(pct, 1)}%) • {len(self._detections)} detecções",
                }
            )
            snap_prog = dict(self._progress)

        self._emit(
            {
                "type": "scan_progress",
                "progress": snap_prog,
                "preview": preview_b64,
            }
        )

    def _finish_with_error(self, message: str, user: str) -> None:
        with self._lock:
            self._state = "error"
            self._progress["message"] = message
            self._emit({"type": "scan_error", "message": message, "progress": dict(self._progress)})
        self.logger.log(message, "ERROR", "SCAN", user=user)
