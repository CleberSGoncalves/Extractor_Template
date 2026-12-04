"""Teste E2E em navegador Chromium real (Playwright) validando toda a UI e zero erros de console."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import cv2
import numpy as np
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent


def _find_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_video(path: Path) -> None:
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(path), fourcc, 10, (640, 360))
    for i in range(30):
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        frame[:, :] = (32, 105, 38)
        cv2.rectangle(frame, (0, 0), (640, 120), (18, 22, 32), -1)
        if i < 15:
            cv2.rectangle(frame, (70, 32), (570, 102), (255, 255, 255), -1)
            cv2.putText(frame, "HAVAIANAS", (120, 86), cv2.FONT_HERSHEY_SIMPLEX, 2.0, (20, 25, 210), 5, cv2.LINE_AA)
        else:
            cv2.rectangle(frame, (45, 32), (295, 102), (0, 115, 255), -1)
            cv2.putText(frame, "ITAU", (95, 86), cv2.FONT_HERSHEY_SIMPLEX, 1.9, (255, 255, 255), 5, cv2.LINE_AA)
            cv2.rectangle(frame, (325, 32), (605, 102), (255, 255, 255), -1)
            cv2.putText(frame, "HAVAIANAS", (340, 82), cv2.FONT_HERSHEY_SIMPLEX, 1.25, (20, 25, 210), 4, cv2.LINE_AA)
        cv2.circle(frame, (80 + i * 16, 250), 16, (255, 255, 255), -1)
        writer.write(frame)
    writer.release()


def run_e2e(screenshot_dir: Path | None = None) -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="et_e2e_"))
    srv_folder = tmp_dir / "servidor_repucom"
    srv_folder.mkdir()
    _make_video(srv_folder / "jogo_brasileirao_teste.mp4")

    port = _find_port()
    venv_py = ROOT / ".venv" / "Scripts" / "python.exe"
    py_exe = str(venv_py if venv_py.exists() else Path(sys.executable))

    # Inicia servidor isolado usando base_dir temporário para não poluir dados reais do usuário
    runner_code = (
        f"import sys; sys.path.insert(0, r'{ROOT}'); "
        f"from pathlib import Path; import uvicorn; from app.api.server import create_app; "
        f"app = create_app(base_dir=Path(r'{tmp_dir}')); "
        f"uvicorn.run(app, host='127.0.0.1', port={port}, log_level='error')"
    )
    proc = subprocess.Popen([py_exe, "-c", runner_code], cwd=str(ROOT))

    # Aguarda servidor subir
    url = f"http://127.0.0.1:{port}"
    ready = False
    for _ in range(120):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                ready = True
                break
        except OSError:
            time.sleep(0.25)
    assert ready, "Servidor de teste E2E não iniciou."

    console_errors: list[str] = []
    page_errors: list[str] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            # 1) Tela de Login
            page.goto(url, wait_until="networkidle")
            page.wait_for_selector("#login-form")
            if screenshot_dir:
                page.screenshot(path=str(screenshot_dir / "01_login.png"))

            page.fill("#login-username", "admin")
            page.fill("#login-password", "Ibope@2026")
            page.click("#login-submit-btn")
            page.wait_for_selector("#app-shell:not(.hidden)", timeout=10000)

            # Botão servidor e Gemini devem começar bloqueados; botão de versão/update no topo direito deve estar visível!
            assert page.is_disabled("#btn-load-server"), "Botão servidor deveria iniciar bloqueado!"
            assert page.is_disabled("#eng-gemini"), "Gemini deveria iniciar bloqueado!"
            assert page.is_visible("#topbar-update-pill"), "Botão de atualização/versão no topo direito deve estar visível!"
            assert "v1." in (page.text_content("#topbar-ver-text") or ""), "Número da versão deve aparecer no topo direito!"

            # Validação rigorosa anti-corte da topbar em resoluções menores (DPI 125% / 150% Windows)
            for vw, vh in [(1280, 720), (1120, 700)]:
                page.set_viewport_size({"width": vw, "height": vh})
                page.wait_for_timeout(150)
                bounds = page.evaluate(
                    """() => {
                        const rSair = document.querySelector('#logout-btn').getBoundingClientRect();
                        const rUpd = document.querySelector('#topbar-update-pill').getBoundingClientRect();
                        const rUser = document.querySelector('#user-display-name').getBoundingClientRect();
                        return { sairRight: rSair.right, updRight: rUpd.right, userRight: rUser.right, vw: window.innerWidth };
                    }"""
                )
                assert bounds["sairRight"] <= bounds["vw"], f"Botão Sair cortado em {vw}px: {bounds}"
                assert bounds["updRight"] <= bounds["vw"], f"Botão Atualizar cortado em {vw}px: {bounds}"
                assert bounds["userRight"] <= bounds["vw"], f"Nome do usuário cortado em {vw}px: {bounds}"
                if screenshot_dir and vw == 1120:
                    page.screenshot(path=str(screenshot_dir / "00_topbar_1120px.png"))
            page.set_viewport_size({"width": 1440, "height": 900})

            # 2) Aba Cadastro de Marcas: cadastra Havaianas e Itaú
            page.click('.nav-tab[data-tab="brands"]')
            page.wait_for_selector("#brand-name-input")
            page.fill("#brand-name-input", "Havaianas")
            page.click('#brand-create-form button[type="submit"]')
            page.wait_for_timeout(400)

            page.fill("#brand-name-input", "Itaú")
            page.fill("#brand-aliases-input", "Itau")
            page.click('#brand-create-form button[type="submit"]')
            page.wait_for_selector("text=Havaianas")
            page.wait_for_selector("text=Itaú")

            # 3) Aba Configurações: testa permissão real do servidor
            page.click('.nav-tab[data-tab="settings"]')
            page.wait_for_selector("#cfg-server-path")
            page.fill("#cfg-server-path", str(srv_folder))
            page.click("#btn-test-server")
            page.wait_for_selector("#server-test-result.success", timeout=10000)
            if screenshot_dir:
                page.screenshot(path=str(screenshot_dir / "02_settings_server_ok.png"))

            # 4) Volta para Processamento de Vídeo -> botão Carregar do Servidor agora liberado!
            page.click('.nav-tab[data-tab="process"]')
            assert not page.is_disabled("#btn-load-server"), "Botão Carregar do Servidor deveria estar habilitado!"

            # Abre Navegador do Servidor e carrega o vídeo
            page.click("#btn-load-server")
            page.wait_for_selector("text=jogo_brasileirao_teste.mp4", timeout=8000)
            page.click("text=jogo_brasileirao_teste.mp4")
            page.wait_for_selector("#modal-server-browser.hidden", state="attached", timeout=8000)
            page.wait_for_selector("text=jogo_brasileirao_teste.mp4")

            # Testa chave "Localizar qualquer marca" (ON -> exibe banner e libera varredura; OFF -> volta ao seletor)
            page.locator("label.discover-toggle").click()
            page.wait_for_selector("#discover-all-banner:not(.hidden)", timeout=3000)
            assert "Todas" in (page.text_content("#selected-brands-count-badge") or "")
            page.locator("label.discover-toggle").click()
            page.wait_for_selector("#manual-brand-picker-wrap:not(.hidden)", timeout=3000)

            # Testa Modal Catálogo Dual-List (Drag & Drop escalável para centenas de marcas)
            page.click("#btn-open-brand-picker")
            page.wait_for_selector("#modal-brand-picker:not(.hidden)", timeout=4000)
            page.click("#bp-add-filtered")
            assert int(page.text_content("#bp-sel-count") or "0") >= 2
            if screenshot_dir:
                page.screenshot(path=str(screenshot_dir / "02b_brand_picker_modal.png"))
            page.click("#btn-bp-done")
            page.wait_for_selector("#modal-brand-picker.hidden", state="attached", timeout=4000)

            # Inicia varredura com as marcas escolhidas pelo catálogo
            page.click("#btn-start-scan")

            # Aguarda conclusão da varredura em tempo real
            page.wait_for_selector("#scan-state-badge.completed", timeout=45000)
            det_count = int(page.text_content("#detections-count-badge") or "0")
            assert det_count >= 2, f"Esperava >=2 detecções na UI, obteve {det_count}"
            assert page.locator("#live-strip-wrap .strip-chip").count() >= 2, "Esteira Ao Vivo (Live Strip) não populou!"
            assert page.locator("#timeline-heatmap .hm-cell").count() == 60, "Mapa de Calor da timeline não renderizou!"
            assert page.locator(".det-card .sharp-badge").count() >= 2, "Selo de nitidez ausente nos cards!"
            assert not page.is_disabled("#btn-report-pdf"), "Botão Relatório PDF deveria estar habilitado!"

            # Teste de stress anti-overflow horizontal: duplica 20 chips na Live Strip e garante zero expansão!
            overflow_chk = page.evaluate(
                """() => {
                    const track = document.querySelector('#live-strip-track');
                    const sample = track.firstElementChild;
                    if (sample) {
                        for (let i = 0; i < 18; i++) track.appendChild(sample.cloneNode(true));
                    }
                    const detCol = document.querySelector('.detections-column').getBoundingClientRect();
                    const mainEl = document.querySelector('.main-content');
                    return {
                        docScrollW: document.documentElement.scrollWidth,
                        mainScrollW: mainEl.scrollWidth,
                        mainClientW: mainEl.clientWidth,
                        detRight: detCol.right,
                        vw: window.innerWidth
                    };
                }"""
            )
            assert overflow_chk["docScrollW"] <= overflow_chk["vw"], f"Página cresceu horizontalmente: {overflow_chk}"
            assert overflow_chk["detRight"] <= overflow_chk["vw"], f"Coluna direita foi empurrada para fora: {overflow_chk}"
            if screenshot_dir:
                page.screenshot(path=str(screenshot_dir / "03_process_completed.png"))

            # Abre Inspetor de Frame na 1ª detecção e testa navegação + atalhos de teclado (ArrowRight, A, Enter)
            page.locator(".det-open-btn").first.click()
            page.wait_for_selector("#modal-frame-inspector:not(.hidden)")
            page.wait_for_timeout(300)
            assert page.is_visible("#insp-sharp .sharp-badge")
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(200)
            assert "2 /" in (page.text_content("#insp-counter") or "")
            page.keyboard.press("a")
            if screenshot_dir:
                page.screenshot(path=str(screenshot_dir / "04_frame_inspector.png"))
            page.click('#modal-frame-inspector .modal-close')

            # Testa botão Relatório PDF -> deve salvar em disco e abrir Modal de Confirmação com caminho completo + ações
            page.click("#btn-report-pdf")
            page.wait_for_selector("#modal-export-ready:not(.hidden)", timeout=12000)
            exp_path = page.input_value("#m-exp-path")
            assert exp_path.lower().endswith(".pdf"), f"Caminho PDF inesperado no modal: {exp_path}"
            assert Path(exp_path).exists(), f"Arquivo PDF não existe no disco: {exp_path}"
            assert page.is_visible("#btn-m-exp-open")
            assert page.is_visible("#btn-m-exp-reveal")
            assert page.is_visible("#btn-m-exp-save-as")
            assert page.is_visible("#btn-m-exp-copy")
            if screenshot_dir:
                page.screenshot(path=str(screenshot_dir / "03b_pdf_export_modal.png"))
            page.click('#modal-export-ready .modal-close')
            page.wait_for_selector("#modal-export-ready.hidden", state="attached", timeout=5000)

            # Testa abertura do modal Fila em Lote
            page.click("#btn-open-queue")
            page.wait_for_selector("#modal-batch-queue:not(.hidden)")
            page.click('#modal-batch-queue .modal-close')

            # Marca YOLO e clica em Gerar Templates
            page.check("#chk-export-yolo")
            page.click("#btn-generate-templates")
            page.wait_for_timeout(1200)

            # 5) Aba Consulta de Templates -> valida galeria (.jpg) + sub-aba Histórico & Gasto Gemini
            page.click('.nav-tab[data-tab="templates"]')
            page.wait_for_selector(".batch-row", timeout=8000)
            page.wait_for_selector(".tpl-card img", timeout=8000)
            img_ok = page.evaluate(
                "() => Array.from(document.querySelectorAll('.tpl-card img')).every(i => i.complete && i.naturalWidth > 0)"
            )
            assert img_ok, "Imagens dos templates não renderizaram corretamente!"
            tpl_srcs = page.eval_on_selector_all(".tpl-card img", "els => els.map(e => e.getAttribute('src') || '')")
            assert any(".jpg" in s.lower() for s in tpl_srcs), f"Esperava templates .jpg na galeria: {tpl_srcs}"
            if screenshot_dir:
                page.screenshot(path=str(screenshot_dir / "05_templates_gallery.png"))

            page.click("#subtab-tpl-history")
            page.wait_for_selector("#tpl-subview-history:not(.hidden)", timeout=5000)
            page.wait_for_timeout(400)
            assert int(page.text_content("#kpi-jobs") or "0") >= 1
            if screenshot_dir:
                page.screenshot(path=str(screenshot_dir / "05b_history_dashboard.png"))

            # 6) Aba Logs -> confirma eventos registrados
            page.click('.nav-tab[data-tab="logs"]')
            page.wait_for_selector(".log-line", timeout=5000)
            log_lines = page.locator(".log-line").count()
            assert log_lines >= 5, f"Poucos logs exibidos: {log_lines}"

            # 7) Aba Como Funciona -> valida infográfico visual completo (incluindo saída Templates/YOLO/JSON e Aceleração)
            page.click('.nav-tab[data-tab="guide"]')
            page.wait_for_selector("#tab-guide.active .infographic-pipeline", timeout=5000)
            assert page.locator("#tab-guide .pipe-step").count() == 5
            assert page.locator("#tab-guide .engine-guide-card").count() == 3
            assert page.locator("#tab-guide svg.method-svg").is_visible()
            assert page.locator("#tab-guide .output-folder-infographic").is_visible()
            assert page.locator("#tab-guide .yolo-tokens .y-tok").count() == 5
            assert page.locator("#tab-guide .speed-methods-infographic .speed-method-card").count() == 5
            if screenshot_dir:
                page.screenshot(path=str(screenshot_dir / "06_como_funciona_top.png"))
                page.evaluate("document.querySelector('.main-content').scrollTop = 1950")
                page.wait_for_timeout(250)
                page.screenshot(path=str(screenshot_dir / "07_como_funciona_bottom.png"))

            browser.close()

        assert not page_errors, f"Erros JS não tratados na página: {page_errors}"
        assert not console_errors, f"Erros no console do navegador: {console_errors}"
        print(f"[E2E OK] Fluxo completo validado! Detecções={det_count}, Logs={log_lines}, ConsoleErrors=0")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    shot_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if shot_dir:
        shot_dir.mkdir(parents=True, exist_ok=True)
    run_e2e(screenshot_dir=shot_dir)
