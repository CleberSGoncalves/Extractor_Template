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

# Paleta de cores para marcas descobertas dinamicamente no modo "Localizar qualquer marca"
DISCOVERED_BRAND_COLORS = (
    "#F59E0B",
    "#EC4899",
    "#8B5CF6",
    "#14B8A6",
    "#F97316",
    "#84CC16",
    "#38BDF8",
    "#E879F9",
    "#FB7185",
    "#22C55E",
)

# Palavras comuns de placar/GC de transmissão esportiva que NÃO são marcas comerciais
DISCOVERY_STOPWORDS = {
    "live",
    "ao vivo",
    "aovivo",
    "replay",
    "intervalo",
    "fim de jogo",
    "fimdejogo",
    "placar",
    "tempo",
    "posse",
    "chutes",
    "faltas",
    "escanteios",
    "impedimentos",
    "estatisticas",
    "escalacao",
    "substituicao",
    "arbitro",
    "tecnico",
    "cartao",
    "amarelo",
    "vermelho",
    "penalti",
    "gols",
    "gol",
    "campeonato",
    "brasileiro",
    "brasileirao",
    "rodada",
    "classificacao",
    "estadio",
    "arena",
    "sport",
    "corinthians",
    "palmeiras",
    "flamengo",
    "sao paulo",
    "saopaulo",
    "gremio",
    "internacional",
    "vasco",
    "botafogo",
    "fluminense",
    "cruzeiro",
    "atletico",
    "santos",
    "bahia",
    "fortaleza",
    "vitoria",
    "juventude",
    "mirassol",
    "ceara",
    "bragantino",
}

_OCR_DIGIT_TO_LETTER = str.maketrans("015", "ois")


def discovered_brand_color(brand_name: str) -> str:
    key = normalize_brand_text(brand_name).replace(" ", "")
    h = sum((i + 1) * ord(ch) for i, ch in enumerate(key))
    return DISCOVERED_BRAND_COLORS[h % len(DISCOVERED_BRAND_COLORS)]


def discovered_brand_id(brand_name: str) -> int:
    key = normalize_brand_text(brand_name).replace(" ", "")
    h = sum((i + 7) * ord(ch) for i, ch in enumerate(key)) % 900000
    return -(1000 + h)


