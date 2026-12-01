"""Motor Local Multi-Marca (CPU/GPU ONNX): RapidOCR + Fuzzy Matching + Feature/Logo Matching."""
from __future__ import annotations

import re
import threading
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from rapidfuzz import fuzz

from app.core.log_manager import LogManager
from app.vision.video_pipeline import box_iou, clamp_box


def normalize_brand_text(text: str) -> str:
    """Remove acentos, pontuação e normaliza espaços em minúsculas."""
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text)
    ascii_only = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", ascii_only).lower()
    return " ".join(cleaned.split())


# Radicais genéricos muito comuns em placas esportivas (evita colisão ex: 1xBet != Betano != Superbet)
GENERIC_BRAND_ROOTS = ("bet", "bank", "banco", "store", "sport", "sports", "brasil", "play", "club", "casa")


def _extract_distinctive_part(norm_compact: str) -> str:
    """De 'betano' retorna 'ano'; de 'superbet' retorna 'super'; de 'betnacional' retorna 'nacional'."""
    for root in GENERIC_BRAND_ROOTS:
        if len(norm_compact) > len(root) + 1:
            if norm_compact.startswith(root):
                return norm_compact[len(root) :]
            if norm_compact.endswith(root):
                return norm_compact[: -len(root)]
    return ""


def _best_window_ratio(needle: str, haystack: str) -> float:
    """Compara needle contra janelas de tamanho similar dentro de haystack (sem inflar strings curtas)."""
    n = len(needle)
    h = len(haystack)
    if h <= n:
        return float(fuzz.ratio(haystack, needle))
    best = 0.0
    for win_len in {n, max(1, n - 1), n + 1}:
        if win_len > h:
            continue
        for i in range(0, h - win_len + 1):
            r = float(fuzz.ratio(haystack[i : i + win_len], needle))
            if r > best:
                best = r
    return best


def score_text_against_brand(ocr_text: str, brand_terms: List[str]) -> Tuple[float, str]:
    """
    Compara um texto detectado pelo OCR contra o nome e aliases de uma marca.
    Protege contra falsos positivos em textos curtos e contra colisão de radicais genéricos
    (ex: nunca confunde 'XBET' / '1XBET' / '7KBET' com 'Betano' ou 'Superbet').
    Retorna (score_0_100, termo_casado).
    """
    norm_ocr = normalize_brand_text(ocr_text)
    if not norm_ocr or len(norm_ocr) < 2:
        return 0.0, ""

    ocr_compact = norm_ocr.replace(" ", "")
    ocr_tokens = norm_ocr.split()
    best_score = 0.0
    best_term = ""

    for term in brand_terms:
        norm_t = normalize_brand_text(term)
        if not norm_t:
            continue
        t_compact = norm_t.replace(" ", "")
        t_len = len(t_compact)

        # 1) Match exato inteiro
        if norm_t == norm_ocr or t_compact == ocr_compact:
            return 100.0, term

        # 2) Termos muito curtos (<= 4 chars, ex: Itaú, Alfa, Brax): exige match de palavra inteira
        if t_len <= 4:
            if norm_t in ocr_tokens:
                return 97.0, term
            for tok in ocr_tokens:
                if abs(len(tok) - t_len) <= 1 and len(tok) >= 3:
                    r = float(fuzz.ratio(tok, norm_t))
                    if r >= 82.0 and r > best_score:
                        best_score = r * 0.96
                        best_term = term
            continue

        # 3) Substring exata completa (ex: 'betnacional' dentro de 'betnacionalgetnacnal')
        if t_compact in ocr_compact:
            score = 96.0
        else:
            # Trava anti-colisão de radicais genéricos (ex: 'bet' em Betano vs 1xBet / Superbet / 7kBet)
            distinctive = _extract_distinctive_part(t_compact)
            if distinctive:
                dist_score = _best_window_ratio(distinctive, ocr_compact)
                # Para parte distintiva curta (ex: 'ano' de Betano), exige match quase exato (>= 80%);
                # para mais longa (ex: 'super', 'nacional'), exige >= 72%.
                min_dist = 80.0 if len(distinctive) <= 4 else 72.0
                if dist_score < min_dist:
                    continue

            # Se o texto OCR é menor que o nome da marca, compara palavra inteira (nunca partial_ratio!)
            if len(ocr_compact) < t_len:
                if len(ocr_compact) / float(t_len) < 0.72:
                    continue
                score = float(fuzz.ratio(ocr_compact, t_compact))
            else:
                # Se o texto OCR é maior (ex: placa repetida ou frase), usa janela deslizante do tamanho da marca
                r_win = _best_window_ratio(t_compact, ocr_compact)
                r_tok = max((float(fuzz.ratio(tok, t_compact)) for tok in ocr_tokens), default=0.0)
                score = max(r_win * 0.96, r_tok)

        if score >= 76.0 and score > best_score:
            best_score = score
            best_term = term

    return round(best_score, 1), best_term


