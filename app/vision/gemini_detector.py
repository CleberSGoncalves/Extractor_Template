"""Integração Google Gemini Vision: validação de chave, estimativa de custo e detecção multi-marca."""
from __future__ import annotations

import json
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import httpx
import numpy as np

from app.core.config_manager import ConfigManager
from app.core.log_manager import LogManager
from app.vision.video_pipeline import clamp_box


GEMINI_ADVANTAGES = [
    "Reconhece logotipos puramente gráficos/simbólicos mesmo sem texto escrito (ex: Nike, Adidas, bancos, montadoras).",
    "Altíssima precisão em placas de LED piscando, ângulos inclinados, desfoque de movimento e vídeos proxy (240p/360p).",
    "Detecta múltiplas marcas simultaneamente no mesmo frame retornando coordenadas espaciais exatas (bounding box) e confiabilidade calibrada.",
    "Classifica automaticamente o tipo de exposição esportiva (camisa, placa de estádio, backdrop, GC/banner de TV).",
    "Reduz drasticamente falsos positivos ao compreender o contexto visual de transmissões esportivas.",
]


class GeminiBrandDetector:
    """Motor multimodal Google Gemini (google-genai SDK) com suporte corporativo SSL."""

    def __init__(self, config: ConfigManager, logger: LogManager):
        self.config = config
        self.logger = logger

    def _build_client(self, api_key: str):
        from google import genai
        from google.genai import types

        http_client = httpx.Client(verify=False, http2=False, timeout=45.0)
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(httpx_client=http_client),
        )

    def test_api_key(self, api_key_override: Optional[str] = None, model_override: Optional[str] = None) -> Dict[str, Any]:
        """Valida a chave do Gemini com uma chamada real ultra-leve."""
        gem_cfg = self.config.get_settings().get("gemini", {})
        api_key = (api_key_override or "").strip()
        if not api_key or api_key.startswith("•"):
            api_key = self.config.get_gemini_api_key()
        model = (model_override or gem_cfg.get("model") or "gemini-2.5-flash").strip()

        if not api_key:
            self.config.set_gemini_validation(False, "")
            return {"ok": False, "message": "Informe uma API Key do Google Gemini antes de testar."}

        try:
            client = self._build_client(api_key)
            resp = client.models.generate_content(
                model=model,
                contents="Responda apenas com a palavra OK.",
            )
            txt = (getattr(resp, "text", "") or "").strip()
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            # Persiste a chave testada se foi informada nova
            if api_key_override and not api_key_override.startswith("•"):
                self.config.update_settings({"gemini": {"api_key": api_key, "model": model}})
            self.config.set_gemini_validation(True, now_str)
            self.logger.log(
                f"Chave API Gemini validada com sucesso ({model}). Recurso de IA habilitado.",
                "SUCCESS",
                "AI",
            )
            return {
                "ok": True,
                "model": model,
                "validated_at": now_str,
                "response_preview": txt[:40],
                "message": f"Chave Gemini válida ({model})! Extração via IA habilitada na Tela Principal.",
            }
        except Exception as exc:
            self.config.set_gemini_validation(False, "")
            err_msg = str(exc)
            if "API_KEY_INVALID" in err_msg or "400" in err_msg or "401" in err_msg:
                friendly = "Chave API do Google Gemini inválida ou revogada."
            elif "429" in err_msg or "RESOURCE_EXHAUSTED" in err_msg:
                friendly = "Chave reconhecida, mas sem cota disponível no momento (HTTP 429)."
            else:
                friendly = f"Erro ao validar chave Gemini: {err_msg[:220]}"
            self.logger.log(friendly, "ERROR", "AI")
            return {"ok": False, "message": friendly}

    def estimate_cost(
        self,
        duration_sec: float,
        brands_count: int,
        engine_mode: str = "gemini",
        sample_fps: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Calcula estimativa transparente de frames, tokens e custo USD/BRL antes da execução."""
        settings = self.config.get_settings()
        proc = settings.get("processing", {})
        gem = settings.get("gemini", {})

        fps = float(sample_fps if sample_fps is not None else proc.get("sample_fps", 1.0))
        fps = max(0.1, min(5.0, fps))
        max_frames = int(gem.get("max_frames_per_run", 180))
        batch_size = max(1, int(gem.get("batch_size", 4)))

        raw_samples = max(1, int(math.ceil(max(1.0, duration_sec) * fps)))
        # Deduplicação/cenas reduz em média ~35% dos frames redundantes
        after_dedup = max(1, int(math.ceil(raw_samples * 0.65)))
        if engine_mode == "hybrid":
            # No híbrido, apenas ~22% dos keyframes candidatos vão ao Gemini para validação/refino
            frames_to_ai = min(max_frames, max(1, int(math.ceil(after_dedup * 0.22))))
        else:
            frames_to_ai = min(max_frames, after_dedup)

        api_calls = max(1, int(math.ceil(frames_to_ai / float(batch_size))))
        # Gemini 2.5 Flash consome ~258 tokens por imagem (768px) + ~320 tokens de prompt por chamada
        tokens_per_image = 258
        prompt_tokens_per_call = 320 + brands_count * 18
        output_tokens_per_call = 110 + batch_size * 55

        est_input_tokens = frames_to_ai * tokens_per_image + api_calls * prompt_tokens_per_call
        est_output_tokens = api_calls * output_tokens_per_call

        price_in = float(gem.get("price_input_per_1m_usd", 0.30))
        price_out = float(gem.get("price_output_per_1m_usd", 2.50))
        usd_to_brl = float(gem.get("usd_to_brl", 5.80))

        cost_usd = (est_input_tokens / 1_000_000.0) * price_in + (est_output_tokens / 1_000_000.0) * price_out
        cost_brl = cost_usd * usd_to_brl

        return {
            "engine_mode": engine_mode,
            "model": gem.get("model", "gemini-2.5-flash"),
            "duration_sec": round(duration_sec, 1),
            "sample_fps": fps,
            "estimated_frames_sent": frames_to_ai,
            "max_frames_cap": max_frames,
            "estimated_api_calls": api_calls,
            "estimated_input_tokens": est_input_tokens,
            "estimated_output_tokens": est_output_tokens,
            "estimated_cost_usd": round(cost_usd, 5),
            "estimated_cost_brl": round(cost_brl, 4),
            "usd_to_brl": usd_to_brl,
            "advantages": list(GEMINI_ADVANTAGES),
            "note": (
                "Modo Híbrido: o motor local filtra o vídeo gratuitamente e envia ao Gemini apenas frames candidatos/incertos (~80% mais econômico)."
                if engine_mode == "hybrid"
                else "Modo Gemini Vision: envia keyframes diretamente ao modelo multimodal para máxima cobertura, inclusive logos sem texto."
            ),
        }

    def detect_frames_batch(
        self,
        frames_payload: List[Tuple[int, float, np.ndarray]],
        brands: List[Dict[str, Any]],
        min_confidence: float = 55.0,
        discover_all: bool = False,
    ) -> Tuple[Dict[int, List[Dict[str, Any]]], Dict[str, int]]:
        """
        Analisa um lote de frames [(frame_idx, timestamp_sec, frame_bgr), ...] buscando marcas selecionadas
        ou todas as marcas visíveis (quando discover_all=True).
        Retorna (mapa frame_idx -> lista de detecções, {"tokens_in": ..., "tokens_out": ...}).
        """
        api_key = self.config.get_gemini_api_key()
        if not api_key or not frames_payload or (not brands and not discover_all):
            return {}, {"tokens_in": 0, "tokens_out": 0}

        from google.genai import types
        from app.vision.local_detector import discovered_brand_color, discovered_brand_id

        model = self.config.get_settings().get("gemini", {}).get("model", "gemini-2.5-flash")
        client = self._build_client(api_key)

        brand_lookup = {b["name"].lower(): b for b in brands}
        alias_lookup = {}
        brand_desc_lines = []
        for b in brands:
            aliases = b.get("aliases") or []
            for a in aliases:
                alias_lookup[a.lower()] = b
            alias_txt = f" (variações: {', '.join(aliases)})" if aliases else ""
            brand_desc_lines.append(f"- {b['name']}{alias_txt}")

        if discover_all:
            known_hint = (
                "Se a marca corresponder a alguma das marcas já cadastradas abaixo, use exatamente o nome dela:\n"
                + "\n".join(brand_desc_lines)
                + "\nCaso contrário, informe o nome comercial limpo e oficial da marca visível (ex: '1xBet', 'Superbet', 'Adidas', 'Umbro', 'Assaí', 'Quartzolite').\n\n"
                if brand_desc_lines
                else ""
            )
            prompt = (
                "Você é um especialista sênior em visão computacional esportiva da IBOPE Repucom.\n"
                "Analise cada imagem enviada na ordem (frame_slot 0, 1, 2, ...) e localize TODAS as marcas comerciais, patrocinadores e logotipos visíveis (modo descoberta aberta).\n"
                + known_hint
                + "Procure marcas em camisas, placas de LED de estádio, backdrops de entrevista, patrocínios de campo, banners/GC de TV e overlays.\n"
                "IGNORE nomes de clubes/times, placares, relógios, datas e cabeçalhos técnicos de transmissão.\n"
                "REGRAS ESTRITAS:\n"
                "1. Retorne APENAS JSON válido no formato:\n"
                '{"detections": [{"frame_slot": 0, "brand": "NomeDaMarca", "box_2d": [ymin, xmin, ymax, xmax], "confidence": 92, "placement": "placa_estadio|camisa|backdrop|gc_tv|campo|outro"}]}\n'
                "2. As coordenadas box_2d DEVEM estar normalizadas inteiras entre 0 e 1000 ([ymin, xmin, ymax, xmax]) ajustadas firmemente ao logotipo/marca.\n"
                "3. Só inclua detecções reais com confiança >= "
                + str(int(min_confidence))
                + '. Se nenhuma marca comercial aparecer, retorne {"detections": []}.'
            )
        else:
            prompt = (
                "Você é um especialista sênior em visão computacional esportiva da IBOPE Repucom.\n"
                "Analise cada imagem enviada na ordem (frame_slot 0, 1, 2, ...) e localize TODAS as aparições das seguintes marcas:\n"
                + "\n".join(brand_desc_lines)
                + "\n\n"
                "Procure marcas em camisas, placas de LED de estádio, backdrops de entrevista, patrocínios de campo, banners/GC de TV e overlays.\n"
                "REGRAS ESTRITAS:\n"
                "1. Retorne APENAS JSON válido no formato:\n"
                '{"detections": [{"frame_slot": 0, "brand": "NomeExatoDaLista", "box_2d": [ymin, xmin, ymax, xmax], "confidence": 92, "placement": "placa_estadio|camisa|backdrop|gc_tv|campo|outro"}]}\n'
                "2. As coordenadas box_2d DEVEM estar normalizadas inteiras entre 0 e 1000 ([ymin, xmin, ymax, xmax]) ajustadas firmemente ao logotipo/marca.\n"
                "3. Só inclua detecções reais com confiança >= "
                + str(int(min_confidence))
                + '. Se nenhuma marca da lista aparecer, retorne {"detections": []}.\n'
                "4. Use exatamente o nome principal da marca conforme listado acima."
            )

        contents: List[Any] = [prompt]
        frame_dims: List[Tuple[int, int]] = []
        for slot, (_, _, frame_bgr) in enumerate(frames_payload):
            fh, fw = frame_bgr.shape[:2]
            frame_dims.append((fw, fh))
            # Redimensiona para no máximo 1024px mantendo proporção para economizar banda/tokens sem perder precisão
            send_img = frame_bgr
            if max(fw, fh) > 1024:
                scale = 1024.0 / float(max(fw, fh))
                send_img = cv2.resize(
                    frame_bgr, (int(fw * scale), int(fh * scale)), interpolation=cv2.INTER_AREA
                )
            ok, jpg = cv2.imencode(".jpg", send_img, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
            if not ok:
                continue
            contents.append(f"frame_slot={slot}")
            contents.append(types.Part.from_bytes(data=jpg.tobytes(), mime_type="image/jpeg"))

        response = client.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(
                temperature=0.1,
                response_mime_type="application/json",
            ),
        )

        usage = getattr(response, "usage_metadata", None)
        tokens_in = int(getattr(usage, "prompt_token_count", 0) or 0)
        tokens_out = int(getattr(usage, "candidates_token_count", 0) or 0)

        raw_text = (getattr(response, "text", "") or "").strip()
        parsed = self._safe_parse_json(raw_text)
        out_map: Dict[int, List[Dict[str, Any]]] = {}

        for det in parsed.get("detections", []) if isinstance(parsed, dict) else []:
            try:
                slot = int(det.get("frame_slot", 0))
                if slot < 0 or slot >= len(frames_payload):
                    continue
                b_raw = str(det.get("brand", "")).strip()
                brand_obj = brand_lookup.get(b_raw.lower()) or alias_lookup.get(b_raw.lower())
                is_disc = False
                if not brand_obj:
                    # Fallback por substring exata
                    for k, candidate in brand_lookup.items():
                        if k in b_raw.lower() or b_raw.lower() in k:
                            brand_obj = candidate
                            break
                if not brand_obj:
                    if discover_all and len(b_raw) >= 2:
                        is_disc = True
                        brand_obj = {
                            "id": discovered_brand_id(b_raw),
                            "name": b_raw[:40],
                            "color": discovered_brand_color(b_raw),
                        }
                    else:
                        continue

                conf = float(det.get("confidence", 0))
                if conf <= 1.0:
                    conf *= 100.0
                if conf < min_confidence:
                    continue

                box_2d = det.get("box_2d")
                if not isinstance(box_2d, (list, tuple)) or len(box_2d) != 4:
                    continue
                ymin, xmin, ymax, xmax = [float(v) for v in box_2d]
                fw, fh = frame_dims[slot]
                x1 = int(round((xmin / 1000.0) * fw))
                y1 = int(round((ymin / 1000.0) * fh))
                x2 = int(round((xmax / 1000.0) * fw))
                y2 = int(round((ymax / 1000.0) * fh))
                if (x2 - x1) < 8 or (y2 - y1) < 8:
                    continue

                frame_idx = frames_payload[slot][0]
                out_map.setdefault(frame_idx, []).append(
                    {
                        "brand_id": brand_obj["id"],
                        "brand_name": brand_obj["name"],
                        "color": brand_obj.get("color", "#06B6D4"),
                        "box": clamp_box((x1, y1, x2, y2), fw, fh),
                        "confidence": round(min(99.9, conf), 1),
                        "method": "gemini_discovery" if is_disc else "gemini_vision",
                        "placement": str(det.get("placement") or "esporte"),
                        "matched_text": f"Gemini {model} (Descoberta)" if is_disc else f"Gemini {model}",
                        "is_discovered": is_disc,
                    }
                )
            except Exception:
                continue

        return out_map, {"tokens_in": tokens_in, "tokens_out": tokens_out}

    @staticmethod
    def _safe_parse_json(raw: str) -> Dict[str, Any]:
        if not raw:
            return {"detections": []}
        try:
            return json.loads(raw)
        except Exception:
            m = re.search(r"\{.*\}", raw, flags=re.S)
            if m:
                try:
                    return json.loads(m.group(0))
                except Exception:
                    pass
        return {"detections": []}
