"""Gerador de Relatório Executivo em PDF (IBOPE Repucom) com Share of Voice e grade dos melhores recortes."""
from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from reportlab.graphics.charts.barcharts import HorizontalBarChart
from reportlab.graphics.shapes import Drawing, Rect, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Image as RLImage
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def _hex_to_rl(hex_color: str, fallback: str = "#06B6D4"):
    try:
        return colors.HexColor(hex_color or fallback)
    except Exception:
        return colors.HexColor(fallback)


def _sharpness_pt(label: str) -> str:
    return {"high": "Nítido", "medium": "Médio", "low": "Borrado"}.get(label or "", "Médio")


def build_executive_pdf(
    video_meta: Dict[str, Any],
    detections: List[Dict[str, Any]],
    engine_mode: str,
    progress: Dict[str, Any],
    user: str,
) -> bytes:
    """Gera PDF executivo completo em memória (bytes) pronto para download."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=1.4 * cm,
        rightMargin=1.4 * cm,
        topMargin=1.3 * cm,
        bottomMargin=1.3 * cm,
        title=f"Relatório Extractor Template - {video_meta.get('name', 'Video')}",
    )

    styles = getSampleStyleSheet()
    st_section = ParagraphStyle(
        "SectionH",
        parent=styles["Heading2"],
        fontSize=12.5,
        textColor=colors.HexColor("#0F172A"),
        spaceBefore=12,
        spaceAfter=6,
    )
    st_small = ParagraphStyle(
        "SmallTxt",
        parent=styles["Normal"],
        fontSize=8.5,
        textColor=colors.HexColor("#475569"),
        leading=11,
    )
    st_caption = ParagraphStyle(
        "CaptionTxt",
        parent=styles["Normal"],
        fontSize=7.8,
        textColor=colors.HexColor("#1E293B"),
        alignment=1,
        leading=10,
    )

    story: List[Any] = []
    now_str = datetime.now().strftime("%d/%m/%Y %H:%M")

    # 1) Cabeçalho corporativo IBOPE Repucom
    header_tbl = Table(
        [
            [
                Paragraph(
                    "<font color='#38BDF8' size='8'><b>GRUPO IBOPE • REPUCOM</b></font><br/>"
                    "<font color='#FFFFFF' size='15'><b>Relatório Executivo — Extração de Marcas</b></font><br/>"
                    f"<font color='#CBD5E1' size='8.5'>Vídeo: {video_meta.get('name', 'N/A')}  |  "
                    f"Resolução: {video_meta.get('width', '?')}×{video_meta.get('height', '?')}  |  "
                    f"Duração: {video_meta.get('duration_formatted', '--:--')}</font>",
                    styles["Normal"],
                ),
                Paragraph(
                    f"<font color='#94A3B8' size='8'>Gerado em:<br/></font>"
                    f"<font color='#FFFFFF' size='9'><b>{now_str}</b></font><br/>"
                    f"<font color='#94A3B8' size='8'>Analista: {user}<br/>Motor: {engine_mode.upper()}</font>",
                    ParagraphStyle("HdrRight", parent=styles["Normal"], alignment=2, leading=11),
                ),
            ]
        ],
        colWidths=[13.2 * cm, 5.0 * cm],
    )
    header_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#0F172A")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 14),
                ("RIGHTPADDING", (0, 0), (-1, -1), 14),
                ("TOPPADDING", (0, 0), (-1, -1), 12),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 12),
                ("LINEBELOW", (0, 0), (-1, -1), 2.5, colors.HexColor("#06B6D4")),
            ]
        )
    )
    story.append(header_tbl)
    story.append(Spacer(1, 0.45 * cm))

    # 2) KPIs Principais
    total_dets = len(detections)
    approved_dets = [d for d in detections if d.get("approved", True)]
    avg_conf = round(sum(float(d.get("confidence", 0)) for d in detections) / max(1, total_dets), 1) if total_dets else 0.0
    by_brand: Dict[str, List[Dict[str, Any]]] = {}
    for d in detections:
        by_brand.setdefault(d["brand_name"], []).append(d)

    kpi_tbl = Table(
        [
            [
                Paragraph(f"<font size='8' color='#64748B'>APARIÇÕES LOC.</font><br/><font size='16' color='#0F172A'><b>{total_dets}</b></font>", st_caption),
                Paragraph(f"<font size='8' color='#64748B'>APROVADAS</font><br/><font size='16' color='#059669'><b>{len(approved_dets)}</b></font>", st_caption),
                Paragraph(f"<font size='8' color='#64748B'>MARCAS ENCONTRADAS</font><br/><font size='16' color='#0284C7'><b>{len(by_brand)}</b></font>", st_caption),
                Paragraph(f"<font size='8' color='#64748B'>CONFIABILIDADE MÉDIA</font><br/><font size='16' color='#0F172A'><b>{avg_conf}%</b></font>", st_caption),
                Paragraph(f"<font size='8' color='#64748B'>FRAMES ANALISADOS</font><br/><font size='16' color='#0F172A'><b>{progress.get('frames_analyzed', 0)}</b></font>", st_caption),
            ]
        ],
        colWidths=[3.64 * cm] * 5,
    )
    kpi_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
                ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#CBD5E1")),
                ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E2E8F0")),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.append(kpi_tbl)

    # 3) Gráfico Share of Voice + Tabela Consolidada por Marca
    if by_brand:
        story.append(Paragraph("Distribuição de Aparições por Marca (Share of Voice)", st_section))
        sorted_brands = sorted(by_brand.items(), key=lambda kv: len(kv[1]), reverse=True)

        # Gráfico de barras horizontais
        chart_h = max(105, min(220, 32 * len(sorted_brands) + 35))
        drawing = Drawing(18.2 * cm, chart_h)
        drawing.add(Rect(0, 0, 18.2 * cm, chart_h, fillColor=colors.HexColor("#F8FAFC"), strokeColor=colors.HexColor("#E2E8F0")))

        chart = HorizontalBarChart()
        chart.x = 3.8 * cm
        chart.y = 18
        chart.width = 13.4 * cm
        chart.height = chart_h - 32
        chart.data = [[len(items) for _, items in sorted_brands]]
        chart.categoryAxis.categoryNames = [name[:20] for name, _ in sorted_brands]
        chart.categoryAxis.labels.fontSize = 8.5
        chart.valueAxis.valueMin = 0
        chart.valueAxis.valueMax = max(1, max(len(items) for _, items in sorted_brands) + 1)
        chart.valueAxis.valueStep = max(1, int(chart.valueAxis.valueMax // 5) or 1)
        chart.bars[0].fillColor = colors.HexColor("#0284C7")
        for idx, (_, items) in enumerate(sorted_brands):
            col = _hex_to_rl(items[0].get("color", "#06B6D4"))
            chart.bars[(0, idx)].fillColor = col
        drawing.add(chart)
        story.append(drawing)
        story.append(Spacer(1, 0.3 * cm))

        # Tabela resumo por marca
        tbl_rows = [["Marca", "Aparições", "Share (%)", "Confiança Média", "Melhor Conf.", "1ª Aparição", "Última Aparição"]]
        for name, items in sorted_brands:
            cnt = len(items)
            share = round((cnt / float(max(1, total_dets))) * 100.0, 1)
            c_avg = round(sum(float(x.get("confidence", 0)) for x in items) / cnt, 1)
            c_max = round(max(float(x.get("confidence", 0)) for x in items), 1)
            ordered = sorted(items, key=lambda x: float(x.get("timestamp_sec", 0)))
            tbl_rows.append(
                [
                    name,
                    str(cnt),
                    f"{share}%",
                    f"{c_avg}%",
                    f"{c_max}%",
                    ordered[0].get("timestamp_formatted", "--:--"),
                    ordered[-1].get("timestamp_formatted", "--:--"),
                ]
            )

        summary_tbl = Table(tbl_rows, colWidths=[4.2 * cm, 2.0 * cm, 2.1 * cm, 2.7 * cm, 2.4 * cm, 2.4 * cm, 2.4 * cm])
        summary_tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E293B")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, -1), 8.2),
                    ("ALIGN", (1, 0), (-1, -1), "CENTER"),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
                    ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        story.append(summary_tbl)

    # 4) Grade Visual dos Melhores Recortes (Evidências)
    ranked = sorted(
        approved_dets or detections,
        key=lambda d: (float(d.get("confidence", 0)) * 0.75 + min(100.0, float(d.get("sharpness", 0)) / 2.5) * 0.25),
        reverse=True,
    )[:12]

    if ranked:
        story.append(Paragraph("Melhores Evidências & Recortes Localizados", st_section))
        grid_rows: List[List[Any]] = []
        current_row: List[Any] = []
        for det in ranked:
            thumb_p = Path(det.get("thumb_file", ""))
            cell_parts: List[Any] = []
            if thumb_p.exists():
                try:
                    img = RLImage(str(thumb_p))
                    # Ajusta mantendo proporção dentro de 4.0 x 2.3 cm
                    max_w, max_h = 4.0 * cm, 2.3 * cm
                    ratio = min(max_w / max(1, img.imageWidth), max_h / max(1, img.imageHeight))
                    img.drawWidth = img.imageWidth * ratio
                    img.drawHeight = img.imageHeight * ratio
                    cell_parts.append(img)
                except Exception:
                    pass
            cell_parts.append(Spacer(1, 0.1 * cm))
            cell_parts.append(
                Paragraph(
                    f"<b>{det.get('brand_name', '')}</b> • {det.get('confidence', 0)}%<br/>"
                    f"{det.get('timestamp_formatted', '--:--')} • {_sharpness_pt(det.get('sharpness_label', ''))}",
                    st_caption,
                )
            )
            current_row.append(cell_parts)
            if len(current_row) == 4:
                grid_rows.append(current_row)
                current_row = []
        if current_row:
            while len(current_row) < 4:
                current_row.append("")
            grid_rows.append(current_row)

        ev_tbl = Table(grid_rows, colWidths=[4.55 * cm] * 4)
        ev_tbl.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                    ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E2E8F0")),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FFFFFF")),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ]
            )
        )
        story.append(ev_tbl)

    story.append(Spacer(1, 0.4 * cm))
    story.append(
        Paragraph(
            "Documento gerado automaticamente pelo Extractor Template — IBOPE Repucom. "
            "Os recortes aprovados e rótulos YOLO ficam armazenados na pasta templates\\ da estação.",
            st_small,
        )
    )

    doc.build(story)
    return buf.getvalue()