class LocalBrandDetector:
    """Detector local multi-marca usando RapidOCR (ONNX) + Feature Matching para logos de referência."""

    def __init__(self, logger: LogManager, brand_refs_dir: Path):
        self.logger = logger
        self.brand_refs_dir = Path(brand_refs_dir)
        self._ocr_local = threading.local()
        self._ocr_lock = threading.RLock()
        self._ocr_available: Optional[bool] = None
        self._logged_init = False
        self._ref_cache: Dict[str, Tuple[np.ndarray, Any, Any]] = {}

    def _get_ocr(self, skip_upside_down: bool = True, intra_threads: int = 2):
        """Retorna instância RapidOCR dedicada à thread atual (segura para execução paralela)."""
        key = (bool(skip_upside_down), int(max(1, intra_threads)))
        cached = getattr(self._ocr_local, "ocr_pair", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        if self._ocr_available is False:
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR

            ocr_inst = RapidOCR(
                use_cls=not skip_upside_down,
                intra_op_num_threads=int(max(1, intra_threads)),
                inter_op_num_threads=1,
            )
            self._ocr_local.ocr_pair = (key, ocr_inst)
            with self._ocr_lock:
                self._ocr_available = True
                if not self._logged_init:
                    self._logged_init = True
                    mode_txt = "use_cls=False (rápido)" if skip_upside_down else "use_cls=True (180°)"
                    self.logger.log(
                        f"Motor Local RapidOCR (ONNX Runtime) inicializado ({mode_txt}, {intra_threads}T/worker).",
                        "INFO",
                        "VISION",
                    )
            return ocr_inst
        except Exception as exc:
            with self._ocr_lock:
                self._ocr_available = False
                if not self._logged_init:
                    self._logged_init = True
                    self.logger.log(
                        f"RapidOCR indisponível ({exc}). Usando apenas matching visual de referência.",
                        "WARNING",
                        "VISION",
                    )
            return None

    def _load_reference_features(self, ref_filename: str):
        if ref_filename in self._ref_cache:
            return self._ref_cache[ref_filename]
        p = self.brand_refs_dir / ref_filename
        if not p.exists():
            return None
        img = cv2.imread(str(p), cv2.IMREAD_GRAYSCALE)
        if img is None or img.size == 0:
            return None
        akaze = cv2.AKAZE_create()
        kp, des = akaze.detectAndCompute(img, None)
        entry = (img, kp, des)
        self._ref_cache[ref_filename] = entry
        return entry

    def _detect_by_reference_logos(
        self,
        frame_bgr: np.ndarray,
        brands: List[Dict[str, Any]],
        min_confidence: float,
    ) -> List[Dict[str, Any]]:
        """Procura marcas usando imagens de referência (útil para logos gráficos sem texto)."""
        brands_with_refs = [b for b in brands if b.get("reference_images")]
        if not brands_with_refs:
            return []

        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        fh, fw = gray.shape[:2]
        akaze = cv2.AKAZE_create()
        kp_frame, des_frame = akaze.detectAndCompute(gray, None)
        bf = cv2.BFMatcher(cv2.NORM_HAMMING)

        detections: List[Dict[str, Any]] = []
        for brand in brands_with_refs:
            for ref_name in brand.get("reference_images", []):
                ref_data = self._load_reference_features(ref_name)
                if not ref_data:
                    continue
                ref_img, kp_ref, des_ref = ref_data
                rh, rw = ref_img.shape[:2]

                # 1) Feature matching (invariante a escala/rotação)
                matched = False
                if des_ref is not None and des_frame is not None and len(kp_ref) >= 6 and len(kp_frame) >= 6:
                    try:
                        matches = bf.knnMatch(des_ref, des_frame, k=2)
                        good = []
                        for pair in matches:
                            if len(pair) == 2 and pair[0].distance < 0.75 * pair[1].distance:
                                good.append(pair[0])
                        if len(good) >= 8:
                            src_pts = np.float32([kp_ref[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
                            dst_pts = np.float32([kp_frame[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
                            H, mask = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 5.0)
                            if H is not None and mask is not None:
                                inliers = int(mask.sum())
                                if inliers >= 7:
                                    corners = np.float32([[0, 0], [rw, 0], [rw, rh], [0, rh]]).reshape(-1, 1, 2)
                                    proj = cv2.perspectiveTransform(corners, H).reshape(-1, 2)
                                    x1, y1 = int(np.min(proj[:, 0])), int(np.min(proj[:, 1]))
                                    x2, y2 = int(np.max(proj[:, 0])), int(np.max(proj[:, 1]))
                                    if (x2 - x1) >= 16 and (y2 - y1) >= 12 and (x2 - x1) < fw * 0.95:
                                        conf = min(98.0, 58.0 + inliers * 2.8)
                                        if conf >= min_confidence:
                                            detections.append(
                                                {
                                                    "brand_id": brand["id"],
                                                    "brand_name": brand["name"],
                                                    "color": brand.get("color", "#06B6D4"),
                                                    "box": clamp_box((x1, y1, x2, y2), fw, fh),
                                                    "confidence": round(conf, 1),
                                                    "method": "logo_feature_local",
                                                    "placement": "logo_visual",
                                                    "matched_text": f"Ref: {ref_name} ({inliers} inliers)",
                                                }
                                            )
                                            matched = True
                    except Exception:
                        pass

                # 2) Fallback multi-scale template matching para logos pequenos/simples
                if not matched and rw >= 16 and rh >= 12:
                    best_val = 0.0
                    best_box = None
                    for scale in (0.4, 0.65, 0.9, 1.2):
                        tw = int(rw * scale)
                        th = int(rh * scale)
                        if tw < 16 or th < 12 or tw >= fw or th >= fh:
                            continue
                        tpl = cv2.resize(ref_img, (tw, th), interpolation=cv2.INTER_AREA)
                        res = cv2.matchTemplate(gray, tpl, cv2.TM_CCOEFF_NORMED)
                        _, max_val, _, max_loc = cv2.minMaxLoc(res)
                        if max_val > best_val:
                            best_val = float(max_val)
                            best_box = (max_loc[0], max_loc[1], max_loc[0] + tw, max_loc[1] + th)
                    conf = round(best_val * 100.0, 1)
                    if best_box and conf >= max(min_confidence, 74.0):
                        detections.append(
                            {
                                "brand_id": brand["id"],
                                "brand_name": brand["name"],
                                "color": brand.get("color", "#06B6D4"),
                                "box": clamp_box(best_box, fw, fh),
                                "confidence": conf,
                                "method": "logo_template_local",
                                "placement": "logo_visual",
                                "matched_text": f"Ref: {ref_name}",
                            }
                        )
        return detections

    def detect_frame(
        self,
        frame_bgr: np.ndarray,
        brands: List[Dict[str, Any]],
        min_confidence: float = 55.0,
        skip_upside_down: bool = True,
        intra_threads: int = 2,
    ) -> List[Dict[str, Any]]:
        """Executa detecção multi-marca no frame (retorna coordenadas no espaço do frame recebido)."""
        if frame_bgr is None or frame_bgr.size == 0 or not brands:
            return []

        fh, fw = frame_bgr.shape[:2]
        raw_detections: List[Dict[str, Any]] = []

        # 1) OCR Neural (RapidOCR ONNX) + Fuzzy Matching para todas as marcas selecionadas
        ocr = self._get_ocr(skip_upside_down=skip_upside_down, intra_threads=intra_threads)
        if ocr is not None:
            try:
                result, _ = ocr(frame_bgr, use_det=True, use_cls=not skip_upside_down, use_rec=True)
                if result:
                    for item in result:
                        poly, text, ocr_score = item[0], str(item[1] or ""), float(item[2] or 0.0)
                        if not text.strip() or ocr_score < 0.30:
                            continue
                        xs = [p[0] for p in poly]
                        ys = [p[1] for p in poly]
                        box = clamp_box((int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))), fw, fh)

                        for brand in brands:
                            terms = [brand["name"]] + list(brand.get("aliases") or [])
                            sim_score, matched_term = score_text_against_brand(text, terms)
                            if sim_score < 68.0:
                                continue
                            # Confiança combinada: 65% similaridade textual + 35% confiança neural do OCR
                            combined_conf = round(sim_score * 0.65 + (ocr_score * 100.0) * 0.35, 1)
                            if combined_conf >= min_confidence:
                                raw_detections.append(
                                    {
                                        "brand_id": brand["id"],
                                        "brand_name": brand["name"],
                                        "color": brand.get("color", "#06B6D4"),
                                        "box": box,
                                        "confidence": min(99.5, combined_conf),
                                        "method": "ocr_local",
                                        "placement": "texto_ou_placa",
                                        "matched_text": f"{text.strip()} (~{matched_term})",
                                    }
                                )
            except Exception as exc:
                self.logger.log(f"Erro no OCR local do frame: {exc}", "WARNING", "VISION")

        # 2) Matching visual por imagens de referência (se cadastradas)
        raw_detections.extend(self._detect_by_reference_logos(frame_bgr, brands, min_confidence))

        # 3) NMS por marca para eliminar caixas duplicadas sobrepostas
        return self._nms_per_brand(raw_detections)

    @staticmethod
    def _nms_per_brand(detections: List[Dict[str, Any]], iou_thresh: float = 0.45) -> List[Dict[str, Any]]:
        if len(detections) <= 1:
            return detections
        sorted_dets = sorted(detections, key=lambda d: d["confidence"], reverse=True)
        kept: List[Dict[str, Any]] = []
        for cand in sorted_dets:
            overlap = False
            for k in kept:
                if k["brand_id"] == cand["brand_id"] and box_iou(k["box"], cand["box"]) >= iou_thresh:
                    overlap = True
                    break
            if not overlap:
                kept.append(cand)
        return kept
