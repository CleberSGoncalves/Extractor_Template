/* Extractor Template — Frontend Desktop Controller (IBOPE Repucom) */
(() => {
  const STATE = {
    token: localStorage.getItem("et_token") || "",
    user: null,
    geminiReady: false,
    serverVerified: false,
    serverVerifiedPath: "",
    brands: [],
    selectedBrandIds: new Set(),
    discoverAllBrands: false,
    loadedVideo: null, // {name, path, width, height, fps, duration_sec, ...}
    loadedSourceType: "local",
    selectedEngine: "local",
    scanState: "idle",
    detections: [],
    ws: null,
    batches: [],
    activeBatchFolder: "",
    activeTemplateItem: null,
    inspectorDet: null,
    inspectorImg: null,
    inspectorDragBox: null,
    serverSubpath: "",
    viewMode: "player", // player | live
    soundEnabled: localStorage.getItem("et_sound") !== "0",
    lastSoundAt: 0,
    queueSnapshot: { running: false, total: 0, items: [] },
    lastExport: null,
  };

  // ==================== WEB AUDIO API (ALERTA SONORO SUTIL SEM ARQUIVOS EXTERNOS) ====================
  let _audioCtx = null;
  function playTone(freq, durationMs, type = "sine", gainVal = 0.045) {
    if (!STATE.soundEnabled) return;
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      if (!_audioCtx) _audioCtx = new AC();
      if (_audioCtx.state === "suspended") _audioCtx.resume();
      const osc = _audioCtx.createOscillator();
      const gain = _audioCtx.createGain();
      osc.type = type;
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(gainVal, _audioCtx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.0001, _audioCtx.currentTime + durationMs / 1000);
      osc.connect(gain);
      gain.connect(_audioCtx.destination);
      osc.start();
      osc.stop(_audioCtx.currentTime + durationMs / 1000);
    } catch (_) {}
  }

  function playDetectionSound() {
    const now = Date.now();
    if (now - STATE.lastSoundAt < 1400) return;
    STATE.lastSoundAt = now;
    playTone(880, 95, "sine", 0.04);
    setTimeout(() => playTone(1174, 110, "sine", 0.035), 75);
  }

  function playCompleteSound() {
    playTone(587, 130, "triangle", 0.05);
    setTimeout(() => playTone(784, 140, "triangle", 0.05), 110);
    setTimeout(() => playTone(1046, 240, "triangle", 0.05), 220);
  }

  function sharpnessBadgeHtml(label) {
    if (label === "high") return '<span class="sharp-badge high">🟢 Nítido</span>';
    if (label === "low") return '<span class="sharp-badge low">🔴 Borrado</span>';
    return '<span class="sharp-badge medium">🟡 Médio</span>';
  }

  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");

  function toast(message, type = "info") {
    const c = $("toast-container");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    c.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  function formatTime(sec) {
    const s = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
  }

  async function api(path, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    if (STATE.token) headers["Authorization"] = `Bearer ${STATE.token}`;
    if (options.json !== undefined) {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(options.json);
      delete options.json;
    }
    const resp = await fetch(path, { ...options, headers });
    if (resp.status === 401 && !path.includes("/api/auth/login")) {
      handleLogoutLocal();
      throw new Error("Sessão expirada. Faça login novamente.");
    }
    const ct = resp.headers.get("content-type") || "";
    const data = ct.includes("application/json") ? await resp.json() : await resp.text();
    if (!resp.ok) {
      throw new Error((data && data.detail) || (data && data.message) || `Erro HTTP ${resp.status}`);
    }
    return data;
  }

  function authUrl(url) {
    const sep = url.includes("?") ? "&" : "?";
    return `${url}${sep}token=${encodeURIComponent(STATE.token)}`;
  }

  // ==================== BOOT & AUTH ====================
  async function init() {
    bindEvents();
    try {
      const health = await fetch("/api/health").then((r) => r.json());
      $("login-version-label").textContent = `v${health.version}`;
      $("login-hw-label").textContent = health.hardware?.acceleration_label || "CPU Local";
      $("topbar-hw-badge").textContent = health.hardware?.has_gpu_acceleration ? "⚡ GPU" : `💻 ${health.hardware?.cpu_cores_logical || 4}T CPU`;
      $("topbar-hw-badge").title = `${health.hardware?.acceleration_label} • ${health.hardware?.ram_gb} GB RAM`;

      const adBadge = $("login-ad-badge");
      if (health.ad_status?.reachable) {
        adBadge.className = "ad-status-pill online";
        $("login-ad-text").textContent = `AD Grupo IBOPE online (${health.ad_status.server})`;
      } else {
        adBadge.className = "ad-status-pill offline";
        $("login-ad-text").textContent = health.allow_local_fallback
          ? "Fora da VPN IBOPE — Login local de contingência disponível"
          : "Controlador AD grupoibope.corp inacessível";
      }
    } catch (_) {}

    if (STATE.token) {
      try {
        const me = await api("/api/auth/me");
        enterApp(me);
        return;
      } catch (_) {
        STATE.token = "";
        localStorage.removeItem("et_token");
      }
    }
    showLoginView();
  }

  function showLoginView() {
    $("login-view").classList.remove("hidden");
    $("app-shell").classList.add("hidden");
  }

  function handleLogoutLocal() {
    STATE.token = "";
    STATE.user = null;
    localStorage.removeItem("et_token");
    if (STATE.ws) {
      try { STATE.ws.close(); } catch (_) {}
      STATE.ws = null;
    }
    showLoginView();
  }

  async function enterApp(meData) {
    STATE.user = meData.user;
    STATE.geminiReady = !!meData.gemini_ready;
    STATE.serverVerified = !!meData.user?.server_verified;
    STATE.serverVerifiedPath = meData.user?.server_verified_path || "";

    $("login-view").classList.add("hidden");
    $("app-shell").classList.remove("hidden");

    const name = STATE.user.full_name || STATE.user.username;
    $("user-display-name").textContent = name;
    $("user-auth-type").textContent =
      STATE.user.auth_type === "ldap" ? "AD grupoibope.corp" : "Conta Local (Admin)";
    $("user-avatar").textContent = name.slice(0, 2).toUpperCase();

    syncCapabilitiesUI();
    connectWebSocket();
    await Promise.all([loadBrands(), loadSettings(), loadLogs(), loadTemplatesBatches(), checkUpdaterStatus(), loadQueue(), loadDashboardHistory()]);
  }

  function syncCapabilitiesUI() {
    // Servidor SMB
    const btnSrv = $("btn-load-server");
    if (STATE.serverVerified) {
      btnSrv.disabled = false;
      btnSrv.title = `Carregar vídeo de ${STATE.serverVerifiedPath}`;
      btnSrv.innerHTML = "🌐 Carregar do Servidor ✓";
    } else {
      btnSrv.disabled = true;
      btnSrv.title = "Configure e teste a permissão do servidor na aba Configurações";
      btnSrv.innerHTML = "🌐 Carregar do Servidor 🔒";
    }

    // Gemini Vision & Híbrido
    const engGem = $("eng-gemini");
    const engHyb = $("eng-hybrid");
    if (STATE.geminiReady) {
      engGem.disabled = false;
      engHyb.disabled = false;
      engGem.title = "Gemini Vision validado e pronto para uso";
      engHyb.title = "Modo Híbrido (Local + Gemini) pronto para uso";
    } else {
      engGem.disabled = true;
      engHyb.disabled = true;
      engGem.title = "Configure e teste a chave API do Gemini na aba Configurações";
      engHyb.title = "Configure e teste a chave API do Gemini na aba Configurações";
      if (STATE.selectedEngine !== "local") selectEngine("local");
    }
  }

  // ==================== WEBSOCKET TEMPO REAL ====================
  function connectWebSocket() {
    if (STATE.ws) {
      try { STATE.ws.close(); } catch (_) {}
    }
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${location.host}/ws/events?token=${encodeURIComponent(STATE.token)}`);
    STATE.ws = ws;

    ws.onopen = () => {
      // Keep-alive ping
      ws._ping = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) ws.send("ping");
      }, 20000);
    };

    ws.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data);
        if (msg.type === "log") {
          appendLogLine(msg.entry);
        } else if (msg.type === "scan_progress") {
          updateScanProgress(msg.progress, msg.preview);
        } else if (msg.type === "detection_found") {
          STATE.detections.push(msg.detection);
          renderDetectionsList();
          renderTimelineMarkers();
          renderTimelineHeatmap();
          pushLiveStripItem(msg.detection);
          triggerTargetLockEffect(msg.detection);
          playDetectionSound();
        } else if (msg.type === "brand_renamed") {
          STATE.detections.forEach((d) => {
            if (d.brand_id === msg.brand_id) d.brand_name = msg.new_name;
          });
          renderDetectionsList();
          renderTimelineMarkers();
        } else if (msg.type === "scan_status") {
          updateScanStateUI(msg.state, msg.progress);
        } else if (msg.type === "scan_complete") {
          updateScanStateUI(msg.state, msg.progress);
          playCompleteSound();
          toast(msg.progress?.message || "Varredura finalizada!", "success");
          setViewMode("player");
          loadDashboardHistory();
        } else if (msg.type === "scan_error") {
          updateScanStateUI("error", msg.progress);
          toast(msg.message || "Erro na varredura.", "error");
        } else if (msg.type === "queue_update") {
          renderQueueState(msg.queue);
        }
      } catch (_) {}
    };

    ws.onclose = () => {
      if (ws._ping) clearInterval(ws._ping);
      if (STATE.token) {
        setTimeout(() => {
          if (STATE.token && (!STATE.ws || STATE.ws.readyState === WebSocket.CLOSED)) {
            connectWebSocket();
          }
        }, 3000);
      }
    };
  }

  // ==================== EVENT BINDINGS ====================
  function bindEvents() {
    // Login
    $("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const errEl = $("login-error");
      errEl.classList.add("hidden");
      const btn = $("login-submit-btn");
      btn.disabled = true;
      btn.textContent = "Autenticando...";
      try {
        const res = await api("/api/auth/login", {
          method: "POST",
          json: {
            username: $("login-username").value.trim(),
            password: $("login-password").value,
          },
        });
        STATE.token = res.token;
        localStorage.setItem("et_token", res.token);
        toast(res.message, "success");
        await enterApp({ user: res.user, gemini_ready: res.gemini_ready });
      } catch (err) {
        errEl.textContent = err.message;
        errEl.classList.remove("hidden");
      } finally {
        btn.disabled = false;
        btn.textContent = "Entrar no Extractor Template";
      }
    });

    $("logout-btn").addEventListener("click", async () => {
      try { await api("/api/auth/logout", { method: "POST" }); } catch (_) {}
      handleLogoutLocal();
    });

    // Tabs
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // Update pill sempre visível no topo direito -> abre modal rápido e checa atualização
    $("topbar-update-pill").addEventListener("click", async () => {
      $("modal-updater").classList.remove("hidden");
      await checkUpdatesNow();
    });
    $("btn-m-upd-check").addEventListener("click", checkUpdatesNow);
    $("btn-m-upd-apply").addEventListener("click", applyUpdateNow);

    // Modais fechar
    document.querySelectorAll(".modal-close").forEach((btn) => {
      btn.addEventListener("click", () => $(btn.dataset.close).classList.add("hidden"));
    });

    // Som alerta
    const btnSound = $("btn-toggle-sound");
    const syncSoundBtn = () => {
      btnSound.textContent = STATE.soundEnabled ? "🔊 Som" : "🔇 Mudo";
      btnSound.classList.toggle("muted", !STATE.soundEnabled);
    };
    syncSoundBtn();
    btnSound.addEventListener("click", () => {
      STATE.soundEnabled = !STATE.soundEnabled;
      localStorage.setItem("et_sound", STATE.soundEnabled ? "1" : "0");
      syncSoundBtn();
      if (STATE.soundEnabled) playTone(880, 90, "sine", 0.04);
    });

    // Fila em Lote
    $("btn-open-queue").addEventListener("click", () => {
      $("modal-batch-queue").classList.remove("hidden");
      loadQueue();
    });
    $("btn-queue-add-local").addEventListener("click", queuePickLocalVideos);
    $("btn-queue-clear").addEventListener("click", async () => {
      const r = await api("/api/queue/clear", { method: "POST" });
      renderQueueState(r.queue);
    });
    $("btn-queue-start").addEventListener("click", startBatchQueue);
    $("btn-queue-stop").addEventListener("click", async () => {
      const r = await api("/api/queue/stop", { method: "POST" });
      renderQueueState(r.queue);
    });

    // Relatório PDF & Modal de Exportação (PDF / ZIP)
    $("btn-report-pdf").addEventListener("click", downloadExecutivePdf);
    $("btn-m-exp-copy").addEventListener("click", copyExportPath);
    $("btn-m-exp-open").addEventListener("click", openLastExportFile);
    $("btn-m-exp-reveal").addEventListener("click", revealLastExportFolder);
    $("btn-m-exp-save-as").addEventListener("click", saveAsLastExportFile);

    // Sub-abas em Consulta de Templates (Galeria | Histórico & Gasto Gemini)
    $("subtab-tpl-gallery").addEventListener("click", () => switchTemplatesSubview("gallery"));
    $("subtab-tpl-history").addEventListener("click", () => switchTemplatesSubview("history"));
    $("btn-refresh-history").addEventListener("click", loadDashboardHistory);

    // Navegação & Atalhos no Inspetor de Frame
    $("btn-insp-prev").addEventListener("click", () => navigateInspector(-1));
    $("btn-insp-next").addEventListener("click", () => navigateInspector(1));
    window.addEventListener("keydown", handleInspectorKeyboard);

    // Aba 1: Origem vídeo
    $("btn-load-local").addEventListener("click", pickLocalVideo);
    $("fallback-video-file").addEventListener("change", uploadFallbackVideo);
    $("btn-load-server").addEventListener("click", () => openServerBrowser(""));

    // Aba 1: Marcas multi-select + Modo "Localizar qualquer marca" + Seletor Escalável (Dual-List Drag & Drop)
    $("chk-discover-all-brands").addEventListener("change", (e) => {
      STATE.discoverAllBrands = !!e.target.checked;
      renderProcessBrandPicker();
    });
    $("process-brand-search").addEventListener("input", renderProcessBrandPicker);
    $("process-brand-search").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        const q = ($("process-brand-search").value || "").trim().toLowerCase();
        if (!q) return;
        const match = STATE.brands.find(
          (b) =>
            b.active &&
            !STATE.selectedBrandIds.has(b.id) &&
            (b.name.toLowerCase().includes(q) || (b.aliases || []).some((a) => a.toLowerCase().includes(q)))
        );
        if (match) {
          STATE.selectedBrandIds.add(match.id);
          $("process-brand-search").value = "";
          renderProcessBrandPicker();
        }
      }
    });
    $("btn-open-brand-picker").addEventListener("click", openBrandPickerModal);
    $("btn-select-all-brands").addEventListener("click", () => {
      STATE.brands.filter((b) => b.active).forEach((b) => STATE.selectedBrandIds.add(b.id));
      renderProcessBrandPicker();
    });
    $("btn-clear-brands").addEventListener("click", () => {
      STATE.selectedBrandIds.clear();
      renderProcessBrandPicker();
    });

    // Dropzone direto na bandeja de chips selecionados na tela principal
    const chipsZone = $("selected-brands-chips");
    chipsZone.addEventListener("dragover", (e) => {
      e.preventDefault();
      chipsZone.classList.add("drag-over");
    });
    chipsZone.addEventListener("dragleave", () => chipsZone.classList.remove("drag-over"));
    chipsZone.addEventListener("drop", (e) => {
      e.preventDefault();
      chipsZone.classList.remove("drag-over");
      const bid = parseInt(e.dataTransfer.getData("text/plain") || "", 10);
      if (!Number.isNaN(bid)) {
        STATE.selectedBrandIds.add(bid);
        renderProcessBrandPicker();
      }
    });

    // Modal 8: Seletor Escalável Dual-List + Drag & Drop
    $("bp-search-avail").addEventListener("input", renderBrandPickerModal);
    $("bp-search-sel").addEventListener("input", renderBrandPickerModal);
    $("bp-add-filtered").addEventListener("click", () => {
      const q = ($("bp-search-avail").value || "").trim().toLowerCase();
      STATE.brands
        .filter(
          (b) =>
            b.active &&
            !STATE.selectedBrandIds.has(b.id) &&
            (!q || b.name.toLowerCase().includes(q) || (b.aliases || []).some((a) => a.toLowerCase().includes(q)))
        )
        .forEach((b) => STATE.selectedBrandIds.add(b.id));
      renderBrandPickerModal();
      renderProcessBrandPicker();
    });
    $("bp-clear-all").addEventListener("click", () => {
      STATE.selectedBrandIds.clear();
      renderBrandPickerModal();
      renderProcessBrandPicker();
    });
    $("btn-bp-done").addEventListener("click", () => {
      $("modal-brand-picker").classList.add("hidden");
      renderProcessBrandPicker();
    });
    [$("bp-avail-list"), $("bp-sel-list")].forEach((zone) => {
      zone.addEventListener("dragover", (e) => {
        e.preventDefault();
        zone.classList.add("drag-over");
      });
      zone.addEventListener("dragleave", () => zone.classList.remove("drag-over"));
      zone.addEventListener("drop", (e) => {
        e.preventDefault();
        zone.classList.remove("drag-over");
        const bid = parseInt(e.dataTransfer.getData("text/plain") || "", 10);
        if (Number.isNaN(bid)) return;
        if (zone.dataset.dropzone === "sel") STATE.selectedBrandIds.add(bid);
        else STATE.selectedBrandIds.delete(bid);
        renderBrandPickerModal();
        renderProcessBrandPicker();
      });
    });

    // Aba 1: Motores
    document.querySelectorAll(".engine-opt").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!btn.disabled) selectEngine(btn.dataset.engine);
      });
    });

    // Aba 1: Controles varredura
    $("btn-start-scan").addEventListener("click", onClickStartScan);
    $("btn-pause-scan").addEventListener("click", async () => {
      const r = await api("/api/scan/pause", { method: "POST" });
      updateScanStateUI(r.scan.state, r.scan.progress);
    });
    $("btn-resume-scan").addEventListener("click", async () => {
      const r = await api("/api/scan/resume", { method: "POST" });
      updateScanStateUI(r.scan.state, r.scan.progress);
    });
    $("btn-cancel-scan").addEventListener("click", async () => {
      const r = await api("/api/scan/cancel", { method: "POST" });
      updateScanStateUI(r.scan.state, r.scan.progress);
    });

    // Player controles
    $("mode-player-btn").addEventListener("click", () => setViewMode("player"));
    $("mode-live-btn").addEventListener("click", () => setViewMode("live"));
    bindPlayerControls();

    // Detecções filtros & geração
    $("det-filter-brand").addEventListener("change", renderDetectionsList);
    $("det-filter-conf").addEventListener("input", () => {
      $("det-filter-conf-val").textContent = `${$("det-filter-conf").value}%`;
      renderDetectionsList();
    });
    $("btn-select-best").addEventListener("click", selectBestDetections);
    $("btn-generate-templates").addEventListener("click", generateTemplatesNow);

    // Modal Gemini Estimate
    $("btn-est-use-local").addEventListener("click", () => {
      $("modal-gemini-estimate").classList.add("hidden");
      selectEngine("local");
      executeStartScan("local");
    });
    $("btn-est-confirm").addEventListener("click", () => {
      $("modal-gemini-estimate").classList.add("hidden");
      executeStartScan(STATE.selectedEngine);
    });

    // Modal Frame Inspector
    bindInspectorCanvas();
    $("btn-insp-jump").addEventListener("click", () => {
      if (!STATE.inspectorDet) return;
      jumpVideoTo(STATE.inspectorDet.timestamp_sec);
      $("modal-frame-inspector").classList.add("hidden");
    });
    $("btn-insp-save").addEventListener("click", () => saveInspectorAdjustment(true));

    // Modal Server Browser
    $("btn-srv-up").addEventListener("click", () => openServerBrowser($("btn-srv-up").dataset.parent || ""));
    $("btn-srv-refresh").addEventListener("click", () => openServerBrowser(STATE.serverSubpath));
    $("srv-browser-search").addEventListener("input", () => openServerBrowser(STATE.serverSubpath));

    // Aba 2: Marcas
    $("brand-create-form").addEventListener("submit", createBrandSubmit);
    $("btn-brand-bulk").addEventListener("click", bulkCreateBrands);
    $("brands-table-search").addEventListener("input", renderBrandsTab);

    // Aba 3: Templates
    $("btn-refresh-templates").addEventListener("click", loadTemplatesBatches);
    $("tpl-filter-brand").addEventListener("change", loadTemplatesBatches);
    $("tpl-search-input").addEventListener("input", loadTemplatesBatches);
    $("btn-open-templates-root").addEventListener("click", () => openExplorerFolder("__root__"));
    $("btn-batch-explorer").addEventListener("click", () => openExplorerFolder(STATE.activeBatchFolder));
    $("btn-batch-zip").addEventListener("click", () => {
      if (STATE.activeBatchFolder) {
        exportBatchZip(STATE.activeBatchFolder);
      }
    });
    $("btn-batch-delete").addEventListener("click", deleteActiveBatch);
    $("btn-tpl-promote").addEventListener("click", promoteTemplateToRef);
    $("btn-tpl-delete-item").addEventListener("click", deleteActiveTemplateItem);

    // Aba 4: Logs
    $("log-filter-level").addEventListener("change", loadLogs);
    $("log-search-input").addEventListener("input", loadLogs);
    $("btn-logs-export").addEventListener("click", () => window.open(authUrl("/api/logs/export"), "_blank"));
    $("btn-logs-clear").addEventListener("click", async () => {
      await api("/api/logs", { method: "DELETE" });
      $("logs-console").innerHTML = "";
    });

    // Aba 5: Configurações
    $("cfg-template-quality").addEventListener("change", (e) => {
      const presets = {
        original: { size: 64, jpg: 92 },
        balanced: { size: 320, jpg: 95 },
        high: { size: 420, jpg: 96 },
        ultra: { size: 640, jpg: 98 },
      };
      const p = presets[e.target.value];
      if (p) {
        $("cfg-template-target-size").value = p.size;
        $("cfg-template-jpg-quality").value = p.jpg;
      }
    });
    $("cfg-server-use-session").addEventListener("change", (e) => {
      $("cfg-server-custom-creds").classList.toggle("hidden", e.target.checked);
    });
    $("btn-test-server").addEventListener("click", testServerPermission);
    $("btn-test-gemini").addEventListener("click", testGeminiKey);
    $("btn-save-settings").addEventListener("click", saveAllSettings);
    $("btn-save-ldap").addEventListener("click", saveLdapConfig);
    $("btn-test-ldap").addEventListener("click", testLdapConnection);
    $("btn-check-update").addEventListener("click", checkUpdatesNow);
    $("btn-apply-update").addEventListener("click", applyUpdateNow);
  }

  function switchTab(tabName) {
    document.querySelectorAll(".nav-tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
    if (tabName === "templates") loadTemplatesBatches();
    if (tabName === "logs") loadLogs();
  }

  // ==================== PLAYER & OVERLAY ====================
  function bindPlayerControls() {
    const vid = $("main-video");
    const seek = $("video-seek-bar");

    $("btn-play-pause").addEventListener("click", () => {
      if (vid.paused) vid.play();
      else vid.pause();
    });
    vid.addEventListener("play", () => ($("btn-play-pause").textContent = "⏸ Pause"));
    vid.addEventListener("pause", () => ($("btn-play-pause").textContent = "▶ Play"));

    vid.addEventListener("loadedmetadata", () => {
      seek.max = vid.duration || 100;
      seek.disabled = false;
      $("time-total").textContent = formatTime(vid.duration);
      renderTimelineMarkers();
    });

    vid.addEventListener("timeupdate", () => {
      seek.value = vid.currentTime;
      $("time-current").textContent = formatTime(vid.currentTime);
      drawPlayerOverlayAtTime(vid.currentTime);
    });

    seek.addEventListener("input", () => {
      vid.currentTime = parseFloat(seek.value);
      drawPlayerOverlayAtTime(vid.currentTime);
    });

    $("btn-step-back").addEventListener("click", () => {
      vid.pause();
      const fps = STATE.loadedVideo?.fps || 25;
      vid.currentTime = Math.max(0, vid.currentTime - 1 / fps);
    });
    $("btn-step-fwd").addEventListener("click", () => {
      vid.pause();
      const fps = STATE.loadedVideo?.fps || 25;
      vid.currentTime = Math.min(vid.duration || 99999, vid.currentTime + 1 / fps);
    });
    $("playback-speed").addEventListener("change", (e) => {
      vid.playbackRate = parseFloat(e.target.value) || 1;
    });
  }

  function setViewMode(mode) {
    STATE.viewMode = mode;
    $("mode-player-btn").classList.toggle("active", mode === "player");
    $("mode-live-btn").classList.toggle("active", mode === "live");

    const vid = $("main-video");
    const ov = $("video-overlay-canvas");
    const live = $("live-scan-preview");
    const hud = $("live-scan-hud");
    const empty = $("video-empty-state");

    if (!STATE.loadedVideo && mode === "player") {
      empty.classList.remove("hidden");
      vid.classList.add("hidden");
      ov.classList.add("hidden");
      live.classList.add("hidden");
      hud.classList.add("hidden");
      return;
    }

    empty.classList.add("hidden");
    const varOv = $("var-scanner-overlay");
    if (mode === "live") {
      vid.pause();
      vid.classList.add("hidden");
      ov.classList.add("hidden");
      live.classList.remove("hidden");
      hud.classList.toggle("hidden", STATE.scanState !== "running");
      if (varOv) varOv.classList.toggle("hidden", STATE.scanState !== "running");
    } else {
      live.classList.add("hidden");
      hud.classList.add("hidden");
      if (varOv) varOv.classList.add("hidden");
      vid.classList.remove("hidden");
      ov.classList.remove("hidden");
    }
  }

  function loadVideoIntoPlayer(meta, sourceType = "local") {
    STATE.loadedVideo = meta;
    STATE.loadedSourceType = sourceType;
    const vid = $("main-video");
    vid.src = authUrl(`/api/video/stream?path=${encodeURIComponent(meta.path)}`);
    vid.load();

    $("btn-play-pause").disabled = false;
    $("btn-step-back").disabled = false;
    $("btn-step-fwd").disabled = false;
    $("time-total").textContent = meta.duration_formatted || formatTime(meta.duration_sec);

    const proxyTag = meta.is_low_res_proxy ? " • ⚡ Auto-Upscale ativo" : "";
    $("loaded-video-pill").innerHTML = `<strong>${esc(meta.name)}</strong> (${meta.width}×${meta.height} • ${meta.duration_formatted} • ${meta.size_mb} MB${proxyTag})`;
    setViewMode("player");
  }

  function jumpVideoTo(sec) {
    const vid = $("main-video");
    if (!STATE.loadedVideo) return;
    setViewMode("player");
    vid.currentTime = Math.max(0, sec);
    vid.pause();
    drawPlayerOverlayAtTime(sec);
  }

  function drawPlayerOverlayAtTime(currentSec) {
    const vid = $("main-video");
    const canvas = $("video-overlay-canvas");
    if (!vid.videoWidth || !vid.videoHeight) return;

    const rect = vid.getBoundingClientRect();
    if (canvas.width !== Math.round(rect.width) || canvas.height !== Math.round(rect.height)) {
      canvas.width = Math.round(rect.width);
      canvas.height = Math.round(rect.height);
    }
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, canvas.width, canvas.height);

    // Calcula letterbox real do object-fit: contain
    const videoRatio = vid.videoWidth / vid.videoHeight;
    const boxRatio = canvas.width / canvas.height;
    let drawW, drawH, offX, offY;
    if (videoRatio > boxRatio) {
      drawW = canvas.width;
      drawH = canvas.width / videoRatio;
      offX = 0;
      offY = (canvas.height - drawH) / 2;
    } else {
      drawH = canvas.height;
      drawW = canvas.height * videoRatio;
      offX = (canvas.width - drawW) / 2;
      offY = 0;
    }

    const activeDets = STATE.detections.filter((d) => Math.abs(d.timestamp_sec - currentSec) <= 0.9);
    activeDets.forEach((d) => {
      const sx = drawW / (d.frame_width || vid.videoWidth);
      const sy = drawH / (d.frame_height || vid.videoHeight);
      const [x1, y1, x2, y2] = d.box;
      const rx = offX + x1 * sx;
      const ry = offY + y1 * sy;
      const rw = (x2 - x1) * sx;
      const rh = (y2 - y1) * sy;

      ctx.strokeStyle = d.color || "#06B6D4";
      ctx.lineWidth = 2.5;
      ctx.strokeRect(rx, ry, rw, rh);

      const label = `${d.brand_name} ${Math.round(d.confidence)}%`;
      ctx.font = "bold 12px Segoe UI, sans-serif";
      const tw = ctx.measureText(label).width + 10;
      const ly = Math.max(20, ry);
      ctx.fillStyle = d.color || "#06B6D4";
      ctx.fillRect(rx, ly - 18, tw, 18);
      ctx.fillStyle = "#04121d";
      ctx.fillText(label, rx + 5, ly - 5);
    });
  }

  function renderTimelineMarkers() {
    const wrap = $("timeline-markers");
    wrap.innerHTML = "";
    const dur = STATE.loadedVideo?.duration_sec || $("main-video").duration || 0;
    if (!dur) return;
    STATE.detections.forEach((d) => {
      const pct = Math.max(0, Math.min(100, (d.timestamp_sec / dur) * 100));
      const m = document.createElement("div");
      m.className = "tl-marker";
      m.style.left = `${pct}%`;
      m.style.background = d.color || "#06B6D4";
      m.title = `${d.brand_name} (${Math.round(d.confidence)}%) em ${d.timestamp_formatted}`;
      m.addEventListener("click", () => jumpVideoTo(d.timestamp_sec));
      wrap.appendChild(m);
    });
  }

  // ==================== VÍDEO LOCAL / SERVIDOR ====================
  async function pickLocalVideo() {
    try {
      const res = await api("/api/video/pick-local", { method: "POST" });
      if (!res.cancelled && res.video) {
        loadVideoIntoPlayer(res.video, "local");
        toast(`Vídeo carregado: ${res.video.name}`, "success");
      }
    } catch (_) {
      $("fallback-video-file").click();
    }
  }

  async function uploadFallbackVideo(e) {
    const file = e.target.files?.[0];
    if (!file) return;
    const fd = new FormData();
    fd.append("file", file);
    try {
      toast("Carregando vídeo...", "info");
      const res = await api("/api/video/upload", { method: "POST", body: fd });
      if (res.video) {
        loadVideoIntoPlayer(res.video, "local");
        toast(`Vídeo carregado: ${res.video.name}`, "success");
      }
    } catch (err) {
      toast(err.message, "error");
    } finally {
      e.target.value = "";
    }
  }

  async function openServerBrowser(subpath) {
    STATE.serverSubpath = subpath || "";
    $("modal-server-browser").classList.remove("hidden");
    const list = $("srv-browser-list");
    list.innerHTML = '<div class="empty-list-msg">Carregando pasta do servidor...</div>';
    try {
      const q = encodeURIComponent($("srv-browser-search").value.trim());
      const res = await api(`/api/server/browse?subpath=${encodeURIComponent(STATE.serverSubpath)}&search=${q}`);
      $("srv-browser-path").textContent = res.current_rel ? `${res.root}\\${res.current_rel}` : res.root;
      const upBtn = $("btn-srv-up");
      upBtn.disabled = !res.can_go_up;
      upBtn.dataset.parent = res.parent_rel || "";

      list.innerHTML = "";
      if (!res.folders.length && !res.videos.length) {
        list.innerHTML = '<div class="empty-list-msg">Nenhuma pasta ou vídeo encontrado neste diretório.</div>';
        return;
      }

      res.folders.forEach((f) => {
        const row = document.createElement("div");
        row.className = "srv-row";
        row.innerHTML = `<div class="srv-row-left">📁 ${esc(f.name)}</div><div class="srv-row-meta">${esc(f.modified)}</div>`;
        row.addEventListener("click", () => openServerBrowser(f.rel_path));
        list.appendChild(row);
      });

      res.videos.forEach((v) => {
        const row = document.createElement("div");
        row.className = "srv-row";
        row.innerHTML = `
          <div class="srv-row-left">🎬 ${esc(v.name)}</div>
          <div class="btn-row">
            <span class="srv-row-meta">${v.size_mb} MB • ${esc(v.modified)}</span>
            <button class="btn btn-ghost btn-xs srv-add-q-btn" title="Adicionar à fila em lote">+ Fila</button>
          </div>
        `;
        row.querySelector(".srv-add-q-btn").addEventListener("click", async (ev) => {
          ev.stopPropagation();
          try {
            const qRes = await api("/api/queue/add", {
              method: "POST",
              json: { paths: [v.full_path], source_type: "server" },
            });
            renderQueueState(qRes.queue);
            toast(`"${v.name}" adicionado à fila em lote!`, "success");
          } catch (err) {
            toast(err.message, "error");
          }
        });
        row.addEventListener("click", async () => {
          try {
            const inspected = await api("/api/video/inspect", {
              method: "POST",
              json: { path: v.full_path, source_type: "server" },
            });
            loadVideoIntoPlayer(inspected.video, "server");
            $("modal-server-browser").classList.add("hidden");
            toast(`Vídeo do servidor carregado: ${v.name}`, "success");
          } catch (err) {
            toast(err.message, "error");
          }
        });
        list.appendChild(row);
      });
    } catch (err) {
      list.innerHTML = `<div class="inline-alert error">${esc(err.message)}</div>`;
    }
  }

  // ==================== MOTOR & VARREDURA ====================
  function selectEngine(mode) {
    STATE.selectedEngine = mode;
    document.querySelectorAll(".engine-opt").forEach((b) => b.classList.toggle("active", b.dataset.engine === mode));
  }

  async function onClickStartScan() {
    if (!STATE.loadedVideo) {
      toast("Carregue um vídeo antes de iniciar a varredura.", "warning");
      return;
    }
    if (!STATE.discoverAllBrands && STATE.selectedBrandIds.size === 0) {
      toast("Selecione pelo menos uma marca ou ative '🌐 Qualquer marca'.", "warning");
      return;
    }

    // Se for Gemini ou Híbrido, exibe modal obrigatório de estimativa de custo + vantagens!
    if (STATE.selectedEngine === "gemini" || STATE.selectedEngine === "hybrid") {
      try {
        const est = await api("/api/scan/estimate", {
          method: "POST",
          json: {
            duration_sec: STATE.loadedVideo.duration_sec || 60,
            brands_count: STATE.discoverAllBrands ? Math.max(10, STATE.brands.length) : STATE.selectedBrandIds.size,
            engine_mode: STATE.selectedEngine,
          },
        });
        $("est-cost-usd").textContent = `$${est.estimated_cost_usd.toFixed(4)}`;
        $("est-cost-brl").textContent = `R$ ${est.estimated_cost_brl.toFixed(2).replace(".", ",")}`;
        $("est-frames").textContent = est.estimated_frames_sent;
        $("est-model").textContent = est.model;
        $("est-calls").textContent = est.estimated_api_calls;
        $("est-tokens").textContent = `${(est.estimated_input_tokens + est.estimated_output_tokens).toLocaleString("pt-BR")}`;
        $("est-note").textContent = est.note;
        $("est-advantages-list").innerHTML = est.advantages.map((a) => `<li>${esc(a)}</li>`).join("");
        $("modal-gemini-estimate").classList.remove("hidden");
        return;
      } catch (err) {
        toast(err.message, "error");
        return;
      }
    }

    await executeStartScan("local");
  }

  function parseTimeInput(raw) {
    const t = String(raw || "").trim();
    if (!t) return null;
    if (/^\d+(\.\d+)?$/.test(t)) return parseFloat(t);
    const parts = t.split(":").map((x) => parseFloat(x));
    if (parts.some((n) => Number.isNaN(n))) return null;
    if (parts.length === 2) return parts[0] * 60 + parts[1];
    if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
    return null;
  }

  async function executeStartScan(engineMode) {
    STATE.detections = [];
    renderDetectionsList();
    renderTimelineMarkers();
    renderTimelineHeatmap();
    $("live-strip-track").innerHTML = "";
    $("live-strip-wrap").classList.add("hidden");
    setViewMode("live");

    const speedProfile = $("scan-speed-profile").value || "balanced";
    const startSec = parseTimeInput($("scan-start-time").value);
    const endSec = parseTimeInput($("scan-end-time").value);

    try {
      const res = await api("/api/scan/start", {
        method: "POST",
        json: {
          video_path: STATE.loadedVideo.path,
          source_type: STATE.loadedSourceType,
          brand_ids: STATE.discoverAllBrands ? [] : Array.from(STATE.selectedBrandIds),
          discover_all_brands: STATE.discoverAllBrands,
          engine_mode: engineMode,
          speed_profile: speedProfile,
          start_sec: startSec,
          end_sec: endSec,
        },
      });
      updateScanStateUI(res.scan.state, res.scan.progress);
      toast(`Varredura iniciada (${engineMode.toUpperCase()})!`, "info");
    } catch (err) {
      toast(err.message, "error");
      setViewMode("player");
    }
  }

  function updateScanProgress(progress, previewB64) {
    if (previewB64) {
      $("live-scan-preview").src = previewB64;
    }
    $("scan-progress-fill").style.width = `${progress.percent || 0}%`;
    $("scan-progress-msg").textContent = progress.message || "";
    const etaTxt = progress.eta_sec > 0 ? formatTime(progress.eta_sec) : "--";
    $("scan-progress-stats").textContent = `${progress.percent || 0}% • ${progress.current_time || "00:00"} • ETA ${etaTxt}`;
    $("live-hud-text").textContent = `VARRENDO ${progress.current_time || "00:00"} (${progress.percent || 0}%)`;

    // Telemetria ao vivo
    if ($("tele-fps")) $("tele-fps").textContent = Number(progress.rate_fps || 0).toFixed(1);
    if ($("tele-analyzed")) $("tele-analyzed").textContent = progress.frames_analyzed || 0;
    if ($("tele-cuts")) $("tele-cuts").textContent = progress.scene_cuts_detected || 0;
    if ($("tele-skipped")) $("tele-skipped").textContent = progress.skipped_frames || 0;

    const counts = progress.brand_counts || {};
    $("scan-brand-counters").innerHTML = Object.entries(counts)
      .map(([name, cnt]) => `<span class="brand-counter-pill">${esc(name)}: <strong>${cnt}</strong></span>`)
      .join("");
  }

  function updateScanStateUI(state, progress) {
    STATE.scanState = state;
    const badge = $("scan-state-badge");
    badge.className = `status-badge ${state}`;
    const labels = {
      idle: "Aguardando",
      running: "Varrendo...",
      paused: "Pausado",
      completed: "Concluído",
      cancelled: "Cancelado",
      error: "Erro",
    };
    badge.textContent = labels[state] || state;

    $("btn-start-scan").classList.toggle("hidden", state === "running" || state === "paused");
    $("btn-pause-scan").classList.toggle("hidden", state !== "running");
    $("btn-resume-scan").classList.toggle("hidden", state !== "paused");
    $("btn-cancel-scan").classList.toggle("hidden", state !== "running" && state !== "paused");
    $("live-scan-hud").classList.toggle("hidden", !(state === "running" && STATE.viewMode === "live"));
    const varOv = $("var-scanner-overlay");
    if (varOv) varOv.classList.toggle("hidden", !(state === "running" && STATE.viewMode === "live"));

    if (progress) updateScanProgress(progress, null);
  }

  // ==================== DETECÇÕES & INSPETOR ====================
  function renderDetectionsList() {
    const list = $("detections-list");
    const brandFilter = $("det-filter-brand").value;
    const minConf = parseFloat($("det-filter-conf").value || "0");

    // Atualiza opções de filtro por marca encontradas
    const seenBrands = [...new Set(STATE.detections.map((d) => d.brand_name))];
    const sel = $("det-filter-brand");
    const prevVal = sel.value;
    sel.innerHTML =
      '<option value="all">Todas as marcas</option>' +
      seenBrands.map((b) => `<option value="${esc(b)}">${esc(b)}</option>`).join("");
    if (seenBrands.includes(prevVal)) sel.value = prevVal;

    const filtered = STATE.detections.filter((d) => {
      if (brandFilter !== "all" && d.brand_name !== brandFilter) return false;
      if (d.confidence < minConf) return false;
      return true;
    });

    const approvedTotal = STATE.detections.filter((d) => d.approved).length;
    $("detections-count-badge").textContent = STATE.detections.length;
    $("approved-count").textContent = approvedTotal;
    $("btn-generate-templates").disabled = approvedTotal === 0;
    $("btn-report-pdf").disabled = STATE.detections.length === 0;
    $("btn-select-best").disabled = STATE.detections.length === 0;

    if (!filtered.length) {
      list.innerHTML =
        '<div class="empty-list-msg">Nenhuma detecção correspondente aos filtros atuais.</div>';
      return;
    }

    list.innerHTML = "";
    filtered.forEach((d) => {
      const card = document.createElement("div");
      card.className = `det-card ${d.approved ? "" : "unapproved"}`;
      const confCls = d.confidence >= 75 ? "" : "med";
      card.innerHTML = `
        <input type="checkbox" class="det-chk" ${d.approved ? "checked" : ""} />
        <img class="det-thumb" src="${authUrl(d.thumb_url)}&v=${d.manually_adjusted ? Date.now() : 1}" alt="${esc(d.brand_name)}" />
        <div class="det-info">
          <div class="det-title-row">
            <span class="det-brand-badge" style="background:${esc(d.color)}">${esc(d.brand_name)}</span>
            ${d.is_discovered ? '<span class="discovered-tag" title="Marca descoberta automaticamente no modo Qualquer marca">✨ Nova</span>' : ""}
            <span class="det-time">${esc(d.timestamp_formatted)}</span>
          </div>
          <div class="det-conf-bar">
            <span>Conf.:</span>
            <span class="conf-pill ${confCls}">${Math.round(d.confidence)}%</span>
            ${sharpnessBadgeHtml(d.sharpness_label)}
          </div>
          <div class="det-method">${d.manually_adjusted ? "✂️ Ajustado • " : ""}${esc(d.matched_text || d.placement || d.method || "")}</div>
        </div>
        <button class="btn btn-ghost btn-xs det-open-btn">🔍 Ver</button>
      `;

      card.querySelector(".det-chk").addEventListener("change", async (e) => {
        d.approved = e.target.checked;
        await api(`/api/scan/detection/${d.id}`, { method: "PATCH", json: { approved: d.approved } });
        renderDetectionsList();
      });
      card.querySelector(".det-thumb").addEventListener("click", () => openFrameInspector(d));
      card.querySelector(".det-open-btn").addEventListener("click", () => openFrameInspector(d));
      list.appendChild(card);
    });
  }

  async function selectBestDetections() {
    try {
      const minConf = parseFloat($("det-filter-conf").value || "0");
      const res = await api("/api/scan/select-best", {
        method: "POST",
        json: { max_per_brand: 12, min_confidence: minConf },
      });
      STATE.detections = res.detections;
      renderDetectionsList();
      toast(`${res.selected_count} melhores frames selecionados automaticamente!`, "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function generateTemplatesNow() {
    const approvedIds = STATE.detections.filter((d) => d.approved).map((d) => d.id);
    if (!approvedIds.length) return;
    const btn = $("btn-generate-templates");
    btn.disabled = true;
    try {
      const res = await api("/api/scan/generate-templates", {
        method: "POST",
        json: {
          detection_ids: approvedIds,
          export_yolo: $("chk-export-yolo").checked,
        },
      });
      const folders = res.result.batches.map((b) => b.folder_name).join(", ");
      toast(`✅ ${res.result.total_saved} template(s) gerados em: ${folders}`, "success");
      await loadTemplatesBatches();
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  }

  // Inspetor de Frame + Ajuste Manual + Atalhos de Teclado
  function openFrameInspector(det) {
    STATE.inspectorDet = det;
    STATE.inspectorDragBox = [...det.box];
    const idx = STATE.detections.findIndex((x) => x.id === det.id);
    if ($("insp-counter")) $("insp-counter").textContent = `${idx + 1} / ${STATE.detections.length}`;
    if ($("btn-insp-prev")) $("btn-insp-prev").disabled = idx <= 0;
    if ($("btn-insp-next")) $("btn-insp-next").disabled = idx < 0 || idx >= STATE.detections.length - 1;

    $("insp-title").textContent = `Frame ${det.timestamp_formatted} — ${det.brand_name}`;
    $("insp-subtitle").textContent = `Resolução: ${det.frame_width}×${det.frame_height} • ${det.matched_text || ""}`;
    $("insp-brand").textContent = det.brand_name;
    $("insp-conf").textContent = `${det.confidence}%`;
    if ($("insp-sharp")) $("insp-sharp").innerHTML = sharpnessBadgeHtml(det.sharpness_label);
    $("insp-time").textContent = det.timestamp_formatted;
    $("insp-method").textContent = det.method;
    $("insp-box").textContent = `[${det.box.join(", ")}]`;
    $("insp-approved-chk").checked = !!det.approved;

    const img = new Image();
    img.onload = () => {
      STATE.inspectorImg = img;
      drawInspectorCanvas();
    };
    img.src = authUrl(det.frame_url);
    $("modal-frame-inspector").classList.remove("hidden");
  }

  function navigateInspector(delta) {
    if (!STATE.inspectorDet || !STATE.detections.length) return;
    const idx = STATE.detections.findIndex((x) => x.id === STATE.inspectorDet.id);
    const nextIdx = idx + delta;
    if (nextIdx >= 0 && nextIdx < STATE.detections.length) {
      openFrameInspector(STATE.detections[nextIdx]);
    }
  }

  function handleInspectorKeyboard(e) {
    const modal = $("modal-frame-inspector");
    if (!modal || modal.classList.contains("hidden")) return;
    if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName) && document.activeElement.type !== "checkbox") {
      return;
    }
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      navigateInspector(-1);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      navigateInspector(1);
    } else if (e.key.toLowerCase() === "a") {
      e.preventDefault();
      $("insp-approved-chk").checked = true;
      toast("Marcado como Aprovado (pressione Enter para salvar e avançar)", "success");
    } else if (e.key.toLowerCase() === "r") {
      e.preventDefault();
      $("insp-approved-chk").checked = false;
      toast("Marcado como Reprovado (pressione Enter para salvar e avançar)", "warning");
    } else if (e.key === "Enter") {
      e.preventDefault();
      saveInspectorAdjustment(true);
    } else if (e.key === "Escape") {
      modal.classList.add("hidden");
    }
  }

  function drawInspectorCanvas() {
    const canvas = $("inspector-canvas");
    const img = STATE.inspectorImg;
    const det = STATE.inspectorDet;
    if (!img || !det) return;
    canvas.width = img.naturalWidth;
    canvas.height = img.naturalHeight;
    const ctx = canvas.getContext("2d");
    ctx.drawImage(img, 0, 0);

    const [x1, y1, x2, y2] = STATE.inspectorDragBox || det.box;
    ctx.strokeStyle = det.color || "#06B6D4";
    ctx.lineWidth = Math.max(2, Math.round(canvas.width / 220));
    ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    ctx.fillStyle = "rgba(6, 182, 212, 0.14)";
    ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
    $("insp-box").textContent = `[${[x1, y1, x2, y2].map(Math.round).join(", ")}]`;
  }

  function bindInspectorCanvas() {
    const canvas = $("inspector-canvas");
    let dragging = false;
    let startX = 0, startY = 0;

    const toImgCoords = (e) => {
      const r = canvas.getBoundingClientRect();
      return [
        Math.round(((e.clientX - r.left) / r.width) * canvas.width),
        Math.round(((e.clientY - r.top) / r.height) * canvas.height),
      ];
    };

    canvas.addEventListener("mousedown", (e) => {
      if (!STATE.inspectorImg) return;
      dragging = true;
      [startX, startY] = toImgCoords(e);
    });
    canvas.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const [cx, cy] = toImgCoords(e);
      STATE.inspectorDragBox = [Math.min(startX, cx), Math.min(startY, cy), Math.max(startX, cx), Math.max(startY, cy)];
      drawInspectorCanvas();
    });
    window.addEventListener("mouseup", () => { dragging = false; });
  }

  async function saveInspectorAdjustment(advanceNext = false) {
    const det = STATE.inspectorDet;
    if (!det) return;
    try {
      const res = await api(`/api/scan/detection/${det.id}`, {
        method: "PATCH",
        json: {
          approved: $("insp-approved-chk").checked,
          box: STATE.inspectorDragBox.map((n) => Math.round(n)),
        },
      });
      const idx = STATE.detections.findIndex((x) => x.id === det.id);
      if (idx >= 0) STATE.detections[idx] = res.detection;
      renderDetectionsList();
      if (advanceNext && idx >= 0 && idx < STATE.detections.length - 1) {
        openFrameInspector(STATE.detections[idx + 1]);
      } else {
        $("modal-frame-inspector").classList.add("hidden");
      }
      toast("Ajuste do frame salvo!", "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // ==================== VISUAL AO VIVO: TARGET LOCK, LIVE STRIP, HEATMAP ====================
  let _lockTimer = null;
  function triggerTargetLockEffect(det) {
    const stage = $("video-stage");
    const banner = $("target-lock-banner");
    if (!stage || !banner) return;
    const col = det.color || "#06B6D4";
    stage.style.setProperty("--flash-color", col);
    stage.classList.add("target-flash");
    banner.style.borderColor = col;
    banner.innerHTML = `<span class="color-dot" style="background:${esc(col)}"></span> 🎯 ALVO LOCALIZADO • ${esc(det.brand_name)} • ${Math.round(det.confidence)}% • ${esc(det.timestamp_formatted)}`;
    banner.classList.remove("hidden");
    if (_lockTimer) clearTimeout(_lockTimer);
    _lockTimer = setTimeout(() => {
      stage.classList.remove("target-flash");
      banner.classList.add("hidden");
    }, 2100);
  }

  function pushLiveStripItem(det) {
    const wrap = $("live-strip-wrap");
    const track = $("live-strip-track");
    if (!wrap || !track) return;
    wrap.classList.remove("hidden");
    const chip = document.createElement("div");
    chip.className = "strip-chip";
    chip.style.borderLeftColor = det.color || "#06B6D4";
    chip.innerHTML = `
      <img src="${authUrl(det.thumb_url)}" alt="${esc(det.brand_name)}" />
      <div class="strip-chip-txt">
        <strong>${esc(det.brand_name)} ${Math.round(det.confidence)}%</strong>
        <span>${esc(det.timestamp_formatted)}</span>
      </div>
    `;
    chip.addEventListener("click", () => openFrameInspector(det));
    track.prepend(chip);
    while (track.children.length > 16) track.lastChild.remove();
  }

  function renderTimelineHeatmap() {
    const hm = $("timeline-heatmap");
    if (!hm) return;
    hm.innerHTML = "";
    const dur = STATE.loadedVideo?.duration_sec || $("main-video").duration || 0;
    if (!dur || !STATE.detections.length) return;
    const buckets = Array.from({ length: 60 }, () => ({ count: 0, color: "#06B6D4" }));
    STATE.detections.forEach((d) => {
      const idx = Math.max(0, Math.min(59, Math.floor((d.timestamp_sec / dur) * 60)));
      buckets[idx].count += 1;
      buckets[idx].color = d.color || "#06B6D4";
    });
    const maxC = Math.max(1, ...buckets.map((b) => b.count));
    buckets.forEach((b) => {
      const cell = document.createElement("div");
      cell.className = "hm-cell";
      if (b.count > 0) {
        cell.style.background = b.color;
        cell.style.opacity = String(0.3 + 0.7 * (b.count / maxC));
      }
      hm.appendChild(cell);
    });
  }

  // ==================== RELATÓRIO PDF, EXPORTAÇÃO NATIVA, FILA EM LOTE & DASHBOARD HISTÓRICO ====================
  function showExportReadyModal(info) {
    STATE.lastExport = info;
    const isPdf = (info.kind || "pdf") === "pdf";
    $("m-exp-title").textContent = isPdf
      ? "✅ Relatório PDF Salvo com Sucesso!"
      : "✅ Pacote ZIP Exportado com Sucesso!";
    const sizeLabel = info.size_kb >= 1024
      ? `${(info.size_kb / 1024).toFixed(2)} MB`
      : `${info.size_kb} KB`;
    const detsTxt = isPdf && info.detections_count
      ? ` • ${info.detections_count} detecções incluídas`
      : "";
    $("m-exp-sub").textContent = `${info.filename} • ${sizeLabel}${detsTxt}`;
    $("m-exp-path").value = info.file_path || "";
    $("m-exp-path").title = info.file_path || "";
    const extra = $("m-exp-extra-info");
    extra.textContent = "";
    extra.classList.add("hidden");
    const openBtn = $("btn-m-exp-open");
    openBtn.textContent = isPdf ? "📄 Abrir PDF Agora" : "📦 Abrir ZIP Agora";
    $("modal-export-ready").classList.remove("hidden");
  }

  async function copyExportPath() {
    const val = $("m-exp-path").value || "";
    if (!val) return;
    try {
      await navigator.clipboard.writeText(val);
      toast("Caminho copiado para a área de transferência!", "success");
    } catch (_) {
      const inp = $("m-exp-path");
      inp.focus();
      inp.select();
      try { document.execCommand("copy"); } catch (__) {}
      toast("Caminho selecionado/copiado!", "success");
    }
  }

  async function openLastExportFile() {
    if (!STATE.lastExport?.file_path) return;
    try {
      await api("/api/exports/open-file", {
        method: "POST",
        body: JSON.stringify({ file_path: STATE.lastExport.file_path }),
      });
      toast("Abrindo arquivo no visualizador padrão do Windows...", "info");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function revealLastExportFolder() {
    if (!STATE.lastExport?.file_path) return;
    try {
      await api("/api/exports/reveal-folder", {
        method: "POST",
        body: JSON.stringify({ file_path: STATE.lastExport.file_path }),
      });
      toast("Pasta aberta no Windows Explorer!", "info");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function saveAsLastExportFile() {
    if (!STATE.lastExport?.file_path) return;
    const btn = $("btn-m-exp-save-as");
    btn.disabled = true;
    try {
      const res = await api("/api/exports/save-as", {
        method: "POST",
        body: JSON.stringify({ file_path: STATE.lastExport.file_path }),
      });
      if (res.cancelled) return;
      if (res.fallback_download) {
        const dlUrl = authUrl(`/api/exports/download?path=${encodeURIComponent(STATE.lastExport.file_path)}`);
        const a = document.createElement("a");
        a.href = dlUrl;
        a.download = STATE.lastExport.filename || "export";
        document.body.appendChild(a);
        a.click();
        a.remove();
        toast("Download iniciado pelo navegador.", "success");
        return;
      }
      if (res.ok && res.saved_path) {
        const extra = $("m-exp-extra-info");
        extra.textContent = `💾 Cópia salva com sucesso em: ${res.saved_path}`;
        extra.classList.remove("hidden");
        toast(`Cópia salva em: ${res.saved_path}`, "success");
      }
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  }

  async function downloadExecutivePdf() {
    const btn = $("btn-report-pdf");
    btn.disabled = true;
    btn.textContent = "⏳ PDF...";
    try {
      const res = await api("/api/scan/report-pdf/save", { method: "POST" });
      showExportReadyModal(res);
      toast(`Relatório PDF salvo em relatorios\\${res.filename}`, "success");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = STATE.detections.length === 0;
      btn.textContent = "📄 PDF";
    }
  }

  async function exportBatchZip(folderName) {
    const btn = $("btn-batch-zip");
    if (btn) btn.disabled = true;
    try {
      const res = await api(`/api/templates/batch/${encodeURIComponent(folderName)}/save-zip`, { method: "POST" });
      showExportReadyModal(res);
      toast(`ZIP salvo em: ${res.file_path}`, "success");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function loadQueue() {
    try {
      const q = await api("/api/queue");
      renderQueueState(q);
    } catch (_) {}
  }

  function renderQueueState(q) {
    STATE.queueSnapshot = q || { running: false, total: 0, items: [] };
    $("queue-count-badge").textContent = STATE.queueSnapshot.pending || STATE.queueSnapshot.total || 0;
    $("btn-queue-start").classList.toggle("hidden", !!STATE.queueSnapshot.running);
    $("btn-queue-stop").classList.toggle("hidden", !STATE.queueSnapshot.running);

    const list = $("queue-items-list");
    if (!list) return;
    if (!STATE.queueSnapshot.items.length) {
      list.innerHTML = '<div class="empty-list-msg">Nenhum vídeo na fila. Adicione vários vídeos da máquina ou pelo Navegador do Servidor.</div>';
      return;
    }
    list.innerHTML = "";
    STATE.queueSnapshot.items.forEach((it) => {
      const row = document.createElement("div");
      row.className = `queue-row ${esc(it.status)}`;
      const icons = { pending: "⏳", running: "🔄", completed: "✅", error: "❌", cancelled: "⏹" };
      row.innerHTML = `
        <div class="hist-job-meta">
          <strong>${icons[it.status] || "🎬"} ${esc(it.video_name)}</strong>
          <span class="muted small">${it.width}×${it.height} • ${esc(it.duration_formatted)} • ${it.size_mb} MB — ${esc(it.message)}</span>
        </div>
        ${it.status !== "running" ? `<button class="btn btn-ghost btn-xs q-rem-btn">✕</button>` : '<span class="status-badge running">Processando</span>'}
      `;
      const rem = row.querySelector(".q-rem-btn");
      if (rem) {
        rem.addEventListener("click", async () => {
          const r = await api(`/api/queue/${it.id}`, { method: "DELETE" });
          renderQueueState(r.queue);
        });
      }
      list.appendChild(row);
    });
  }

  async function queuePickLocalVideos() {
    try {
      const r = await api("/api/queue/pick-local", { method: "POST" });
      if (!r.cancelled) {
        renderQueueState(r.queue);
        toast(`${(r.added || []).length} vídeo(s) adicionado(s) à fila!`, "success");
      }
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function startBatchQueue() {
    if (!STATE.discoverAllBrands && STATE.selectedBrandIds.size === 0) {
      toast("Selecione pelo menos uma marca na Tela Principal (ou ative '🌐 Qualquer marca') antes de iniciar a fila.", "warning");
      return;
    }
    try {
      const r = await api("/api/queue/start", {
        method: "POST",
        json: {
          brand_ids: STATE.discoverAllBrands ? [] : Array.from(STATE.selectedBrandIds),
          discover_all_brands: STATE.discoverAllBrands,
          engine_mode: STATE.selectedEngine,
          speed_profile: $("scan-speed-profile").value || "balanced",
          auto_generate_templates: $("chk-queue-auto-tpl").checked,
          export_yolo: $("chk-export-yolo").checked,
        },
      });
      renderQueueState(r.queue);
      $("modal-batch-queue").classList.add("hidden");
      setViewMode("live");
      toast("Fila em lote iniciada! Acompanhe ao vivo no player.", "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function switchTemplatesSubview(view) {
    $("subtab-tpl-gallery").classList.toggle("active", view === "gallery");
    $("subtab-tpl-history").classList.toggle("active", view === "history");
    $("tpl-subview-gallery").classList.toggle("hidden", view !== "gallery");
    $("tpl-subview-history").classList.toggle("hidden", view !== "history");
    if (view === "history") loadDashboardHistory();
  }

  async function loadDashboardHistory() {
    try {
      const d = await api("/api/dashboard/summary");
      $("kpi-jobs").textContent = d.total_jobs || 0;
      $("kpi-dets").textContent = d.total_detections || 0;
      $("kpi-tpls").textContent = d.templates_on_disk ?? d.total_templates ?? 0;
      $("kpi-tokens").textContent = (d.total_tokens || 0).toLocaleString("pt-BR");
      $("kpi-cost-brl").textContent = `R$ ${(d.total_cost_brl || 0).toFixed(2).replace(".", ",")}`;
      $("kpi-cost-usd").textContent = `$${(d.total_cost_usd || 0).toFixed(4)}`;

      const jList = $("history-jobs-list");
      jList.innerHTML = "";
      if (!d.recent_jobs?.length) {
        jList.innerHTML = '<div class="empty-list-msg">Nenhuma análise registrada ainda.</div>';
      } else {
        d.recent_jobs.forEach((j) => {
          const row = document.createElement("div");
          row.className = "hist-job-row";
          row.innerHTML = `
            <div class="hist-job-meta">
              <strong>🎬 ${esc(j.video_name)}</strong>
              <span class="muted small">${esc((j.brands || []).join(", "))} • Motor: ${esc(j.engine_mode)} • ${j.detections_count} det. • ${j.templates_generated} tpl • ${esc(j.created_by)}</span>
            </div>
            <button class="btn btn-ghost btn-xs hist-reload-btn">Abrir</button>
          `;
          row.querySelector(".hist-reload-btn").addEventListener("click", async () => {
            try {
              const insp = await api("/api/video/inspect", { method: "POST", json: { path: j.video_path, source_type: j.source_type || "local" } });
              loadVideoIntoPlayer(insp.video, j.source_type || "local");
              switchTab("process");
              toast(`Vídeo recarregado: ${j.video_name}`, "success");
            } catch (err) {
              toast("Arquivo original não encontrado no disco: " + err.message, "warning");
            }
          });
          jList.appendChild(row);
        });
      }

      const bList = $("history-top-brands");
      bList.innerHTML = "";
      if (!d.top_brands?.length) {
        bList.innerHTML = '<div class="empty-list-msg">Sem dados de marcas ainda.</div>';
      } else {
        d.top_brands.forEach((tb, i) => {
          const row = document.createElement("div");
          row.className = "top-brand-bar";
          row.innerHTML = `<span><strong>#${i + 1}</strong> ${esc(tb.name)}</span><span class="count-pill">${tb.jobs_count} vídeo(s)</span>`;
          bList.appendChild(row);
        });
      }
    } catch (_) {}
  }

  // ==================== ABA 2: CADASTRO DE MARCAS ====================
  async function loadBrands() {
    try {
      const res = await api("/api/brands");
      STATE.brands = res.brands || [];
      renderBrandsTab();
      renderProcessBrandPicker();
      populateTemplateBrandFilter();
    } catch (_) {}
  }

  function renderProcessBrandPicker() {
    const q = ($("process-brand-search").value || "").trim().toLowerCase();
    const chipsWrap = $("selected-brands-chips");
    const availWrap = $("available-brands-pills");
    const countBadge = $("selected-brands-count-badge");
    const discoverBanner = $("discover-all-banner");
    const manualWrap = $("manual-brand-picker-wrap");

    if (STATE.discoverAllBrands) {
      countBadge.textContent = "Todas (Auto)";
      countBadge.classList.add("discover");
      discoverBanner.classList.remove("hidden");
      manualWrap.classList.add("hidden");
      return;
    }

    discoverBanner.classList.add("hidden");
    manualWrap.classList.remove("hidden");
    countBadge.classList.remove("discover");

    const selected = STATE.brands.filter((b) => STATE.selectedBrandIds.has(b.id));
    countBadge.textContent = String(selected.length);

    if (!selected.length) {
      chipsWrap.innerHTML = '<span class="placeholder-txt">Selecione, digite ou arraste marcas abaixo...</span>';
    } else {
      chipsWrap.innerHTML = "";
      selected.forEach((b) => {
        const chip = document.createElement("span");
        chip.className = "brand-chip";
        chip.style.background = b.color;
        chip.innerHTML = `${esc(b.name)} <button title="Remover">×</button>`;
        chip.querySelector("button").addEventListener("click", () => {
          STATE.selectedBrandIds.delete(b.id);
          renderProcessBrandPicker();
        });
        chipsWrap.appendChild(chip);
      });
    }

    const activeBrands = STATE.brands.filter(
      (b) =>
        b.active &&
        (!q || b.name.toLowerCase().includes(q) || (b.aliases || []).some((a) => a.toLowerCase().includes(q)))
    );
    availWrap.innerHTML = "";
    if (!activeBrands.length) {
      availWrap.innerHTML = q
        ? '<span class="muted small">Nenhuma marca encontrada para esse filtro.</span>'
        : '<span class="muted small">Cadastre marcas na aba "Marcas" ou ative "🌐 Qualquer marca".</span>';
      return;
    }

    const MAX_INLINE_PILLS = 12;
    const shown = activeBrands.slice(0, MAX_INLINE_PILLS);
    shown.forEach((b) => {
      const pill = document.createElement("button");
      pill.type = "button";
      pill.draggable = true;
      pill.className = `brand-pick-pill ${STATE.selectedBrandIds.has(b.id) ? "selected" : ""}`;
      pill.innerHTML = `<span class="color-dot" style="background:${esc(b.color)}"></span>${esc(b.name)}`;
      pill.title = "Clique para selecionar ou arraste para cima";
      pill.addEventListener("dragstart", (e) => {
        e.dataTransfer.setData("text/plain", String(b.id));
      });
      pill.addEventListener("click", () => {
        if (STATE.selectedBrandIds.has(b.id)) STATE.selectedBrandIds.delete(b.id);
        else STATE.selectedBrandIds.add(b.id);
        renderProcessBrandPicker();
      });
      availWrap.appendChild(pill);
    });

    if (activeBrands.length > MAX_INLINE_PILLS) {
      const moreBtn = document.createElement("button");
      moreBtn.type = "button";
      moreBtn.className = "brand-more-btn";
      moreBtn.textContent = `+${activeBrands.length - MAX_INLINE_PILLS} marcas • Abrir Catálogo`;
      moreBtn.addEventListener("click", openBrandPickerModal);
      availWrap.appendChild(moreBtn);
    }
  }

  function openBrandPickerModal() {
    $("bp-search-avail").value = "";
    $("bp-search-sel").value = "";
    renderBrandPickerModal();
    $("modal-brand-picker").classList.remove("hidden");
    $("bp-search-avail").focus();
  }

  function renderBrandPickerModal() {
    const qAvail = ($("bp-search-avail").value || "").trim().toLowerCase();
    const qSel = ($("bp-search-sel").value || "").trim().toLowerCase();
    const activeAll = STATE.brands.filter((b) => b.active);

    const availList = activeAll.filter(
      (b) =>
        !STATE.selectedBrandIds.has(b.id) &&
        (!qAvail || b.name.toLowerCase().includes(qAvail) || (b.aliases || []).some((a) => a.toLowerCase().includes(qAvail)))
    );
    const selList = activeAll.filter(
      (b) =>
        STATE.selectedBrandIds.has(b.id) &&
        (!qSel || b.name.toLowerCase().includes(qSel) || (b.aliases || []).some((a) => a.toLowerCase().includes(qSel)))
    );

    $("bp-avail-count").textContent = String(availList.length);
    $("bp-sel-count").textContent = String(STATE.selectedBrandIds.size);
    $("bp-footer-summary").textContent = `${STATE.selectedBrandIds.size} marca(s) selecionada(s) de ${activeAll.length} ativa(s)`;

    const renderDualList = (container, items, isSelectedCol) => {
      container.innerHTML = "";
      if (!items.length) {
        container.innerHTML = `<div class="empty-list-msg">${
          isSelectedCol
            ? "Arraste marcas para cá ou clique à esquerda para selecionar."
            : "Nenhuma marca disponível com esse filtro."
        }</div>`;
        return;
      }
      const frag = document.createDocumentFragment();
      items.forEach((b) => {
        const el = document.createElement("div");
        el.className = "dual-brand-item";
        el.draggable = true;
        el.dataset.brandId = String(b.id);
        const aliasesTxt = (b.aliases || []).length ? b.aliases.slice(0, 3).join(", ") : "";
        el.innerHTML = `
          <div class="dual-brand-left">
            <span class="dual-grip" title="Arraste para mover">⋮⋮</span>
            <span class="color-dot" style="background:${esc(b.color)}"></span>
            <div style="min-width:0;">
              <div class="dual-brand-name">${esc(b.name)}</div>
              ${aliasesTxt ? `<div class="dual-brand-aliases">${esc(aliasesTxt)}</div>` : ""}
            </div>
          </div>
          <span class="dual-action-ico ${isSelectedCol ? "rm" : ""}">${isSelectedCol ? "✕" : "+ Adicionar"}</span>
        `;
        el.addEventListener("dragstart", (e) => {
          el.classList.add("dragging");
          e.dataTransfer.setData("text/plain", String(b.id));
        });
        el.addEventListener("dragend", () => el.classList.remove("dragging"));
        el.addEventListener("click", () => {
          if (isSelectedCol) STATE.selectedBrandIds.delete(b.id);
          else STATE.selectedBrandIds.add(b.id);
          renderBrandPickerModal();
          renderProcessBrandPicker();
        });
        frag.appendChild(el);
      });
      container.appendChild(frag);
    };

    renderDualList($("bp-avail-list"), availList, false);
    renderDualList($("bp-sel-list"), selList, true);
  }

  function renderBrandsTab() {
    const q = ($("brands-table-search").value || "").trim().toLowerCase();
    const list = STATE.brands.filter((b) => !q || b.name.toLowerCase().includes(q));
    $("brands-total-count").textContent = STATE.brands.length;
    const container = $("brands-list-container");
    container.innerHTML = "";

    if (!list.length) {
      container.innerHTML = '<div class="empty-list-msg">Nenhuma marca cadastrada ainda. Adicione a primeira ao lado!</div>';
      return;
    }

    list.forEach((b) => {
      const card = document.createElement("div");
      card.className = "brand-item-card";
      const aliasesTxt = b.aliases?.length ? b.aliases.join(", ") : "Sem aliases";
      const refsHtml = (b.reference_images || [])
        .map((r) => `<img class="brand-ref-thumb" src="${authUrl(`/api/brand-refs/${encodeURIComponent(r)}`)}" title="Logo de referência" />`)
        .join("");

      card.innerHTML = `
        <div class="brand-item-top">
          <div class="brand-item-name">
            <span class="color-dot" style="background:${esc(b.color)};width:11px;height:11px;"></span>
            <span>${esc(b.name)}</span>
          </div>
          <span class="count-pill" title="Templates gerados">${b.templates_count || 0} tpl</span>
        </div>
        <div class="muted small">Aliases: ${esc(aliasesTxt)}</div>
        ${refsHtml ? `<div class="brand-refs-strip">${refsHtml}</div>` : ""}
        <div class="btn-row">
          <label class="btn btn-ghost btn-xs" style="cursor:pointer;">
            📷 + Logo Ref
            <input type="file" accept="image/*" class="hidden brand-ref-input" />
          </label>
          <button class="btn btn-ghost btn-xs btn-edit-brand">✏️ Editar</button>
          <button class="btn btn-danger btn-xs btn-del-brand">🗑️</button>
        </div>
      `;

      card.querySelector(".brand-ref-input").addEventListener("change", async (e) => {
        const f = e.target.files?.[0];
        if (!f) return;
        const fd = new FormData();
        fd.append("file", f);
        try {
          await api(`/api/brands/${b.id}/reference`, { method: "POST", body: fd });
          toast(`Logo de referência adicionado a ${b.name}!`, "success");
          await loadBrands();
        } catch (err) {
          toast(err.message, "error");
        }
      });

      card.querySelector(".btn-edit-brand").addEventListener("click", async () => {
        const newName = prompt("Editar nome da marca:", b.name);
        if (!newName || !newName.trim()) return;
        const newAliases = prompt("Aliases separados por vírgula:", (b.aliases || []).join(", "));
        const aliasesArr = (newAliases || "").split(",").map((s) => s.trim()).filter(Boolean);
        try {
          await api(`/api/brands/${b.id}`, { method: "PUT", json: { name: newName.trim(), aliases: aliasesArr } });
          toast("Marca atualizada!", "success");
          await loadBrands();
        } catch (err) {
          toast(err.message, "error");
        }
      });

      card.querySelector(".btn-del-brand").addEventListener("click", async () => {
        if (!confirm(`Excluir a marca "${b.name}"?`)) return;
        try {
          await api(`/api/brands/${b.id}`, { method: "DELETE" });
          STATE.selectedBrandIds.delete(b.id);
          toast(`Marca "${b.name}" removida.`, "info");
          await loadBrands();
        } catch (err) {
          toast(err.message, "error");
        }
      });

      container.appendChild(card);
    });
  }

  async function createBrandSubmit(e) {
    e.preventDefault();
    const name = $("brand-name-input").value.trim();
    const aliases = ($("brand-aliases-input").value || "").split(",").map((s) => s.trim()).filter(Boolean);
    const color = $("brand-color-input").value;
    try {
      await api("/api/brands", { method: "POST", json: { name, aliases, color } });
      $("brand-name-input").value = "";
      $("brand-aliases-input").value = "";
      toast(`Marca "${name}" cadastrada!`, "success");
      await loadBrands();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function bulkCreateBrands() {
    const raw = $("brand-bulk-textarea").value || "";
    const names = raw.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    if (!names.length) return;
    try {
      const res = await api("/api/brands/bulk", { method: "POST", json: { names } });
      $("brand-bulk-textarea").value = "";
      toast(`${res.created.length} marca(s) importada(s)!`, "success");
      await loadBrands();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // ==================== ABA 3: CONSULTA DE TEMPLATES ====================
  function populateTemplateBrandFilter() {
    const sel = $("tpl-filter-brand");
    const cur = sel.value;
    const names = [...new Set(STATE.brands.map((b) => b.name))];
    sel.innerHTML =
      '<option value="all">Todas as marcas</option>' +
      names.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
    if (names.includes(cur)) sel.value = cur;
  }

  async function loadTemplatesBatches() {
    try {
      const brand = encodeURIComponent($("tpl-filter-brand").value || "all");
      const search = encodeURIComponent($("tpl-search-input").value.trim());
      const res = await api(`/api/templates/batches?brand=${brand}&search=${search}`);
      STATE.batches = res.batches || [];
      renderBatchesSidebar();
    } catch (_) {}
  }

  function renderBatchesSidebar() {
    const list = $("batches-list");
    list.innerHTML = "";
    if (!STATE.batches.length) {
      list.innerHTML = '<div class="empty-list-msg">Nenhuma pasta de templates criada ainda.</div>';
      $("selected-batch-title").textContent = "Nenhum template encontrado";
      $("batch-actions").classList.add("hidden");
      $("templates-gallery").innerHTML = '<div class="empty-list-msg">Processe um vídeo e clique em "Gerar Templates" para começar.</div>';
      return;
    }

    if (!STATE.activeBatchFolder || !STATE.batches.some((b) => b.folder_name === STATE.activeBatchFolder)) {
      STATE.activeBatchFolder = STATE.batches[0].folder_name;
    }

    STATE.batches.forEach((b) => {
      const row = document.createElement("div");
      row.className = `batch-row ${b.folder_name === STATE.activeBatchFolder ? "active" : ""}`;
      row.innerHTML = `
        <div class="batch-row-top">
          <span>📁 ${esc(b.folder_name)}</span>
          <span class="count-pill">${b.count}</span>
        </div>
        <div class="batch-row-sub">${esc(b.brand_name)} • ${esc(b.date)} ${b.has_yolo ? "• 🎯 YOLO" : ""}</div>
      `;
      row.addEventListener("click", () => {
        STATE.activeBatchFolder = b.folder_name;
        renderBatchesSidebar();
      });
      list.appendChild(row);
    });

    renderActiveBatchGallery();
  }

  function renderActiveBatchGallery() {
    const batch = STATE.batches.find((b) => b.folder_name === STATE.activeBatchFolder);
    if (!batch) return;
    $("selected-batch-title").textContent = `📁 ${batch.folder_name} (${batch.count} recortes)`;
    $("selected-batch-meta").textContent = `Marca: ${batch.brand_name} • Origem: ${batch.video_name || "N/A"} • Motor: ${batch.engine_mode} • Por: ${batch.created_by || "sistema"}`;
    $("batch-actions").classList.remove("hidden");

    const gal = $("templates-gallery");
    gal.innerHTML = "";
    if (!batch.items.length) {
      gal.innerHTML = '<div class="empty-list-msg">Pasta vazia.</div>';
      return;
    }
    batch.items.forEach((it) => {
      const card = document.createElement("div");
      card.className = "tpl-card";
      const imgUrl = authUrl(`/api/templates/file/${encodeURIComponent(batch.folder_name)}/${encodeURIComponent(it.filename)}`);
      card.innerHTML = `
        <img src="${imgUrl}" alt="${esc(it.filename)}" loading="lazy" />
        <div class="tpl-card-meta">
          <strong>${esc(it.brand_name)} • ${it.confidence || 0}%</strong>
          <span class="muted">${esc(it.timestamp_formatted || "--:--")} • ${it.crop_width || "?"}×${it.crop_height || "?"}</span>
        </div>
      `;
      card.addEventListener("click", () => openTemplateViewer(batch.folder_name, it));
      gal.appendChild(card);
    });
  }

  function openTemplateViewer(folderName, item) {
    STATE.activeTemplateItem = { folderName, item };
    $("tpl-view-title").textContent = `${item.brand_name} — ${item.filename}`;
    $("tpl-view-meta").textContent = `Confiança: ${item.confidence}% • Timestamp: ${item.timestamp_formatted} • Vídeo: ${item.video_name || "-"}`;
    $("tpl-view-crop").src = authUrl(`/api/templates/file/${encodeURIComponent(folderName)}/${encodeURIComponent(item.filename)}`);
    if (item.frame_rel) {
      $("tpl-view-frame").src = authUrl(`/api/templates/file/${encodeURIComponent(folderName)}/${item.frame_rel}`);
    } else {
      $("tpl-view-frame").src = $("tpl-view-crop").src;
    }
    $("modal-template-view").classList.remove("hidden");
  }

  async function openExplorerFolder(folderName) {
    try {
      await api(`/api/templates/batch/${encodeURIComponent(folderName)}/open-explorer`, { method: "POST" });
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function promoteTemplateToRef() {
    if (!STATE.activeTemplateItem) return;
    const { folderName, item } = STATE.activeTemplateItem;
    try {
      await api("/api/templates/promote-ref", {
        method: "POST",
        json: { folder_name: folderName, filename: item.filename, brand_name: item.brand_name },
      });
      toast("Recorte promovido a Logo de Referência da marca!", "success");
      await loadBrands();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function deleteActiveTemplateItem() {
    if (!STATE.activeTemplateItem) return;
    const { folderName, item } = STATE.activeTemplateItem;
    if (!confirm(`Excluir o template "${item.filename}"?`)) return;
    try {
      await api(`/api/templates/item/${encodeURIComponent(folderName)}/${encodeURIComponent(item.filename)}`, { method: "DELETE" });
      $("modal-template-view").classList.add("hidden");
      toast("Template removido.", "info");
      await loadTemplatesBatches();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function deleteActiveBatch() {
    if (!STATE.activeBatchFolder) return;
    if (!confirm(`Excluir toda a pasta "${STATE.activeBatchFolder}" e seus recortes?`)) return;
    try {
      await api(`/api/templates/batch/${encodeURIComponent(STATE.activeBatchFolder)}`, { method: "DELETE" });
      STATE.activeBatchFolder = "";
      toast("Lote de templates excluído.", "info");
      await loadTemplatesBatches();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // ==================== ABA 4: LOGS ====================
  async function loadLogs() {
    try {
      const level = $("log-filter-level").value || "ALL";
      const search = encodeURIComponent($("log-search-input").value.trim());
      const res = await api(`/api/logs?limit=400&level=${level}&search=${search}`);
      const box = $("logs-console");
      box.innerHTML = "";
      (res.logs || []).forEach((e) => appendLogLine(e, false));
      if ($("log-autoscroll").checked) box.scrollTop = box.scrollHeight;
    } catch (_) {}
  }

  function appendLogLine(entry, checkFilter = true) {
    if (checkFilter) {
      const lvl = $("log-filter-level").value;
      const q = ($("log-search-input").value || "").trim().toLowerCase();
      if (lvl !== "ALL" && entry.level !== lvl) return;
      if (q && !entry.message.toLowerCase().includes(q) && !entry.module.toLowerCase().includes(q)) return;
    }
    const box = $("logs-console");
    const row = document.createElement("div");
    row.className = "log-line";
    row.innerHTML = `
      <span class="log-ts">${esc(entry.timestamp)}</span>
      <span class="log-lvl ${esc(entry.level)}">[${esc(entry.level)}]</span>
      <span class="log-mod">${esc(entry.module)}</span>
      <span class="log-msg">${esc(entry.message)} <span class="muted">(${esc(entry.user)})</span></span>
    `;
    box.appendChild(row);
    if ($("log-autoscroll").checked) box.scrollTop = box.scrollHeight;
  }

  // ==================== ABA 5: CONFIGURAÇÕES & UPDATER ====================
  async function loadSettings() {
    try {
      const [sRes, ldapRes] = await Promise.all([api("/api/settings"), api("/api/ldap/config")]);
      const s = sRes.settings;
      STATE.geminiReady = !!sRes.gemini_ready;
      STATE.serverVerified = !!sRes.server_verified;
      STATE.serverVerifiedPath = sRes.server_verified_path || "";

      // Servidor
      $("cfg-server-path").value = s.server?.path || "";
      $("cfg-server-use-session").checked = s.server?.use_session_credentials !== false;
      $("cfg-server-custom-creds").classList.toggle("hidden", $("cfg-server-use-session").checked);
      $("cfg-server-user").value = s.server?.custom_username || "";

      // Gemini
      $("cfg-gemini-key").value = s.gemini?.api_key_masked || "";
      $("cfg-gemini-model").value = s.gemini?.model || "gemini-2.5-flash";
      $("cfg-gemini-max-frames").value = s.gemini?.max_frames_per_run || 180;
      $("cfg-price-in").value = s.gemini?.price_input_per_1m_usd ?? 0.3;
      $("cfg-price-out").value = s.gemini?.price_output_per_1m_usd ?? 2.5;
      $("cfg-usd-brl").value = s.gemini?.usd_to_brl ?? 5.8;

      if (STATE.geminiReady) {
        showAlert("gemini-test-result", `✅ Chave Gemini validada (${s.gemini?.api_key_validated_at || "OK"}). Modo IA habilitado na Tela Principal.`, "success");
      }

      // Processamento & Aceleração
      const spProf = s.processing?.speed_profile || "balanced";
      $("cfg-speed-profile").value = spProf;
      $("scan-speed-profile").value = spProf;
      $("cfg-sample-fps").value = s.processing?.sample_fps ?? 0.5;
      $("cfg-min-conf").value = s.processing?.min_confidence ?? 55;
      $("cfg-padding-pct").value = s.processing?.crop_padding_pct ?? 14;
      $("cfg-dedup-sec").value = s.processing?.dedup_interval_sec ?? 1.5;
      $("cfg-parallel-workers").value = s.processing?.parallel_workers ?? 0;
      $("cfg-stop-per-brand").value = s.processing?.stop_after_per_brand ?? 0;
      $("cfg-parallel-enable").checked = s.processing?.enable_parallel_workers !== false;
      $("cfg-fast-seq-read").checked = s.processing?.enable_fast_sequential_read !== false;
      $("cfg-scene-cut-boost").checked = s.processing?.enable_scene_cut_boost !== false;
      $("cfg-skip-upside-down").checked = s.processing?.skip_upside_down_ocr !== false;
      $("cfg-templates-dir").value = s.processing?.templates_dir || "templates";
      $("cfg-image-format").value = s.processing?.image_format || "jpg";
      $("cfg-template-quality").value = s.processing?.template_quality || "high";
      $("cfg-template-target-size").value = s.processing?.template_target_size ?? 420;
      $("cfg-template-jpg-quality").value = s.processing?.template_jpeg_quality ?? 96;
      $("cfg-yolo-upscale-frames").checked = s.processing?.yolo_upscale_frames !== false;
      $("cfg-auto-upscale").checked = s.processing?.enable_auto_upscale !== false;
      $("cfg-blur-filter").checked = s.processing?.enable_blur_filter !== false;
      $("cfg-export-yolo-default").checked = !!s.processing?.export_yolo_by_default;
      $("chk-export-yolo").checked = !!s.processing?.export_yolo_by_default;

      // Updater
      $("cfg-github-repo").value = s.updater?.github_repo || "CleberSGoncalves/Extractor_Template";
      if ($("cfg-github-token")) $("cfg-github-token").value = s.updater?.github_token_masked || "";

      // LDAP
      $("cfg-ldap-domain").value = ldapRes.domain || "grupoibope.corp";
      $("cfg-ldap-server").value = ldapRes.server || "10.1.0.1";
      $("cfg-ldap-basedn").value = ldapRes.base_dn || "";

      syncCapabilitiesUI();
    } catch (_) {}
  }

  function showAlert(id, msg, type) {
    const el = $(id);
    el.textContent = msg;
    el.className = `inline-alert ${type}`;
    el.classList.remove("hidden");
  }

  async function testServerPermission() {
    const btn = $("btn-test-server");
    btn.disabled = true;
    btn.textContent = "Testando...";
    try {
      const res = await api("/api/server/test", {
        method: "POST",
        json: {
          path: $("cfg-server-path").value.trim(),
          use_session_credentials: $("cfg-server-use-session").checked,
          custom_username: $("cfg-server-user").value.trim(),
          custom_password: $("cfg-server-pass").value,
        },
      });
      STATE.serverVerified = !!res.server_verified;
      STATE.serverVerifiedPath = res.path || "";
      syncCapabilitiesUI();
      showAlert("server-test-result", (res.ok ? "✅ " : "❌ ") + res.message, res.ok ? "success" : "error");
      toast(res.ok ? "Servidor aprovado! Botão liberado na Tela Principal." : "Permissão negada no servidor.", res.ok ? "success" : "error");
    } catch (err) {
      showAlert("server-test-result", "❌ " + err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "🔍 Testar Permissão do Servidor";
    }
  }

  async function testGeminiKey() {
    const btn = $("btn-test-gemini");
    btn.disabled = true;
    btn.textContent = "Validando chave...";
    try {
      const res = await api("/api/gemini/test", {
        method: "POST",
        json: {
          api_key: $("cfg-gemini-key").value.trim(),
          model: $("cfg-gemini-model").value,
        },
      });
      STATE.geminiReady = !!res.gemini_ready;
      syncCapabilitiesUI();
      showAlert("gemini-test-result", (res.ok ? "✅ " : "❌ ") + res.message, res.ok ? "success" : "error");
      toast(res.message, res.ok ? "success" : "error");
    } catch (err) {
      showAlert("gemini-test-result", "❌ " + err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "✨ Testar Chave API";
    }
  }

  async function saveAllSettings() {
    try {
      const payload = {
        processing: {
          speed_profile: $("cfg-speed-profile").value || "balanced",
          sample_fps: parseFloat($("cfg-sample-fps").value) || 0.5,
          min_confidence: parseInt($("cfg-min-conf").value, 10) || 55,
          crop_padding_pct: parseInt($("cfg-padding-pct").value, 10) || 14,
          dedup_interval_sec: parseFloat($("cfg-dedup-sec").value) || 1.5,
          parallel_workers: parseInt($("cfg-parallel-workers").value, 10) || 0,
          stop_after_per_brand: parseInt($("cfg-stop-per-brand").value, 10) || 0,
          enable_parallel_workers: $("cfg-parallel-enable").checked,
          enable_fast_sequential_read: $("cfg-fast-seq-read").checked,
          enable_scene_cut_boost: $("cfg-scene-cut-boost").checked,
          skip_upside_down_ocr: $("cfg-skip-upside-down").checked,
          templates_dir: $("cfg-templates-dir").value.trim() || "templates",
          image_format: $("cfg-image-format").value,
          template_quality: $("cfg-template-quality").value || "high",
          template_target_size: parseInt($("cfg-template-target-size").value, 10) || 420,
          template_jpeg_quality: parseInt($("cfg-template-jpg-quality").value, 10) || 96,
          yolo_upscale_frames: $("cfg-yolo-upscale-frames").checked,
          enable_auto_upscale: $("cfg-auto-upscale").checked,
          enable_blur_filter: $("cfg-blur-filter").checked,
          export_yolo_by_default: $("cfg-export-yolo-default").checked,
        },
        gemini: {
          api_key: $("cfg-gemini-key").value.trim(),
          model: $("cfg-gemini-model").value,
          max_frames_per_run: parseInt($("cfg-gemini-max-frames").value, 10) || 180,
          price_input_per_1m_usd: parseFloat($("cfg-price-in").value) || 0.3,
          price_output_per_1m_usd: parseFloat($("cfg-price-out").value) || 2.5,
          usd_to_brl: parseFloat($("cfg-usd-brl").value) || 5.8,
        },
        server: {
          path: $("cfg-server-path").value.trim(),
          use_session_credentials: $("cfg-server-use-session").checked,
          custom_username: $("cfg-server-user").value.trim(),
        },
        updater: {
          github_repo: $("cfg-github-repo").value.trim(),
          github_token: $("cfg-github-token") ? $("cfg-github-token").value.trim() : "",
        },
      };
      const res = await api("/api/settings", { method: "PUT", json: payload });
      STATE.geminiReady = !!res.gemini_ready;
      STATE.serverVerified = !!res.server_verified;
      $("chk-export-yolo").checked = !!payload.processing.export_yolo_by_default;
      $("scan-speed-profile").value = payload.processing.speed_profile;
      syncCapabilitiesUI();
      toast("Configurações salvas com sucesso!", "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function saveLdapConfig() {
    try {
      await api("/api/ldap/config", {
        method: "POST",
        json: {
          domain: $("cfg-ldap-domain").value.trim(),
          server: $("cfg-ldap-server").value.trim(),
          base_dn: $("cfg-ldap-basedn").value.trim(),
        },
      });
      toast("Configuração Active Directory salva.", "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function testLdapConnection() {
    try {
      const res = await api("/api/ldap/test", {
        method: "POST",
        json: {
          domain: $("cfg-ldap-domain").value.trim(),
          server: $("cfg-ldap-server").value.trim(),
          base_dn: $("cfg-ldap-basedn").value.trim(),
        },
      });
      showAlert("ldap-test-result", (res.ok ? "✅ " : "❌ ") + res.message, res.ok ? "success" : "error");
    } catch (err) {
      showAlert("ldap-test-result", "❌ " + err.message, "error");
    }
  }

  let _updaterPollTimer = null;

  function startUpdaterPolling() {
    if (_updaterPollTimer) return;
    _updaterPollTimer = setInterval(async () => {
      try {
        const st = await api("/api/updater/status");
        renderUpdaterStatus(st);
        if (st.state === "error") {
          clearInterval(_updaterPollTimer);
          _updaterPollTimer = null;
          toast(st.message || "Erro ao baixar atualização.", "error");
        } else if (st.state === "ready") {
          clearInterval(_updaterPollTimer);
          _updaterPollTimer = null;
          toast("Atualização validada! Reiniciando aplicativo...", "success");
        } else if (st.state !== "downloading" && st.state !== "checking") {
          clearInterval(_updaterPollTimer);
          _updaterPollTimer = null;
        }
      } catch (_) {
        // Quando o .exe antigo fecha para aplicar o update_launcher.bat, a conexão local cai — estado esperado!
        clearInterval(_updaterPollTimer);
        _updaterPollTimer = null;
        if ($("m-upd-status")) {
          $("m-upd-status").textContent = "🔄 Reiniciando Extractor Template na nova versão...";
          $("m-upd-status").className = "inline-alert success";
        }
      }
    }, 500);
  }

  async function checkUpdaterStatus() {
    try {
      const st = await api("/api/updater/status");
      renderUpdaterStatus(st);
      if (st.state === "downloading") startUpdaterPolling();
    } catch (_) {}
  }

  async function checkUpdatesNow() {
    $("upd-msg").textContent = "Consultando GitHub...";
    try {
      const st = await api("/api/updater/check", { method: "POST" });
      renderUpdaterStatus(st);
      toast(st.message, st.update_available ? "warning" : "info");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function applyUpdateNow() {
    const btnM = $("btn-m-upd-apply");
    const btnC = $("btn-apply-update");
    if (btnM) btnM.disabled = true;
    if (btnC) btnC.disabled = true;
    try {
      const res = await api("/api/updater/apply", { method: "POST" });
      if (res.status) {
        renderUpdaterStatus(res.status);
      }
      toast(res.message, res.ok ? "info" : "warning");
      if (res.ok) {
        startUpdaterPolling();
      }
    } catch (err) {
      toast(err.message, "error");
    } finally {
      if (btnM) btnM.disabled = false;
      if (btnC) btnC.disabled = false;
    }
  }

  function renderUpdaterStatus(st) {
    const curVer = `v${st.current_version || "1.1.7"}`;
    const remVer = st.remote_version ? `v${st.remote_version}` : curVer;
    const pct = st.progress_pct || 0;
    const statusText = st.message || (st.state === "downloading" ? `Baixando atualização... ${pct}%` : "");

    // Aba Configurações
    $("upd-cur-ver").textContent = curVer;
    $("upd-msg").textContent = statusText;
    const pWrap = $("upd-progress-wrap");
    if (pWrap) {
      pWrap.classList.toggle("hidden", st.state !== "downloading" && st.state !== "ready");
      $("upd-progress-fill").style.width = `${pct}%`;
    }
    $("btn-apply-update").classList.toggle("hidden", !st.update_available || st.state === "downloading" || st.state === "ready");

    // Modal Rápido de Atualização
    if ($("m-upd-cur")) {
      $("m-upd-cur").textContent = curVer;
      $("m-upd-remote").textContent = (st.state === "error" && !st.update_available) ? "Indisponível" : remVer;
      const mStatus = $("m-upd-status");
      mStatus.textContent = statusText || "Pronto para verificar.";
      const alertCls =
        st.state === "error"
          ? "error"
          : st.state === "downloading" || st.state === "checking"
            ? "info"
            : st.update_available || st.state === "up_to_date" || st.state === "ready"
              ? "success"
              : "info";
      mStatus.className = `inline-alert ${alertCls}`;
      $("m-upd-notes").textContent = st.release_notes ? `Novidades: ${st.release_notes}` : "";
      $("m-upd-progress-wrap").classList.toggle("hidden", st.state !== "downloading" && st.state !== "ready");
      $("m-upd-progress-fill").style.width = `${pct}%`;
      $("btn-m-upd-apply").classList.toggle("hidden", !st.update_available || st.state === "downloading" || st.state === "ready");
    }

    // Botão fixo no topo direito (sempre visível com a versão!)
    const pill = $("topbar-update-pill");
    const verTxt = $("topbar-ver-text");
    const actTxt = $("topbar-upd-action");
    verTxt.textContent = curVer;
    pill.classList.remove("has-update", "downloading");

    if (st.state === "downloading") {
      pill.classList.add("downloading");
      actTxt.textContent = `⬇️ ${pct}%`;
    } else if (st.state === "ready") {
      pill.classList.add("downloading");
      actTxt.textContent = "🔄 Reiniciando";
    } else if (st.update_available) {
      pill.classList.add("has-update");
      actTxt.textContent = `⬆️ ${remVer}`;
      pill.title = `Nova versão ${remVer} disponível! Clique para atualizar.`;
    } else if (st.state === "checking") {
      actTxt.textContent = "⏳";
    } else {
      actTxt.textContent = "🔄";
      pill.title = `Versão instalada ${curVer} — Clique para verificar atualizações no GitHub`;
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