def extract_discovered_brand(
    raw_text: str,
    box: Tuple[int, int, int, int],
    frame_w: int,
    frame_h: int,
    ocr_score: float,
) -> Optional[str]:
    """
    Avalia se um texto detectado pelo OCR parece ser uma marca comercial real (placa de estádio,
    camisa, backdrop, patrocínio) filtrando relógios/headers de transmissão, placares e ruído OCR.
    Retorna o nome limpo para exibição ou None se for ruído/GC.
    """
    if ocr_score < 0.62:
        return None
    txt = (raw_text or "").strip()
    if not txt:
        return None

    # Filtra cabeçalho técnico no topo da transmissão (ex: "SP1-PR1-24/09/25 13:07:23-GSP")
    _, y1, _, y2 = box
    if frame_h > 0 and y2 < int(frame_h * 0.14):
        if re.search(r"\d{2}[/:.-]\d{2}", txt) or "sp1" in txt.lower() or "pr1" in txt.lower() or "gsp" in txt.lower():
            return None

    # Rejeita datas, horários, placares, formações (4-3-3) e códigos seriais
    if re.search(r"\d{2}[/:]\d{2}", txt):
        return None
    if re.fullmatch(r"[\d\s\-xX.:/]+", txt):
        return None

    norm = normalize_brand_text(txt)
    if not norm or norm in DISCOVERY_STOPWORDS:
        return None
    compact = norm.replace(" ", "")
    if compact in DISCOVERY_STOPWORDS:
        return None

    # Tamanho razoável para nome de marca (evita lixo de 1-3 letras ou faixas embaralhadas gigantes)
    if len(compact) < 4 or len(compact) > 20:
        return None
    if len(txt.split()) > 3:
        return None

    # Precisa ter predominância de letras (evita códigos tipo XC01477, X067, 2170)
    alpha_chars = [c for c in compact if c.isalpha()]
    digit_chars = [c for c in compact if c.isdigit()]
    if len(alpha_chars) < 3:
        return None
    if len(digit_chars) > len(alpha_chars):
        return None
    if re.match(r"^[a-z]{1,2}\d{3,}$", compact):
        return None

    # Checagem fonética simples: evita sopa de consoantes de OCR borrado (ex: ZACAOSCCSNONDAPENDE)
    vowels = sum(1 for c in alpha_chars if c in "aeiouy")
    v_ratio = vowels / float(len(alpha_chars))
    if v_ratio < 0.16 or v_ratio > 0.80:
        return None
    if re.search(r"[^aeiouy\d]{5,}", compact):
        return None

    # Limpa pontuação nas bordas mantendo pontos/hífens internos válidos (ex: 7K.BET.BR)
    cleaned = re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", txt).strip()
    if len(cleaned) < 4:
        return None
    # Normaliza capitalização amigável (siglas/placas curtas em MAIÚSCULO, palavras comuns Capitalizadas)
    if cleaned.isupper() and len(cleaned) <= 12:
        return cleaned
    return " ".join(w.upper() if len(w) <= 3 else w.capitalize() for w in cleaned.split())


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
    (ex: nunca confunde 'XBET' / '1XBET' / '7KBET' com 'Betano' ou 'Superbet'),
    enquanto preserva alta sensibilidade para marcas longas/distintivas (ex: 'quartzolite')
    mesmo quando parcialmente cortadas ou com troca de dígitos parecidos (0/O, 1/I, 5/S).
    Retorna (score_0_100, termo_casado).
    """
    norm_ocr = normalize_brand_text(ocr_text)
    if not norm_ocr or len(norm_ocr) < 2:
        return 0.0, ""

    ocr_compact_raw = norm_ocr.replace(" ", "")
    ocr_tokens_raw = norm_ocr.split()
    best_score = 0.0
    best_term = ""

    for term in brand_terms:
        norm_t = normalize_brand_text(term)
        if not norm_t:
            continue
        t_compact = norm_t.replace(" ", "")
        t_len = len(t_compact)

        # Se a marca não contém números (ex: quartzolite, Assaí, Betano), normaliza ruídos OCR 0->o, 1->i, 5->s
        if t_compact.isalpha():
            ocr_compact = ocr_compact_raw.translate(_OCR_DIGIT_TO_LETTER)
            ocr_tokens = [tok.translate(_OCR_DIGIT_TO_LETTER) for tok in ocr_tokens_raw]
            norm_ocr_cmp = norm_ocr.translate(_OCR_DIGIT_TO_LETTER)
        else:
            ocr_compact = ocr_compact_raw
            ocr_tokens = ocr_tokens_raw
            norm_ocr_cmp = norm_ocr

        # 1) Match exato inteiro
        if norm_t == norm_ocr_cmp or t_compact == ocr_compact:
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
        distinctive = _extract_distinctive_part(t_compact)
        if t_compact in ocr_compact:
            score = 96.0
        else:
            # Trava anti-colisão de radicais genéricos (ex: 'bet' em Betano vs 1xBet / Superbet / 7kBet)
            if distinctive:
                dist_score = _best_window_ratio(distinctive, ocr_compact)
                # Para parte distintiva curta (ex: 'ano' de Betano), exige match quase exato (>= 80%);
                # para mais longa (ex: 'super', 'nacional'), exige >= 72%.
                min_dist = 80.0 if len(distinctive) <= 4 else 72.0
                if dist_score < min_dist:
                    continue

            # Se o texto OCR é menor que o nome da marca:
            if len(ocr_compact) < t_len:
                len_ratio = len(ocr_compact) / float(t_len)
                # Para marcas longas e distintivas (>= 8 letras, sem radical genérico, ex: 'quartzolite'),
                # aceita recorte parcial nítido da placa (ex: 'QUARTZO', 'OUARTZOL', 'RTZOLITE')
                if not distinctive and t_len >= 8 and len(ocr_compact) >= 6 and len_ratio >= 0.54:
                    p_score = float(fuzz.partial_ratio(ocr_compact, t_compact))
                    r_full = float(fuzz.ratio(ocr_compact, t_compact))
                    if p_score >= 84.0:
                        score = max(r_full, p_score * (0.84 + 0.16 * len_ratio))
                    else:
                        score = r_full
                else:
                    if len_ratio < 0.72:
                        continue
                    score = float(fuzz.ratio(ocr_compact, t_compact))
            else:
                # Se o texto OCR é maior (ex: placa repetida ou frase), usa janela deslizante do tamanho da marca
                r_win = _best_window_ratio(t_compact, ocr_compact)
                r_tok = max((float(fuzz.ratio(tok, t_compact)) for tok in ocr_tokens), default=0.0)
                win_factor = 0.98 if (not distinctive and t_len >= 8) else 0.96
                score = max(r_win * win_factor, r_tok)

        min_accept = 74.0 if (not distinctive and t_len >= 8) else 76.0
        if score >= min_accept and score > best_score:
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
        discover_all: bool = False,
    ) -> List[Dict[str, Any]]:
        """Executa detecção multi-marca no frame (suporta busca específica ou descoberta aberta de qualquer marca)."""
        if frame_bgr is None or frame_bgr.size == 0 or (not brands and not discover_all):
            return []

        fh, fw = frame_bgr.shape[:2]
        raw_detections: List[Dict[str, Any]] = []

        # 1) OCR Neural (RapidOCR ONNX) + Fuzzy Matching para marcas cadastradas (+ descoberta aberta se ativo)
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

                        matched_known = False
                        for brand in brands:
                            terms = [brand["name"]] + list(brand.get("aliases") or [])
                            sim_score, matched_term = score_text_against_brand(text, terms)
                            if sim_score < 68.0:
                                continue
                            # Confiança combinada: 65% similaridade textual + 35% confiança neural do OCR
                            combined_conf = round(sim_score * 0.65 + (ocr_score * 100.0) * 0.35, 1)
                            if combined_conf >= min_confidence:
                                matched_known = True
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

                        # Modo "Localizar qualquer marca": captura marcas visíveis ainda não cadastradas
                        if discover_all and not matched_known:
                            disc_name = extract_discovered_brand(text, box, fw, fh, ocr_score)
                            if disc_name:
                                disc_conf = round(min(96.0, ocr_score * 100.0), 1)
                                if disc_conf >= min_confidence:
                                    raw_detections.append(
                                        {
                                            "brand_id": discovered_brand_id(disc_name),
                                            "brand_name": disc_name,
                                            "color": discovered_brand_color(disc_name),
                                            "box": box,
                                            "confidence": disc_conf,
                                            "method": "ocr_discovery",
                                            "placement": "marca_descoberta",
                                            "matched_text": f"{text.strip()} (Descoberta)",
                                            "is_discovered": True,
                                        }
                                    )
            except Exception as exc:
                self.logger.log(f"Erro no OCR local do frame: {exc}", "WARNING", "VISION")

        # 2) Matching visual por imagens de referência (se cadastradas)
        if brands:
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
