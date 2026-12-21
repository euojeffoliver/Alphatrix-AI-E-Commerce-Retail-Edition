/* Widget de atendimento da loja ALPHATRIX (texto, foto e audio) */
(function () {
  "use strict";

  function formatWaChatError(data, fallback) {
    const baseMsg = data?.error?.message || fallback;
    const errs = data?.error?.details?.errors;
    if (Array.isArray(errs) && errs.length > 0 && baseMsg === "Request validation failed") {
      return `Erro de validação — ${errs.map((e) => `${e.field || "campo"}: ${e.msg}`).join(" | ")}`;
    }
    return baseMsg;
  }

  const SESSION_KEY = "alphatrix_wa_session_id";
  const INACTIVITY_DOWNSELL_MS = 120000; // 2 minutos sem resposta -> oferta down-sell mais barata
  const MAX_RECORDING_SECONDS = 90;
  let pendingFile = null;
  let pendingType = null; // "image" | "audio"
  let inactivityTimerId = null;
  let inactivityStartedAt = 0;

  // Estado da gravacao de voz ao vivo pelo microfone do dispositivo
  let mediaRecorder = null;
  let activeMicStream = null;
  let recordedChunks = [];
  let recordingTimerId = null;
  let recordingSeconds = 0;
  let recordingCancelled = false;
  let isRequestingMic = false;

  const fab = document.getElementById("wa-fab");
  const drawer = document.getElementById("wa-drawer");
  const closeBtn = document.getElementById("wa-close");
  const resetBtn = document.getElementById("wa-reset-session");
  const messagesEl = document.getElementById("wa-messages");
  const form = document.getElementById("wa-form");
  const textInput = document.getElementById("wa-text-input");
  const imageBtn = document.getElementById("wa-image-btn");
  const audioBtn = document.getElementById("wa-audio-btn");
  const imageInput = document.getElementById("wa-image-input");
  const audioInput = document.getElementById("wa-audio-input");
  const mediaPreview = document.getElementById("wa-media-preview");
  const mediaLabel = document.getElementById("wa-media-label");
  const mediaClear = document.getElementById("wa-media-clear");
  const sendBtn = document.getElementById("wa-send-btn");

  if (!fab || !drawer || !messagesEl || !form) return;

  function getSessionId() {
    return localStorage.getItem(SESSION_KEY) || null;
  }

  function setSessionId(id) {
    if (id) localStorage.setItem(SESSION_KEY, id);
  }

  function clearPendingMedia() {
    pendingFile = null;
    pendingType = null;
    if (imageInput) imageInput.value = "";
    if (audioInput) audioInput.value = "";
    if (mediaPreview) mediaPreview.classList.remove("show");
  }

  const BRAND_NAME = (drawer?.dataset?.brandName || "ALPHATRIX").trim() || "ALPHATRIX";

  const DEPARTMENT_LABELS = {
    orchestrator: `Atendimento ${BRAND_NAME}`,
    sales: `Vendas ${BRAND_NAME}`,
    product: "Especialista em Produtos",
    inventory: "Estoque & Loja",
    delivery: "Recebimento & Entregas",
    exchange: "Setor de Trocas",
    recruitment: "Recrutamento & Talentos",
    communication: `Ofertas ${BRAND_NAME}`,
    institutional: `Atendimento ${BRAND_NAME}`,
    human_handoff: "Atendente Especialista",
  };

  function friendlyDepartment(trace, handoffId) {
    if (handoffId) return `Atendente Especialista · Protocolo #${handoffId}`;
    if (!trace || !trace.length) return `Atendimento ${BRAND_NAME}`;
    const last = trace[trace.length - 1];
    return DEPARTMENT_LABELS[last] || `Atendimento ${BRAND_NAME}`;
  }

  function cleanChatText(raw) {
    return String(raw || "")
      .replace(/[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE00}-\u{FE0F}\u{200D}]/gu, "")
      .replace(/\*\*(.*?)\*\*/g, "$1")
      .replace(/__(.*?)__/g, "$1")
      .replace(/`([^`]+)`/g, "$1")
      .replace(/^\s*[*•]\s+/gm, "")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
  }

  function renderReceivingCalendarWidget(widgetData, sessionId) {
    const card = document.createElement("div");
    card.className = "wa-calendar-card";

    const header = document.createElement("div");
    header.className = "wa-cal-title";
    header.textContent = "Calendário de Recebimento (de 2 em 2 horas)";
    card.appendChild(header);

    const dateRow = document.createElement("div");
    dateRow.className = "wa-cal-field";
    const dateLbl = document.createElement("label");
    dateLbl.textContent = "Data da entrega";
    const dateInput = document.createElement("input");
    dateInput.type = "date";
    dateInput.className = "wa-cal-input";
    dateInput.value = widgetData?.date || new Date(Date.now() + 86400000).toISOString().slice(0, 10);
    dateRow.append(dateLbl, dateInput);
    card.appendChild(dateRow);

    const slotLbl = document.createElement("div");
    slotLbl.className = "wa-cal-sublabel";
    slotLbl.textContent = "Escolha um horário livre (janela exclusiva de 2h):";
    card.appendChild(slotLbl);

    const slotGrid = document.createElement("div");
    slotGrid.className = "wa-slot-grid";
    card.appendChild(slotGrid);

    let selectedSlot = null;

    function populateSlots(slots) {
      slotGrid.textContent = "";
      selectedSlot = null;
      (slots || []).forEach((s) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = s.available ? "wa-slot-btn" : "wa-slot-btn occupied";
        btn.disabled = !s.available;
        btn.textContent = s.available ? `${s.time} - ${s.end_time}` : `${s.time} (Ocupado)`;
        if (s.available) {
          btn.addEventListener("click", () => {
            selectedSlot = s.time;
            slotGrid.querySelectorAll(".wa-slot-btn").forEach((b) => b.classList.remove("selected"));
            btn.classList.add("selected");
          });
        }
        slotGrid.appendChild(btn);
      });
    }

    populateSlots(widgetData?.all_slots || []);

    dateInput.addEventListener("change", async () => {
      if (!dateInput.value) return;
      slotGrid.textContent = "Carregando horários...";
      try {
        const resp = await fetch(`/api/v1/deliveries/slots?date=${encodeURIComponent(dateInput.value)}`, {
          credentials: "same-origin",
        });
        const data = await resp.json();
        populateSlots(data.all_slots || []);
      } catch {
        slotGrid.textContent = "Erro ao consultar agenda.";
      }
    });

    const draft = widgetData?.draft || {};

    const companyInput = document.createElement("input");
    companyInput.type = "text";
    companyInput.className = "wa-cal-input";
    companyInput.placeholder = "Nome da empresa responsável *";
    companyInput.value = draft.company_name || "";
    companyInput.required = true;

    const driverInput = document.createElement("input");
    driverInput.type = "text";
    driverInput.className = "wa-cal-input";
    driverInput.placeholder = "Nome do entregador *";
    driverInput.value = draft.driver_name || "";
    driverInput.required = true;

    const qtyInput = document.createElement("input");
    qtyInput.type = "text";
    qtyInput.className = "wa-cal-input";
    qtyInput.placeholder = "Quantidade de itens/caixas (opcional, ex.: 15 caixas)";
    qtyInput.value = draft.item_quantity || "";

    const emailInput = document.createElement("input");
    emailInput.type = "email";
    emailInput.className = "wa-cal-input";
    emailInput.placeholder = "E-mail para convite Google Calendar (opcional)";
    emailInput.value = draft.supplier_email || "";

    const nfAlert = document.createElement("div");
    nfAlert.className = "wa-nf-alert";
    nfAlert.textContent = "Obrigatório trazer a Nota Fiscal. Sem a nota a loja não consegue receber os produtos.";

    const feedback = document.createElement("div");
    feedback.className = "wa-cal-feedback";

    const submitBtn = document.createElement("button");
    submitBtn.type = "button";
    submitBtn.className = "wa-cal-submit";
    submitBtn.textContent = "Confirmar Agendamento";

    submitBtn.addEventListener("click", async () => {
      feedback.textContent = "";
      if (!selectedSlot) {
        feedback.textContent = "Selecione um horário livre acima.";
        return;
      }
      if (!companyInput.value.trim() || !driverInput.value.trim()) {
        feedback.textContent = "Informe o nome da empresa e o nome do entregador.";
        return;
      }
      submitBtn.disabled = true;
      submitBtn.textContent = "Agendando...";
      try {
        const resp = await fetch("/api/v1/deliveries/schedule", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            session_id: sessionId || getSessionId(),
            target_date: dateInput.value,
            slot_time: selectedSlot,
            company_name: companyInput.value.trim(),
            driver_name: driverInput.value.trim(),
            item_quantity: qtyInput.value.trim() || null,
            supplier_email: emailInput.value.trim() || null,
          }),
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data?.error?.message || "Horário indisponível.");

        submitBtn.textContent = "Horário Confirmado";
        companyInput.disabled = true;
        driverInput.disabled = true;
        qtyInput.disabled = true;
        emailInput.disabled = true;
        dateInput.disabled = true;
        slotGrid.querySelectorAll(".wa-slot-btn").forEach((b) => { b.disabled = true; });

        appendBubble({
          sender: "agent",
          text: data.confirmation_message,
          trace: ["delivery"],
        });
      } catch (err) {
        feedback.textContent = err.message;
        submitBtn.disabled = false;
        submitBtn.textContent = "Confirmar Agendamento";
      }
    });

    card.append(companyInput, driverInput, qtyInput, emailInput, nfAlert, feedback, submitBtn);
    messagesEl.appendChild(card);
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function appendBubble({ sender, text, trace, sources, audioUrl, handoffId }) {
    const bubble = document.createElement("div");
    bubble.className = `wa-bubble ${sender === "user" ? "user" : "agent"}`;

    if (sender !== "user" && trace && trace.length) {
      const badge = document.createElement("div");
      badge.className = handoffId ? "wa-trace wa-handoff-tag" : "wa-trace";
      badge.textContent = friendlyDepartment(trace, handoffId);
      bubble.appendChild(badge);
    }

    const body = document.createElement("div");
    body.textContent = sender === "user" ? text : cleanChatText(text);
    bubble.appendChild(body);

    if (sender !== "user") {
      const audioRow = document.createElement("div");
      audioRow.className = "wa-audio-row";
      if (audioUrl) {
        const audio = document.createElement("audio");
        audio.controls = true;
        audio.src = audioUrl;
        audioRow.appendChild(audio);
      } else {
        const ttsBtn = document.createElement("button");
        ttsBtn.type = "button";
        ttsBtn.className = "wa-tts-btn";
        ttsBtn.textContent = "🔊 Ouvir resposta";
        ttsBtn.addEventListener("click", async () => {
          ttsBtn.disabled = true;
          ttsBtn.textContent = "Gerando áudio...";
          try {
            const resp = await fetch("/api/v1/multimodal/tts", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ text: text.slice(0, 750), language: "pt-BR" }),
            });
            const data = await resp.json();
            if (!resp.ok) throw new Error(data?.error?.message || "Erro ao sintetizar áudio");
            audioRow.innerHTML = "";
            const audio = document.createElement("audio");
            audio.controls = true;
            audio.autoplay = true;
            audio.src = data.audio_url;
            audioRow.appendChild(audio);
          } catch (err) {
            ttsBtn.textContent = "Erro no áudio";
          }
        });
        audioRow.appendChild(ttsBtn);
      }
      bubble.appendChild(audioRow);
    }

    messagesEl.appendChild(bubble);
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function appendWelcome() {
    messagesEl.innerHTML = "";
    appendBubble({
      sender: "agent",
      trace: ["orchestrator"],
      text:
        `Olá! Seja bem-vindo(a) à ${BRAND_NAME}.\n` +
        "Como posso ajudar você hoje? Posso consultar preços e estoque, adicionar itens ao seu carrinho, reservar produtos para retirada na loja, agendar entregas ou ajudar com trocas.",
    });
  }

  async function loadPersistedHistory() {
    const sid = getSessionId();
    if (!sid) {
      appendWelcome();
      return;
    }
    try {
      const resp = await fetch(`/api/v1/chat/sessions/${encodeURIComponent(sid)}`, {
        credentials: "same-origin",
      });
      if (!resp.ok) {
        localStorage.removeItem(SESSION_KEY);
        appendWelcome();
        return;
      }
      const data = await resp.json();
      messagesEl.innerHTML = "";
      if (!data.messages || data.messages.length === 0) {
        appendWelcome();
        return;
      }
      data.messages.forEach((m) => {
        appendBubble({
          sender: m.sender === "user" ? "user" : "agent",
          text: m.content,
          trace: m.metadata_json?.agent_trace || (m.agent_name ? [m.agent_name] : []),
          handoffId: m.metadata_json?.handoff_id || null,
        });
      });
    } catch {
      appendWelcome();
    }
  }

  function clearInactivityTimer() {
    if (inactivityTimerId !== null) {
      clearTimeout(inactivityTimerId);
      inactivityTimerId = null;
    }
    inactivityStartedAt = 0;
  }

  function scheduleInactivityDownsell(sessionId, intent) {
    clearInactivityTimer();
    if (!sessionId) return;
    // Nao re-agenda se o cliente ja recebeu um down-sell ou foi encaminhado para humano
    if (intent === "commercial_downsell" || intent === "inactivity_downsell" || intent === "security_guardrail") {
      return;
    }
    inactivityStartedAt = Date.now();
    inactivityTimerId = setTimeout(async () => {
      inactivityTimerId = null;
      const activeSid = getSessionId();
      if (!activeSid || activeSid !== sessionId) return;
      const idleSeconds = Math.max(120, Math.round((Date.now() - inactivityStartedAt) / 1000));
      try {
        const resp = await fetch("/api/v1/chat/inactivity-downsell", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: activeSid, idle_seconds: idleSeconds }),
        });
        if (!resp.ok) return;
        const data = await resp.json();
        if (data?.triggered && data.response) {
          appendBubble({
            sender: "agent",
            text: data.response,
            trace: data.agent_trace || ["sales"],
          });
          if (!drawer.classList.contains("open")) {
            fab.classList.add("wa-fab-alert");
            if (typeof window.alphatrixShowToast === "function") {
              window.alphatrixShowToast(`Temos uma opção parecida mais em conta no atendimento ${BRAND_NAME}!`);
            }
          }
        }
      } catch {
        /* falha silenciosa de rede no follow-up automatico */
      }
    }, INACTIVITY_DOWNSELL_MS);
  }

  async function sendMessage(overrideText = null) {
    const text = (overrideText !== null ? overrideText : textInput.value).trim();
    if (!text && !pendingFile) return;

    clearInactivityTimer();
    sendBtn.disabled = true;
    const currentFile = pendingFile;
    const currentType = pendingType;

    try {
      if (currentFile && currentType === "image") {
        appendBubble({
          sender: "user",
          text: `📷 [Imagem: ${currentFile.name}]${text ? " " + text : ""}`,
        });
        const fd = new FormData();
        fd.append("file", currentFile);
        if (text) fd.append("caption", text);
        if (getSessionId()) fd.append("session_id", getSessionId());
        fd.append("include_audio_response", "false");

        clearPendingMedia();
        textInput.value = "";

        const resp = await fetch("/api/v1/chat/image", {
          method: "POST",
          credentials: "same-origin",
          body: fd,
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(formatWaChatError(data, "Erro ao analisar imagem"));

        setSessionId(data.chat.session_id);
        appendBubble({
          sender: "agent",
          text: data.chat.response,
          trace: data.chat.agent_trace,
          sources: data.chat.rag_sources,
          audioUrl: data.audio_response?.audio_url || null,
          handoffId: data.chat.handoff_id,
        });
        scheduleInactivityDownsell(data.chat.session_id, data.chat.intent);
      } else {
        appendBubble({ sender: "user", text });
        textInput.value = "";

        const resp = await fetch("/api/v1/chat/message", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            message: text,
            session_id: getSessionId(),
            channel: "web_whatsapp_sim",
          }),
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(formatWaChatError(data, "Erro ao comunicar com os agentes"));

        setSessionId(data.session_id);
        appendBubble({
          sender: "agent",
          text: data.response,
          trace: data.agent_trace,
          sources: data.rag_sources,
          handoffId: data.handoff_id,
        });
        if (data.ui_widget === "receiving_calendar" && data.widget_data) {
          renderReceivingCalendarWidget(data.widget_data, data.session_id);
        }
        scheduleInactivityDownsell(data.session_id, data.intent);
      }

      if (typeof window.alphatrixRefreshCart === "function") {
        window.alphatrixRefreshCart();
      }
    } catch (err) {
      appendBubble({
        sender: "agent",
        trace: ["erro"],
        text: `Não foi possível concluir sua solicitação: ${err.message}`,
      });
    } finally {
      sendBtn.disabled = false;
    }
  }

  let historyLoaded = false;
  function openDrawer() {
    drawer.classList.add("open");
    fab.classList.remove("wa-fab-alert");
    if (!historyLoaded) {
      historyLoaded = true;
      loadPersistedHistory();
    }
    textInput.focus();
  }

  fab.addEventListener("click", () => {
    if (drawer.classList.contains("open")) {
      cancelVoiceRecording();
      drawer.classList.remove("open");
    } else {
      openDrawer();
    }
  });

  closeBtn?.addEventListener("click", () => {
    cancelVoiceRecording();
    drawer.classList.remove("open");
  });
  resetBtn?.addEventListener("click", () => {
    cancelVoiceRecording();
    clearInactivityTimer();
    localStorage.removeItem(SESSION_KEY);
    clearPendingMedia();
    appendWelcome();
  });

  // Se o cliente voltar a digitar, reinicia a contagem de inatividade
  textInput?.addEventListener("input", () => {
    if (inactivityTimerId !== null) {
      const sid = getSessionId();
      if (sid) scheduleInactivityDownsell(sid, "typing_reset");
    }
  });

  function formatRecTime(sec) {
    const m = String(Math.floor(sec / 60)).padStart(2, "0");
    const s = String(sec % 60).padStart(2, "0");
    return `${m}:${s}`;
  }

  function pickRecorderMime() {
    if (typeof MediaRecorder === "undefined") return { mimeType: "", ext: ".webm" };
    const candidates = [
      { mimeType: "audio/webm;codecs=opus", ext: ".webm" },
      { mimeType: "audio/webm", ext: ".webm" },
      { mimeType: "audio/ogg;codecs=opus", ext: ".ogg" },
      { mimeType: "audio/ogg", ext: ".ogg" },
      { mimeType: "audio/mp4", ext: ".m4a" },
    ];
    for (const c of candidates) {
      if (typeof MediaRecorder.isTypeSupported === "function" && MediaRecorder.isTypeSupported(c.mimeType)) {
        return c;
      }
    }
    return { mimeType: "", ext: ".webm" };
  }

  function stopMicStream() {
    if (recordingTimerId !== null) {
      clearInterval(recordingTimerId);
      recordingTimerId = null;
    }
    if (activeMicStream) {
      activeMicStream.getTracks().forEach((track) => track.stop());
      activeMicStream = null;
    }
    if (audioBtn) {
      audioBtn.classList.remove("recording");
      audioBtn.textContent = "🎙️";
      audioBtn.title = "Gravar mensagem de voz pelo microfone";
    }
    if (mediaPreview && !pendingFile) {
      mediaPreview.classList.remove("show", "recording-bar");
    }
    if (mediaClear) {
      mediaClear.textContent = "Remover";
    }
  }

  function cancelVoiceRecording() {
    if (mediaRecorder && mediaRecorder.state === "recording") {
      recordingCancelled = true;
      mediaRecorder.stop();
    }
    stopMicStream();
  }

  async function detectRecordedFormat(blob, fallbackMime, fallbackExt) {
    // Le os 12 primeiros bytes do container gravado para garantir compatibilidade entre Chrome, Firefox e Safari/iOS
    try {
      const header = new Uint8Array(await blob.slice(0, 12).arrayBuffer());
      if (header.length >= 4 && header[0] === 0x1a && header[1] === 0x45 && header[2] === 0xdf && header[3] === 0xa3) {
        return { mime: "audio/webm", ext: ".webm" };
      }
      if (header.length >= 4 && header[0] === 0x4f && header[1] === 0x67 && header[2] === 0x67 && header[3] === 0x53) {
        return { mime: "audio/ogg", ext: ".ogg" };
      }
      if (header.length >= 8 && header[4] === 0x66 && header[5] === 0x74 && header[6] === 0x79 && header[7] === 0x70) {
        return { mime: "audio/mp4", ext: ".m4a" };
      }
      if (
        header.length >= 12 &&
        header[0] === 0x52 && header[1] === 0x49 && header[2] === 0x46 && header[3] === 0x46 &&
        header[8] === 0x57 && header[9] === 0x41 && header[10] === 0x56 && header[11] === 0x45
      ) {
        return { mime: "audio/wav", ext: ".wav" };
      }
    } catch {
      /* segue com MIME reportado pelo MediaRecorder */
    }
    const clean = (fallbackMime || "audio/webm").split(";")[0].trim().toLowerCase();
    if (clean.includes("ogg")) return { mime: "audio/ogg", ext: ".ogg" };
    if (clean.includes("mp4") || clean.includes("m4a")) return { mime: "audio/mp4", ext: ".m4a" };
    if (clean.includes("wav")) return { mime: "audio/wav", ext: ".wav" };
    if (clean.includes("mpeg")) return { mime: "audio/mpeg", ext: ".mp3" };
    return { mime: clean || "audio/webm", ext: fallbackExt || ".webm" };
  }

  async function sendRecordedAudio(blob, fallbackMime, fallbackExt, durationSec) {
    clearInactivityTimer();
    sendBtn.disabled = true;
    if (audioBtn) audioBtn.disabled = true;

    const detected = await detectRecordedFormat(blob, fallbackMime || blob.type, fallbackExt);
    const file = new File([blob], `mensagem_voz${detected.ext}`, { type: detected.mime });

    // Bolha do usuario que sera atualizada com a transcricao assim que o Gemini responder
    const userBubble = document.createElement("div");
    userBubble.className = "wa-bubble user";
    const userBody = document.createElement("div");
    userBody.textContent = `Áudio gravado (${formatRecTime(durationSec)}) — transcrevendo...`;
    userBubble.appendChild(userBody);
    messagesEl.appendChild(userBubble);
    messagesEl.scrollTop = messagesEl.scrollHeight;

    try {
      const fd = new FormData();
      fd.append("file", file);
      if (getSessionId()) fd.append("session_id", getSessionId());
      fd.append("include_audio_response", "false");

      const resp = await fetch("/api/v1/chat/audio", {
        method: "POST",
        credentials: "same-origin",
        body: fd,
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(formatWaChatError(data, "Não foi possível transcrever o áudio"));

      const transcript = data.transcription?.transcript;
      if (transcript) {
        userBody.textContent = `Áudio transcrito: ${transcript}`;
      } else {
        userBody.textContent = `Áudio enviado (${formatRecTime(durationSec)})`;
      }

      setSessionId(data.chat.session_id);
      appendBubble({
        sender: "agent",
        text: data.chat.response,
        trace: data.chat.agent_trace,
        sources: data.chat.rag_sources,
        handoffId: data.chat.handoff_id,
      });
      if (data.chat.ui_widget === "receiving_calendar" && data.chat.widget_data) {
        renderReceivingCalendarWidget(data.chat.widget_data, data.chat.session_id);
      }
      scheduleInactivityDownsell(data.chat.session_id, data.chat.intent);

      if (typeof window.alphatrixRefreshCart === "function") {
        window.alphatrixRefreshCart();
      }
    } catch (err) {
      userBody.textContent = `Áudio (${formatRecTime(durationSec)})`;
      appendBubble({
        sender: "agent",
        trace: ["erro"],
        text: `Não foi possível processar seu áudio: ${err.message}`,
      });
    } finally {
      sendBtn.disabled = false;
      if (audioBtn) audioBtn.disabled = false;
    }
  }

  async function toggleVoiceRecording() {
    // Se ja esta gravando, para e envia para transcricao
    if (mediaRecorder && mediaRecorder.state === "recording") {
      recordingCancelled = false;
      mediaRecorder.stop();
      return;
    }
    if (isRequestingMic) return;

    if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function" || typeof MediaRecorder === "undefined") {
      appendBubble({
        sender: "agent",
        trace: ["orchestrator"],
        text: "Seu navegador não liberou o microfone nesta página. Verifique se está usando um navegador atualizado com permissão de microfone ou digite sua mensagem normalmente.",
      });
      return;
    }

    clearInactivityTimer();
    clearPendingMedia();
    isRequestingMic = true;

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      activeMicStream = stream;
      const chosen = pickRecorderMime();
      const recorderOpts = chosen.mimeType ? { mimeType: chosen.mimeType } : undefined;
      mediaRecorder = recorderOpts ? new MediaRecorder(stream, recorderOpts) : new MediaRecorder(stream);
      recordedChunks = [];
      recordingCancelled = false;
      recordingSeconds = 0;

      mediaRecorder.addEventListener("dataavailable", (evt) => {
        if (evt.data && evt.data.size > 0) {
          recordedChunks.push(evt.data);
        }
      });

      mediaRecorder.addEventListener("stop", async () => {
        const finalDuration = Math.max(1, recordingSeconds);
        const chunks = recordedChunks.slice();
        const wasCancelled = recordingCancelled;
        const chunkMime = chunks.find((c) => c && c.type)?.type || "";
        const mimeUsed = mediaRecorder?.mimeType || chunkMime || chosen.mimeType || "audio/webm";

        mediaRecorder = null;
        recordedChunks = [];
        stopMicStream();

        if (wasCancelled) return;
        const blob = new Blob(chunks, { type: mimeUsed });
        if (!blob.size || blob.size < 200) {
          appendBubble({
            sender: "agent",
            trace: ["orchestrator"],
            text: "A gravação ficou muito curta. Clique no microfone, fale sua dúvida com calma e clique em parar para enviar.",
          });
          return;
        }
        await sendRecordedAudio(blob, mimeUsed, chosen.ext, finalDuration);
      });

      mediaRecorder.start(250);
      if (audioBtn) {
        audioBtn.classList.add("recording");
        audioBtn.textContent = "⏹️";
        audioBtn.title = "Parar gravação e enviar";
      }
      if (mediaPreview && mediaLabel) {
        mediaLabel.textContent = "Gravando áudio 00:00 — clique em ⏹️ para enviar";
        mediaPreview.classList.add("show", "recording-bar");
        if (mediaClear) mediaClear.textContent = "Cancelar";
      }

      recordingTimerId = setInterval(() => {
        recordingSeconds += 1;
        if (mediaLabel) {
          mediaLabel.textContent = `Gravando áudio ${formatRecTime(recordingSeconds)} — clique em ⏹️ para enviar`;
        }
        if (recordingSeconds >= MAX_RECORDING_SECONDS && mediaRecorder && mediaRecorder.state === "recording") {
          recordingCancelled = false;
          mediaRecorder.stop();
        }
      }, 1000);
    } catch (err) {
      stopMicStream();
      const denied = err && (err.name === "NotAllowedError" || err.name === "PermissionDeniedError");
      const notFound = err && (err.name === "NotFoundError" || err.name === "DevicesNotFoundError");
      const msg = denied
        ? "Permissão de microfone negada no navegador. Libere o acesso ao microfone no cadeado da barra de endereço e tente novamente."
        : notFound
          ? "Nenhum microfone foi detectado neste dispositivo. Você pode continuar digitando sua mensagem normalmente."
          : "Não foi possível ativar o microfone agora. Verifique a permissão do navegador e tente novamente.";
      appendBubble({ sender: "agent", trace: ["orchestrator"], text: msg });
    } finally {
      isRequestingMic = false;
    }
  }

  imageBtn?.addEventListener("click", () => imageInput?.click());
  audioBtn?.addEventListener("click", () => {
    toggleVoiceRecording();
  });

  imageInput?.addEventListener("change", () => {
    const file = imageInput.files?.[0];
    if (!file) return;
    pendingFile = file;
    pendingType = "image";
    mediaLabel.textContent = `📷 Imagem pronta: ${file.name}`;
    mediaPreview.classList.add("show");
  });

  mediaClear?.addEventListener("click", () => {
    if (mediaRecorder && mediaRecorder.state === "recording") {
      cancelVoiceRecording();
      return;
    }
    clearPendingMedia();
  });

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    sendMessage();
  });

  document.querySelectorAll(".wa-quick-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const prompt = chip.dataset.prompt;
      if (prompt) sendMessage(prompt);
    });
  });

  window.alphatrixOpenChatWithPrompt = function (prompt) {
    openDrawer();
    sendMessage(prompt);
  };
  window.akitemOpenChatWithPrompt = window.alphatrixOpenChatWithPrompt;
})();
