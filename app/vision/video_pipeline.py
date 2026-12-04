"""Pipeline de vídeo: metadados, keyframe/cena, dHash, nitidez (anti-blur) e auto-upscaling."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Tuple

import cv2
import numpy as np


def probe_video_metadata(video_path: str) -> Dict[str, Any]:
    """Lê metadados reais de um arquivo de vídeo via OpenCV."""
    p = Path(video_path)
    if not p.exists() or not p.is_file():
        raise FileNotFoundError(f"Arquivo de vídeo não encontrado: {video_path}")

    cap = cv2.VideoCapture(str(p))
    if not cap.isOpened():
        raise RuntimeError(f"Não foi possível abrir o vídeo (codec não suportado ou arquivo corrompido): {p.name}")

    try:
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        if fps <= 0 or fps > 240:
            fps = 25.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration_sec = round(total_frames / fps, 2) if total_frames > 0 else 0.0
        fourcc_int = int(cap.get(cv2.CAP_PROP_FOURCC) or 0)
        codec = "".join(chr((fourcc_int >> (8 * i)) & 0xFF) for i in range(4)).strip("\x00 ")
        size_bytes = p.stat().st_size
        return {
            "name": p.name,
            "path": str(p.resolve()),
            "width": width,
            "height": height,
            "fps": round(fps, 3),
            "total_frames": total_frames,
            "duration_sec": duration_sec,
            "duration_formatted": format_timestamp(duration_sec),
            "codec": codec or "unknown",
            "size_bytes": size_bytes,
            "size_mb": round(size_bytes / (1024 * 1024), 2),
            "is_low_res_proxy": height > 0 and height < 480,
        }
    finally:
        cap.release()


def format_timestamp(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def compute_dhash(image_bgr: np.ndarray, hash_size: int = 8) -> int:
    """Calcula perceptual dHash 64-bit para deduplicação rápida de frames."""
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    resized = cv2.resize(gray, (hash_size + 1, hash_size), interpolation=cv2.INTER_AREA)
    diff = resized[:, 1:] > resized[:, :-1]
    val = 0
    for bit in diff.flatten():
        val = (val << 1) | int(bool(bit))
    return val


def hamming_distance(h1: int, h2: int) -> int:
    return (h1 ^ h2).bit_count()


def compute_sharpness(image_bgr: np.ndarray) -> float:
    """Mede nitidez usando variância do Laplaciano (quanto maior, mais nítido)."""
    if image_bgr is None or image_bgr.size == 0:
        return 0.0
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    # Normaliza tamanho para que o score seja comparável entre vídeos 240p e 1080p
    h, w = gray.shape[:2]
    if h > 360:
        scale = 360.0 / h
        gray = cv2.resize(gray, (max(1, int(w * scale)), 360), interpolation=cv2.INTER_AREA)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def compute_scene_delta(prev_hist: np.ndarray | None, frame_bgr: np.ndarray) -> Tuple[float, np.ndarray]:
    """Retorna (delta 0..1 onde >0.35 indica corte de cena, histograma atual)."""
    small = cv2.resize(frame_bgr, (160, 90), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [16, 16], [0, 180, 0, 256])
    cv2.normalize(hist, hist)
    if prev_hist is None:
        return 1.0, hist
    corr = float(cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL))
    delta = max(0.0, min(1.0, 1.0 - corr))
    return delta, hist


def enhance_frame_for_detection(
    frame_bgr: np.ndarray,
    enable_auto_upscale: bool = True,
    upscale_min_height: int = 480,
) -> Tuple[np.ndarray, float]:
    """
    Se o vídeo for proxy/baixa resolução (ex: 240x192), aplica upscaling + realce leve
    para aumentar dramaticamente a precisão de OCR e detecção visual.
    Retorna (frame_melhorado, fator_escala_aplicado).
    """
    h, w = frame_bgr.shape[:2]
    scale = 1.0
    if enable_auto_upscale and h > 0 and h < upscale_min_height:
        scale = min(3.0, float(upscale_min_height) / float(h))
        new_w = max(1, int(round(w * scale)))
        new_h = max(1, int(round(h * scale)))
        up = cv2.resize(frame_bgr, (new_w, new_h), interpolation=cv2.INTER_CUBIC)

        # Unsharp Mask suave para recuperar bordas de logotipos e placas de LED
        gaussian = cv2.GaussianBlur(up, (0, 0), sigmaX=1.2)
        sharpened = cv2.addWeighted(up, 1.45, gaussian, -0.45, 0)

        # CLAHE leve no canal L (contraste local sem estourar cores)
        lab = cv2.cvtColor(sharpened, cv2.COLOR_BGR2LAB)
        l_ch, a_ch, b_ch = cv2.split(lab)
        clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))
        l_enh = clahe.apply(l_ch)
        enhanced = cv2.cvtColor(cv2.merge((l_enh, a_ch, b_ch)), cv2.COLOR_LAB2BGR)
        return enhanced, scale

    return frame_bgr, 1.0


def enhance_template_image(
    img_bgr: np.ndarray,
    source_frame_height: int,
    quality_mode: str = "high",
    target_long_side: int = 420,
    is_full_frame: bool = False,
) -> np.ndarray:
    """
    Amplia e realça proporcionalmente (zero distorção) recortes de templates e frames YOLO
    adaptando filtros anti-ruído e nitidez à qualidade real do vídeo de origem:
    - Vídeos proxy/baixa resolução (<480p): remove artefatos de compressão MPEG (bilateral leve),
      aplica upscaling LANCZOS4 proporcional + Unsharp Mask + micro-contraste CLAHE.
    - Vídeos HD/Full HD (>=720p): LANCZOS4 suave + nitidez discreta sem alterar cores naturais.
    """
    if img_bgr is None or img_bgr.size == 0:
        return img_bgr

    mode = (quality_mode or "high").strip().lower()
    if mode == "original":
        h, w = img_bgr.shape[:2]
        if not is_full_frame and min(w, h) < 48:
            sc = 48.0 / float(max(1, min(w, h)))
            return cv2.resize(
                img_bgr,
                (max(1, int(round(w * sc))), max(1, int(round(h * sc)))),
                interpolation=cv2.INTER_LANCZOS4,
            )
        return img_bgr

    h, w = img_bgr.shape[:2]
    long_side = max(w, h)
    is_low_res_src = source_frame_height > 0 and source_frame_height < 480

    if is_full_frame:
        target = 960 if mode == "ultra" else (720 if mode == "high" else 640)
        max_scale = 3.5 if is_low_res_src else 1.5
    else:
        default_t = 640 if mode == "ultra" else (420 if mode == "high" else 320)
        target = max(96, int(target_long_side or default_t))
        max_scale = 6.5 if is_low_res_src else 4.0

    scale = 1.0
    if long_side > 0 and long_side < target:
        scale = min(max_scale, float(target) / float(long_side))
    elif not is_full_frame and min(w, h) < 96:
        scale = min(max_scale, 96.0 / float(max(1, min(w, h))))

    out = img_bgr
    # Em vídeos de baixa resolução com blocos MPEG, suaviza ruído ANTES de ampliar para evitar bordas pixeladas
    if is_low_res_src and scale > 1.25 and not is_full_frame:
        out = cv2.bilateralFilter(out, d=5, sigmaColor=24, sigmaSpace=24)

    if scale > 1.05:
        new_w = max(1, int(round(w * scale)))
        new_h = max(1, int(round(h * scale)))
        out = cv2.resize(out, (new_w, new_h), interpolation=cv2.INTER_LANCZOS4)

    # Nitidez adaptativa conforme modo e qualidade da fonte
    if mode == "ultra":
        sigma, amount = (1.15, 0.55) if is_low_res_src else (0.95, 0.35)
    elif mode == "high":
        sigma, amount = (1.05, 0.42) if is_low_res_src else (0.9, 0.25)
    else:
        sigma, amount = (1.0, 0.28) if is_low_res_src else (0.85, 0.18)

    gaussian = cv2.GaussianBlur(out, (0, 0), sigmaX=sigma)
    out = cv2.addWeighted(out, 1.0 + amount, gaussian, -amount, 0)

    # Realce suave de contraste local no canal L apenas em vídeos proxy/baixa resolução
    if is_low_res_src:
        lab = cv2.cvtColor(out, cv2.COLOR_BGR2LAB)
        l_ch, a_ch, b_ch = cv2.split(lab)
        clip = 1.8 if mode == "ultra" else 1.4
        clahe = cv2.createCLAHE(clipLimit=clip, tileGridSize=(8, 8))
        l_enh = clahe.apply(l_ch)
        out = cv2.cvtColor(cv2.merge((l_enh, a_ch, b_ch)), cv2.COLOR_LAB2BGR)

    return out


def clamp_box(
    box: Tuple[int, int, int, int], width: int, height: int, padding_pct: float = 0.0
) -> Tuple[int, int, int, int]:
    """Aplica margem percentual opcional e garante caixa dentro dos limites do frame."""
    x1, y1, x2, y2 = box
    x1, x2 = min(x1, x2), max(x1, x2)
    y1, y2 = min(y1, y2), max(y1, y2)
    bw = max(1, x2 - x1)
    bh = max(1, y2 - y1)
    if padding_pct > 0:
        px = int(round(bw * (padding_pct / 100.0)))
        py = int(round(bh * (padding_pct / 100.0)))
        x1 -= px
        x2 += px
        y1 -= py
        y2 += py
    x1 = max(0, min(width - 1, int(x1)))
    y1 = max(0, min(height - 1, int(y1)))
    x2 = max(x1 + 1, min(width, int(x2)))
    y2 = max(y1 + 1, min(height, int(y2)))
    return x1, y1, x2, y2


def box_iou(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    iw = max(0, ix2 - ix1)
    ih = max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / float(area_a + area_b - inter)
