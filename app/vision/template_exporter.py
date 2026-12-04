"""Gerador de templates (recortes em templates\\<marca>_<data>\\), exportador YOLO e consulta de lotes."""
from __future__ import annotations

import io
import json
import re
import shutil
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2

from app.core.config_manager import ConfigManager
from app.core.log_manager import LogManager
from app.vision.video_pipeline import clamp_box, enhance_template_image, format_timestamp


def sanitize_folder_token(name: str) -> str:
    """Transforma 'Itaú Unibanco' em 'Itau_Unibanco' seguro para pastas Windows."""
    nfkd = unicodedata.normalize("NFKD", name or "marca")
    ascii_only = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    clean = re.sub(r"[^a-zA-Z0-9]+", "_", ascii_only).strip("_")
    return clean or "Marca"


class TemplateExporter:
    """Recorta detecções aprovadas em templates/<marca>_<data>/ e lista/exporta lotes criados."""

    def __init__(self, config: ConfigManager, logger: LogManager):
        self.config = config
        self.logger = logger

    def generate_templates(
        self,
        detections: List[Dict[str, Any]],
        video_meta: Dict[str, Any],
        engine_mode: str,
        user: str,
        export_yolo: bool = False,
        padding_pct: Optional[float] = None,
        save_full_frame: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Gera recortes para todas as detecções aprovadas agrupadas em templates/<marca>_<YYYY-MM-DD>/.
        """
        if not detections:
            raise ValueError("Nenhuma detecção selecionada para gerar templates.")

        proc = self.config.get_settings().get("processing", {})
        pad = float(padding_pct if padding_pct is not None else proc.get("crop_padding_pct", 14))
        tpl_quality = str(proc.get("template_quality", "high") or "high").lower()
        if tpl_quality not in ("original", "balanced", "high", "ultra"):
            tpl_quality = "high"
        target_long_side = max(48, int(proc.get("template_target_size", 420) or 420))
        jpg_quality = max(70, min(100, int(proc.get("template_jpeg_quality", 96) or 96)))
        yolo_upscale = bool(proc.get("yolo_upscale_frames", True))
        img_ext = (proc.get("image_format", "jpg") or "jpg").lower().lstrip(".")
        if img_ext == "jpeg":
            img_ext = "jpg"
        if img_ext not in ("jpg", "png"):
            img_ext = "jpg"
        keep_full = bool(
            save_full_frame
            if save_full_frame is not None
            else proc.get("save_full_frame_with_template", True)
        )

        templates_root = self.config.get_templates_dir()
        templates_root.mkdir(parents=True, exist_ok=True)
        date_str = datetime.now().strftime("%Y-%m-%d")
        run_stamp = datetime.now().strftime("%H%M%S")

        # Agrupa por marca
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for d in detections:
            grouped.setdefault(d["brand_name"], []).append(d)

        created_batches: List[Dict[str, Any]] = []
        total_saved = 0

        for brand_name, items in grouped.items():
            brand_slug = sanitize_folder_token(brand_name)
            folder_name = f"{brand_slug}_{date_str}"
            batch_dir = templates_root / folder_name
            batch_dir.mkdir(parents=True, exist_ok=True)

            frames_dir = batch_dir / "frames"
            yolo_dir = batch_dir / "yolo"
            if keep_full or export_yolo:
                frames_dir.mkdir(parents=True, exist_ok=True)
            if export_yolo:
                (yolo_dir / "labels").mkdir(parents=True, exist_ok=True)
                (yolo_dir / "classes.txt").write_text(f"{brand_name}\n", encoding="utf-8")

            meta_path = batch_dir / "metadata.json"
            existing_meta: Dict[str, Any] = {}
            if meta_path.exists():
                try:
                    existing_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except Exception:
                    existing_meta = {}

            meta_items: List[Dict[str, Any]] = list(existing_meta.get("items") or [])
            saved_in_brand = 0

            for idx, det in enumerate(items, start=1):
                frame_path = Path(det.get("frame_file", ""))
                if not frame_path.exists():
                    continue
                frame_bgr = cv2.imread(str(frame_path))
                if frame_bgr is None or frame_bgr.size == 0:
                    continue
                fh, fw = frame_bgr.shape[:2]
                box = det.get("box") or [0, 0, fw, fh]
                x1, y1, x2, y2 = clamp_box(
                    (int(box[0]), int(box[1]), int(box[2]), int(box[3])),
                    fw,
                    fh,
                    padding_pct=pad,
                )
                crop = frame_bgr[y1:y2, x1:x2]
                ch, cw = crop.shape[:2]
                if cw < 4 or ch < 4:
                    continue
                # Amplia e realça proporcionalmente conforme qualidade do vídeo (sem distorção)
                crop = enhance_template_image(
                    crop,
                    source_frame_height=fh,
                    quality_mode=tpl_quality,
                    target_long_side=target_long_side,
                    is_full_frame=False,
                )
                ch, cw = crop.shape[:2]

                ts_sec = float(det.get("timestamp_sec", 0.0))
                ts_tag = format_timestamp(ts_sec).replace(":", "m") + "s"
                conf_int = int(round(float(det.get("confidence", 0))))
                base_stem = f"{brand_slug}_{ts_tag}_c{conf_int}_{run_stamp}_{idx:03d}"
                crop_filename = f"{base_stem}.{img_ext}"
                crop_path = batch_dir / crop_filename

                if img_ext == "jpg":
                    cv2.imwrite(str(crop_path), crop, [int(cv2.IMWRITE_JPEG_QUALITY), jpg_quality])
                else:
                    cv2.imwrite(str(crop_path), crop)

                out_fw, out_fh = fw, fh
                full_frame_rel = ""
                if keep_full or export_yolo:
                    full_name = f"{base_stem}_frame.jpg"
                    save_frame = frame_bgr
                    if yolo_upscale and tpl_quality != "original" and max(fw, fh) < 720:
                        save_frame = enhance_template_image(
                            frame_bgr,
                            source_frame_height=fh,
                            quality_mode=tpl_quality,
                            is_full_frame=True,
                        )
                    out_fh, out_fw = save_frame.shape[:2]
                    cv2.imwrite(str(frames_dir / full_name), save_frame, [int(cv2.IMWRITE_JPEG_QUALITY), jpg_quality])
                    full_frame_rel = f"frames/{full_name}"

                yolo_rel = ""
                if export_yolo:
                    # Coordenadas normalizadas YOLO (sem padding excessivo: usa caixa exata clampeada)
                    bx1, by1, bx2, by2 = clamp_box(
                        (int(box[0]), int(box[1]), int(box[2]), int(box[3])), fw, fh, padding_pct=0.0
                    )
                    xc = ((bx1 + bx2) / 2.0) / float(fw)
                    yc = ((by1 + by2) / 2.0) / float(fh)
                    bw = (bx2 - bx1) / float(fw)
                    bh = (by2 - by1) / float(fh)
                    lbl_name = f"{base_stem}_frame.txt"
                    (yolo_dir / "labels" / lbl_name).write_text(
                        f"0 {xc:.6f} {yc:.6f} {bw:.6f} {bh:.6f}\n", encoding="utf-8"
                    )
                    yolo_rel = f"yolo/labels/{lbl_name}"

                meta_items.append(
                    {
                        "id": f"{folder_name}/{crop_filename}",
                        "filename": crop_filename,
                        "frame_rel": full_frame_rel,
                        "yolo_label_rel": yolo_rel,
                        "brand_name": brand_name,
                        "timestamp_sec": round(ts_sec, 2),
                        "timestamp_formatted": format_timestamp(ts_sec),
                        "confidence": round(float(det.get("confidence", 0)), 1),
                        "sharpness": round(float(det.get("sharpness", 0)), 1),
                        "method": det.get("method", engine_mode),
                        "placement": det.get("placement", ""),
                        "crop_width": cw,
                        "crop_height": ch,
                        "frame_width": out_fw,
                        "frame_height": out_fh,
                        "box": [x1, y1, x2, y2],
                        "video_name": video_meta.get("name", ""),
                        "created_by": user,
                        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    }
                )
                saved_in_brand += 1
                total_saved += 1

            batch_meta = {
                "folder_name": folder_name,
                "brand_name": brand_name,
                "date": date_str,
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "engine_mode": engine_mode,
                "has_yolo": export_yolo or bool(existing_meta.get("has_yolo", False)),
                "created_by": user,
                "video_name": video_meta.get("name", ""),
                "count": len(meta_items),
                "items": meta_items,
            }
            meta_path.write_text(json.dumps(batch_meta, indent=2, ensure_ascii=False), encoding="utf-8")
            created_batches.append(
                {
                    "folder_name": folder_name,
                    "brand_name": brand_name,
                    "path": str(batch_dir),
                    "saved_now": saved_in_brand,
                    "total_in_folder": len(meta_items),
                    "has_yolo": batch_meta["has_yolo"],
                }
            )

        self.logger.log(
            f"Templates gerados: {total_saved} recorte(s) em {len(created_batches)} pasta(s) ({', '.join(b['folder_name'] for b in created_batches)}).",
            "SUCCESS",
            "TEMPLATE",
            user=user,
        )
        return {
            "total_saved": total_saved,
            "templates_root": str(templates_root),
            "batches": created_batches,
        }

    def list_batches(self, brand_filter: str = "", search: str = "") -> List[Dict[str, Any]]:
        """Lê todas as pastas em templates/ e retorna lotes prontos para a aba Consulta de Templates."""
        root = self.config.get_templates_dir()
        if not root.exists():
            return []

        bf = (brand_filter or "").strip().lower()
        q = (search or "").strip().lower()
        batches: List[Dict[str, Any]] = []

        for entry in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not entry.is_dir():
                continue
            meta_path = entry / "metadata.json"
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except Exception:
                    meta = {}
            else:
                meta = {}

            # Garante listagem mesmo de pastas criadas manualmente sem metadata.json
            image_files = sorted(
                [
                    p.name
                    for p in entry.iterdir()
                    if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
                ]
            )
            items = meta.get("items") or []
            if not items and image_files:
                items = [
                    {
                        "id": f"{entry.name}/{fn}",
                        "filename": fn,
                        "frame_rel": "",
                        "yolo_label_rel": "",
                        "brand_name": meta.get("brand_name") or entry.name.split("_")[0],
                        "timestamp_formatted": "--:--",
                        "confidence": 0,
                        "method": "manual",
                        "video_name": "",
                    }
                    for fn in image_files
                ]
            else:
                # Filtra itens cujo arquivo ainda existe no disco
                existing_set = set(image_files)
                items = [it for it in items if it.get("filename") in existing_set]

            brand_name = meta.get("brand_name") or entry.name.rsplit("_", 1)[0]
            date_str = meta.get("date") or datetime.fromtimestamp(entry.stat().st_mtime).strftime("%Y-%m-%d")

            if bf and bf != "all" and bf != brand_name.lower():
                continue
            if q:
                hay = f"{entry.name} {brand_name} {meta.get('video_name', '')} {date_str}".lower()
                if q not in hay:
                    continue

            batches.append(
                {
                    "folder_name": entry.name,
                    "full_path": str(entry.resolve()),
                    "brand_name": brand_name,
                    "date": date_str,
                    "updated_at": meta.get("updated_at")
                    or datetime.fromtimestamp(entry.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    "engine_mode": meta.get("engine_mode", "local"),
                    "video_name": meta.get("video_name", ""),
                    "created_by": meta.get("created_by", ""),
                    "has_yolo": bool(meta.get("has_yolo") or (entry / "yolo").exists()),
                    "count": len(items),
                    "items": items,
                }
            )
        return batches

    def delete_template_item(self, folder_name: str, filename: str, user: str = "sistema") -> bool:
        root = self.config.get_templates_dir().resolve()
        batch_dir = (root / folder_name).resolve()
        try:
            batch_dir.relative_to(root)
        except ValueError:
            raise PermissionError("Caminho inválido.")

        target = (batch_dir / filename).resolve()
        if not target.exists():
            return False
        target.unlink()

        meta_path = batch_dir / "metadata.json"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                items = [it for it in (meta.get("items") or []) if it.get("filename") != filename]
                meta["items"] = items
                meta["count"] = len(items)
                meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        self.logger.log(f"Template removido: {folder_name}/{filename}", "INFO", "TEMPLATE", user=user)
        return True

    def delete_batch(self, folder_name: str, user: str = "sistema") -> bool:
        root = self.config.get_templates_dir().resolve()
        batch_dir = (root / folder_name).resolve()
        try:
            batch_dir.relative_to(root)
        except ValueError:
            raise PermissionError("Caminho inválido.")
        if not batch_dir.exists() or batch_dir == root:
            return False
        shutil.rmtree(batch_dir)
        self.logger.log(f"Pasta de templates excluída: {folder_name}", "WARNING", "TEMPLATE", user=user)
        return True

    def build_batch_zip(self, folder_name: str) -> bytes:
        root = self.config.get_templates_dir().resolve()
        batch_dir = (root / folder_name).resolve()
        try:
            batch_dir.relative_to(root)
        except ValueError:
            raise PermissionError("Caminho inválido.")
        if not batch_dir.exists():
            raise FileNotFoundError(f"Lote não encontrado: {folder_name}")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in batch_dir.rglob("*"):
                if file_path.is_file():
                    arc = str(file_path.relative_to(batch_dir)).replace("\\", "/")
                    zf.write(file_path, arcname=f"{folder_name}/{arc}")
        return buf.getvalue()
