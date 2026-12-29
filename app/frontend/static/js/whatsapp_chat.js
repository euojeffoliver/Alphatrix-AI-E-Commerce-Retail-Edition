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
  const MAX_RECORDING_SECONDS = 90;
  let pendingFile = null;
  let pendingType = null; // "image" | "audio"
  let inactivityTimerId = null;
  let inactivityStartedAt = 0;

  // Gravacao de voz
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

  if (!fab || !drawer || !messagesEl || !form) return;

  // Minutos sem resposta ate oferecer um produto mais em conta; zero = a loja desligou
  const OFFER_SECONDS = Number(drawer.dataset.offerMinutes) * 60;
  // Leitura: espera o cliente parar de escrever. Resposta: tempo minimo mostrando "digitando..."
  const READ_WAIT_MS = Number(drawer.dataset.readWait) * 1000;
  const REPLY_WAIT_MS = Number(drawer.dataset.replyWait) * 1000;
  const MAX_HOLD_MS = 120000; // quem nunca para de escrever tambem e respondido
  const TURN_LIMITS = { chars: 4000, files: 8, parts: 30 }; // os mesmos do servidor
  let waiting = []; // o que o cliente mandou e a IA ainda nao leu
  let waitingSince = 0;
  let readTimer = null;
  let answering = false;
  const TEAM_LOOK_MS = 8000;
  let teamTimer = null;
  let lastTeamMessage = 0;
  let typingBubble = null;
  let chatNumber = 0; // muda no botao Nova: resposta da conversa antiga nao aparece na nova
  let sentOnLeave = false;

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
    receiving_schedule: "Agendamento de recebimento",
    delivery: "Agendamento de recebimento", // nome antigo, em conversas ja gravadas
    exchange: "Setor de Trocas",
    recruitment: "Recrutamento & Talentos",
    operation_info: `Atendimento ${BRAND_NAME}`,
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

  // Fontes e sugestoes de pesquisa do Google. O HTML dele fica preso em um iframe sem scripts.
  function webSourcesBlock({ sources = [], suggestions_html: suggestions = "" }) {
    const box = document.createElement("div");
    box.className = "wa-web-sources";
    const title = document.createElement("strong");
    title.textContent = "Pesquisado na internet:";
    box.appendChild(title);
    sources.forEach((source) => {
      if (!/^https?:\/\//i.test(source.url)) return;
      const link = document.createElement("a");
      link.href = source.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer nofollow";
      link.textContent = source.title;
      box.appendChild(link);
    });
    if (suggestions) {
      const frame = document.createElement("iframe");
      frame.title = "Sugestões de pesquisa do Google";
      frame.setAttribute("sandbox", "allow-popups allow-popups-to-escape-sandbox");
      frame.referrerPolicy = "no-referrer";
      frame.srcdoc = `<base target="_blank">${suggestions}`;
      box.appendChild(frame);
    }
    return box;
  }

  function calendarPart(tag, className, text = "") {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  }

  function calendarInput(type, value, placeholder = "", required = false) {
    const input = document.createElement("input");
    Object.assign(input, { type, className: "wa-cal-input", placeholder, value: value || "", required });
    return input;
  }

  /** Grade com os horarios livres do dia. */
  function slotPicker() {
    const grid = calendarPart("div", "wa-slot-grid");
    let chosen = null;

    const slotButton = (slot) => {
      const btn = calendarPart(
        "button",
        slot.available ? "wa-slot-btn" : "wa-slot-btn occupied",
        slot.available ? `${slot.time} - ${slot.end_time}` : `${slot.time} (Ocupado)`
      );
      btn.type = "button";
      btn.disabled = !slot.available;
      if (slot.available) {
        btn.addEventListener("click", () => {
          chosen = slot.time;
          grid.querySelectorAll(".wa-slot-btn").forEach((other) => other.classList.toggle("selected", other === btn));
        });
      }
      return btn;
    };
    const show = (slots) => {
      chosen = null;
      grid.replaceChildren(...(slots || []).map(slotButton));
    };
    const load = async (date) => {
      grid.textContent = "Carregando horários...";
      try {
        const resp = await fetch(`/api/v1/deliveries/slots?date=${encodeURIComponent(date)}`, {
          credentials: "same-origin",
        });
        show((await resp.json()).all_slots);
      } catch {
        grid.textContent = "Erro ao consultar agenda.";
      }
    };
    const lock = () => grid.querySelectorAll(".wa-slot-btn").forEach((btn) => { btn.disabled = true; });
    return { grid, show, load, lock, chosen: () => chosen };
  }

  async function scheduleReceiving(body) {
    const resp = await fetch("/api/v1/deliveries/schedule", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data?.error?.message || "Horário indisponível.");
    return data;
  }

  function renderReceivingCalendarWidget(widgetData, sessionId) {
    const draft = widgetData?.draft || {};
    const tomorrow = new Date(Date.now() + 86400000).toISOString().slice(0, 10);
    const date = calendarInput("date", widgetData?.date || tomorrow);
    const company = calendarInput("text", draft.company_name, "Nome da empresa responsável *", true);
    const driver = calendarInput("text", draft.driver_name, "Nome do entregador *", true);
    const quantity = calendarInput("text", draft.item_quantity, "Quantidade de itens/caixas (opcional, ex.: 15 caixas)");
    const email = calendarInput("email", draft.supplier_email, "E-mail para convite Google Calendar (opcional)");
    const slots = slotPicker();
    slots.show(widgetData?.all_slots);
    date.addEventListener("change", () => { if (date.value) slots.load(date.value); });

    const feedback = calendarPart("div", "wa-cal-feedback");
    const submit = calendarPart("button", "wa-cal-submit", "Confirmar Agendamento");
    submit.type = "button";
    submit.addEventListener("click", async () => {
      feedback.textContent = "";
      if (!slots.chosen()) {
        feedback.textContent = "Selecione um horário livre acima.";
        return;
      }
      if (!company.value.trim() || !driver.value.trim()) {
        feedback.textContent = "Informe o nome da empresa e o nome do entregador.";
        return;
      }
      submit.disabled = true;
      submit.textContent = "Agendando...";
      try {
        const data = await scheduleReceiving({
          session_id: sessionId || getSessionId(),
          target_date: date.value,
          slot_time: slots.chosen(),
          company_name: company.value.trim(),
          driver_name: driver.value.trim(),
          item_quantity: quantity.value.trim() || null,
          supplier_email: email.value.trim() || null,
        });
        submit.textContent = "Horário Confirmado";
        [company, driver, quantity, email, date].forEach((input) => { input.disabled = true; });
        slots.lock();
        appendBubble({ sender: "agent", text: data.confirmation_message, trace: ["receiving_schedule"] });
      } catch (err) {
        feedback.textContent = err.message;
        submit.disabled = false;
        submit.textContent = "Confirmar Agendamento";
      }
    });

    const dateRow = calendarPart("div", "wa-cal-field");
    dateRow.append(calendarPart("label", "", "Data da entrega"), date);
    const card = calendarPart("div", "wa-calendar-card");
    card.append(
      calendarPart("div", "wa-cal-title", "Calendário de Recebimento (de 2 em 2 horas)"),
      dateRow,
      calendarPart("div", "wa-cal-sublabel", "Escolha um horário livre (janela exclusiva de 2h):"),
      slots.grid,
      company,
      driver,
      quantity,
      email,
      calendarPart("div", "wa-nf-alert", "Obrigatório trazer a Nota Fiscal. Sem a nota a loja não consegue receber os produtos."),
      feedback,
      submit
    );
    messagesEl.appendChild(card);
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  /** Encomenda montada pelo codigo: ver o prazo e escrever o detalhe nao gasta IA. */
  function onRequestCard(p) {
    const { formatBRL, orderOnRequest } = window.AlphatrixStore;
    const quantity = calendarInput("number", "1");
    Object.assign(quantity, { id: "wa-request-qty", min: "1", max: "20" });
    const note = calendarPart("textarea", "wa-cal-input");
    Object.assign(note, { id: "wa-request-note", rows: 2, maxLength: 300, placeholder: "Ex.: tamanho 42, cor azul" });
    const field = (label, input) => {
      const caption = calendarPart("label", "", label);
      caption.htmlFor = input.id;
      const box = calendarPart("div", "wa-cal-field");
      box.append(caption, input);
      return box;
    };
    const feedback = calendarPart("div", "wa-cal-feedback");
    feedback.setAttribute("role", "status");
    const submit = calendarPart("button", "wa-cal-submit", "Encomendar e pagar");
    submit.type = "button";
    submit.addEventListener("click", async () => {
      const units = Number(quantity.value);
      if (!Number.isInteger(units) || units < 1 || units > 20) {
        feedback.textContent = "Escolha de 1 a 20 unidades.";
        return;
      }
      submit.disabled = true;
      feedback.textContent = "";
      try {
        await orderOnRequest(p.id, units, note.value.trim() || null);
      } catch (err) {
        feedback.textContent = err.message;
        submit.disabled = false;
      }
    });
    const card = calendarPart("div", "wa-calendar-card wa-on-request");
    card.append(
      calendarPart("div", "wa-cal-title", p.name),
      calendarPart("div", "wa-cal-sublabel", `${formatBRL(p.price)} cada`),
      calendarPart("div", "wa-cal-sublabel", `Prazo estimado: ${p.on_request_days || "a loja combina com você"}`),
      field("Quantidade", quantity),
      field("Tamanho, cor ou outro detalhe (opcional)", note),
      feedback,
      submit
    );
    return card;
  }

  /** Pagar a reserva e entrar na conta viram botao. So caminhos da propria loja, nunca um endereco qualquer. */
  function linkButton(body) {
    const found = body.textContent.match(/(?:https?:\/\/[^\s/]+)?(\/reservas\/RES-\d{8}-[A-Z0-9]{4,8}|\/produto\/[a-z0-9-]+\?encomendar=1|\/login)(?![\w/?-])/);
    if (!found) return null;
    const isLogin = found[1] === "/login";
    const text = body.textContent;
    const start = text.lastIndexOf("\n", found.index) + 1;
    const alone = text.slice(start).trim().endsWith(found[0]);
    // Linha so do link sai inteira; no meio da frase, fica "no botão abaixo"
    body.textContent = (alone ? text.slice(0, start) : text.replace(`em ${found[0]}`, "no botão abaixo").replace(found[0], "o botão abaixo")).trim();
    const link = document.createElement("a");
    link.className = "btn btn-primary wa-link-btn";
    link.href = isLogin ? `/login?next=${encodeURIComponent(window.location.pathname)}` : found[1];
    link.textContent = isLogin ? "Entrar ou criar conta" : found[1].startsWith("/produto/") ? "Encomendar" : "Pagar reserva";
    return link;
  }

  function appendBubble({ sender, text, trace, sources, handoffId, webSources }) {
    const bubble = document.createElement("div");
    bubble.className = `wa-bubble ${sender === "user" ? "user" : "agent"}`;

    if (sender !== "user" && trace && trace.length) {
      const badge = document.createElement("div");
      badge.className = handoffId ? "wa-trace wa-handoff-tag" : "wa-trace";
      badge.textContent = friendlyDepartment(trace, handoffId);
      bubble.appendChild(badge);
    }

    const body = document.createElement("div");
    // Resposta com fonte da internet aparece exatamente como veio (regra do Google)
    body.textContent = sender === "user" || webSources ? text : cleanChatText(text);
    const link = sender === "user" || webSources ? null : linkButton(body);
    bubble.appendChild(body);
    if (link) bubble.appendChild(link);
    if (webSources) bubble.appendChild(webSourcesBlock(webSources));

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
        "Como posso ajudar você hoje? Posso consultar preços e estoque, adicionar itens ao seu carrinho, reservar produtos para retirar na loja ou receber em casa, agendar entregas ou ajudar com trocas.",
    });
  }

  /** Com um atendimento aberto, a resposta da pessoa chega sem o cliente escrever de novo. */
  function watchTeam(on) {
    clearInterval(teamTimer);
    teamTimer = on ? setInterval(showTeamReplies, TEAM_LOOK_MS) : null;
  }

  async function showTeamReplies() {
    const sid = getSessionId();
    if (!sid || document.hidden || answering) return;
    try {
      const resp = await fetch(`/api/v1/chat/sessions/${encodeURIComponent(sid)}`, { credentials: "same-origin" });
      if (!resp.ok || sid !== getSessionId()) return;
      const data = await resp.json();
      const fresh = data.messages.filter((m) => m.sender === "human" && m.id > lastTeamMessage);
      fresh.forEach((m) => appendBubble({ sender: "agent", text: m.content, trace: ["human_handoff"] }));
      if (fresh.length) {
        lastTeamMessage = fresh[fresh.length - 1].id;
        clearInactivityTimer();
        if (!drawer.classList.contains("open")) fab.classList.add("wa-fab-alert");
      }
      if (data.status !== "escalated") watchTeam(false);
    } catch {
      /* tenta na proxima volta */
    }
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
      lastTeamMessage = Math.max(0, ...(data.messages || []).map((m) => m.id));
      watchTeam(data.status === "escalated");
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
    if (!sessionId || !OFFER_SECONDS) return;
    // Uma oferta basta, e com atendente na conversa nao ha oferta
    if (intent === "commercial_downsell" || intent === "inactivity_downsell" || intent === "security_guardrail") {
      return;
    }
    inactivityStartedAt = Date.now();
    inactivityTimerId = setTimeout(async () => {
      inactivityTimerId = null;
      const activeSid = getSessionId();
      if (!activeSid || activeSid !== sessionId) return;
      // O servidor aceita ate uma hora, e o computador pode ter ficado suspenso
      const idleSeconds = Math.min(3600, Math.max(OFFER_SECONDS, Math.round((Date.now() - inactivityStartedAt) / 1000)));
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
        /* sem internet: a oferta automatica fica para a proxima */
      }
    }, OFFER_SECONDS * 1000);
  }

  /** O numero da conversa nasce aqui: quem sai da pagina no meio da espera encontra a resposta ao voltar. */
  function ensureSessionId() {
    if (!getSessionId()) {
      const bytes = crypto.getRandomValues(new Uint8Array(18));
      setSessionId(`wa-${btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_")}`);
    }
    return getSessionId();
  }

  function readAfter(ms) {
    clearTimeout(readTimer);
    const left = waitingSince + MAX_HOLD_MS - Date.now();
    readTimer = setTimeout(answerWaiting, Math.max(0, Math.min(ms, left)));
  }

  /** O cliente ainda esta escrevendo ou gravando: recomeca a espera do que ja foi mandado. */
  function holdMore(ms = READ_WAIT_MS) {
    if (waiting.length && readTimer !== null) readAfter(ms);
  }

  function hold(part, now = false) {
    clearInactivityTimer();
    if (!waiting.length) waitingSince = Date.now();
    waiting.push(part);
    if (typingBubble) messagesEl.appendChild(typingBubble);
    readAfter(now ? 0 : READ_WAIT_MS);
  }

  function takeWaiting() {
    const taken = [];
    let chars = 0;
    let files = 0;
    while (waiting.length) {
      chars += waiting[0].text.length;
      files += waiting[0].file ? 1 : 0;
      if (taken.length && (chars > TURN_LIMITS.chars || files > TURN_LIMITS.files || taken.length >= TURN_LIMITS.parts)) break;
      taken.push(waiting.shift());
    }
    waitingSince = Date.now();
    return taken;
  }

  function turnBody(parts, withFiles = true) {
    const body = new FormData();
    body.append("session_id", ensureSessionId());
    body.append("parts", JSON.stringify(parts.map(({ kind, text }) => ({ kind, text }))));
    if (withFiles) parts.forEach((part) => part.file && body.append("files", part.file));
    return body;
  }

  function showTyping() {
    typingBubble = document.createElement("div");
    typingBubble.className = "wa-bubble agent wa-typing";
    typingBubble.setAttribute("role", "status");
    typingBubble.textContent = "digitando...";
    messagesEl.appendChild(typingBubble);
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function hideTyping() {
    typingBubble?.remove();
    typingBubble = null;
  }

  /** Uma resposta so para tudo o que chegou ate agora. */
  async function answerWaiting() {
    readTimer = null;
    if (answering || !waiting.length) return;
    answering = true;
    const chat = chatNumber;
    const readyAt = Date.now() + REPLY_WAIT_MS;
    const parts = takeWaiting();
    showTyping();
    try {
      const resp = await fetch("/api/v1/chat/turn", { method: "POST", credentials: "same-origin", body: turnBody(parts) });
      const data = await resp.json();
      if (!resp.ok) throw new Error(formatWaChatError(data, "Erro ao comunicar com os agentes"));
      while (chat === chatNumber && Date.now() < readyAt) {
        await new Promise((done) => setTimeout(done, 200));
      }
      if (chat !== chatNumber) return;
      hideTyping();
      parts.filter((part) => part.kind === "audio").forEach((part, n) => {
        if (data.transcripts[n]) part.label.textContent = `Áudio transcrito: ${data.transcripts[n]}`;
      });
      const reply = data.chat;
      if (reply.requires_human_handoff) watchTeam(true);
      // Com uma pessoa atendendo, a mensagem foi entregue a ela e quem responde e ela
      if (reply.execution_status === "paused_for_human") return;
      appendBubble({
        sender: "agent",
        text: reply.response,
        trace: reply.agent_trace,
        sources: reply.rag_sources,
        handoffId: reply.handoff_id,
        webSources: reply.ui_widget === "web_sources" ? reply.widget_data : null,
      });
      if (reply.ui_widget === "receiving_calendar" && reply.widget_data) {
        renderReceivingCalendarWidget(reply.widget_data, reply.session_id);
      }
      if (!waiting.length) scheduleInactivityDownsell(reply.session_id, reply.intent);
      if (typeof window.alphatrixRefreshCart === "function") window.alphatrixRefreshCart();
    } catch (err) {
      if (chat === chatNumber) {
        appendBubble({ sender: "agent", trace: ["erro"], text: `Não foi possível concluir sua solicitação: ${err.message}` });
      }
    } finally {
      hideTyping();
      answering = false;
      // O que chegou durante a resposta e ja passou da espera
      if (waiting.length && readTimer === null) answerWaiting();
    }
  }

  // Quem sai da pagina antes de a IA ler nao perde o que escreveu; arquivo nao cabe neste envio
  window.addEventListener("pagehide", () => {
    if (!waiting.length) return;
    clearTimeout(readTimer);
    readTimer = null;
    fetch("/api/v1/chat/turn", { method: "POST", credentials: "same-origin", keepalive: true, body: turnBody(takeWaiting(), false) }).catch(() => {});
    waiting = [];
    sentOnLeave = true;
  });
  window.addEventListener("pageshow", (e) => {
    if (e.persisted && sentOnLeave) historyReady = loadPersistedHistory();
    sentOnLeave = false;
  });

  /** Botao da loja (`now`) ja e a pergunta inteira: nao espera por mais mensagens. */
  async function sendMessage(overrideText = null, now = false) {
    const text = (overrideText !== null ? overrideText : textInput.value).trim();
    const file = pendingFile;
    if (!text && !file) return;
    if (overrideText === null || file) textInput.value = "";
    clearPendingMedia();
    // O historico limpa a tela quando chega
    await historyReady;
    appendBubble({ sender: "user", text: file ? `📷 [Imagem: ${file.name}]${text ? " " + text : ""}` : text });
    hold({ kind: file ? "image" : "text", text, file }, now);
  }

  let historyLoaded = false;
  let historyReady = Promise.resolve();
  function openDrawer() {
    drawer.classList.add("open");
    fab.classList.remove("wa-fab-alert");
    if (!historyLoaded) {
      historyLoaded = true;
      historyReady = loadPersistedHistory();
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
    clearTimeout(readTimer);
    readTimer = null;
    waiting = [];
    chatNumber += 1;
    localStorage.removeItem(SESSION_KEY);
    watchTeam(false);
    clearPendingMedia();
    appendWelcome();
  });

  // Voltou a digitar: a contagem recomeca
  textInput?.addEventListener("input", () => {
    holdMore();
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
    // O comeco do arquivo diz o formato real; Chrome, Firefox e Safari gravam em formatos diferentes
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
      /* fica com o formato que o gravador informou */
    }
    const clean = (fallbackMime || "audio/webm").split(";")[0].trim().toLowerCase();
    if (clean.includes("ogg")) return { mime: "audio/ogg", ext: ".ogg" };
    if (clean.includes("mp4") || clean.includes("m4a")) return { mime: "audio/mp4", ext: ".m4a" };
    if (clean.includes("wav")) return { mime: "audio/wav", ext: ".wav" };
    if (clean.includes("mpeg")) return { mime: "audio/mpeg", ext: ".mp3" };
    return { mime: clean || "audio/webm", ext: fallbackExt || ".webm" };
  }

  async function sendRecordedAudio(blob, fallbackMime, fallbackExt, durationSec) {
    const detected = await detectRecordedFormat(blob, fallbackMime || blob.type, fallbackExt);
    const file = new File([blob], `mensagem_voz${detected.ext}`, { type: detected.mime });
    await historyReady;

    // O texto da bolha vira a transcricao quando a resposta chega
    const bubble = document.createElement("div");
    bubble.className = "wa-bubble user";
    const label = document.createElement("div");
    label.textContent = `Áudio gravado (${formatRecTime(durationSec)})`;
    bubble.appendChild(label);
    messagesEl.appendChild(bubble);
    messagesEl.scrollTop = messagesEl.scrollHeight;
    hold({ kind: "audio", text: "", file, label });
  }

  const sayInChat = (text) => appendBubble({ sender: "agent", trace: ["orchestrator"], text });
  const isRecording = () => Boolean(mediaRecorder && mediaRecorder.state === "recording");

  function stopAndSend() {
    recordingCancelled = false;
    mediaRecorder.stop();
  }

  /** O gravador parou: envia o audio, a nao ser que a pessoa tenha cancelado ou gravado quase nada. */
  async function finishRecording(chosen) {
    const seconds = Math.max(1, recordingSeconds);
    const chunks = recordedChunks.slice();
    const wasCancelled = recordingCancelled;
    const chunkMime = chunks.find((chunk) => chunk && chunk.type)?.type;
    const mime = mediaRecorder?.mimeType || chunkMime || chosen.mimeType || "audio/webm";
    mediaRecorder = null;
    recordedChunks = [];
    stopMicStream();

    // Sem audio novo, o que ja estava escrito volta a contar a espera normal
    holdMore();
    if (wasCancelled) return;
    const blob = new Blob(chunks, { type: mime });
    if (!blob.size || blob.size < 200) {
      sayInChat("A gravação ficou muito curta. Clique no microfone, fale sua dúvida com calma e clique em parar para enviar.");
      return;
    }
    await sendRecordedAudio(blob, mime, chosen.ext, seconds);
  }

  function showRecordingBar() {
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
  }

  function countRecordingSecond() {
    recordingSeconds += 1;
    if (mediaLabel) {
      mediaLabel.textContent = `Gravando áudio ${formatRecTime(recordingSeconds)} — clique em ⏹️ para enviar`;
    }
    if (recordingSeconds >= MAX_RECORDING_SECONDS && isRecording()) stopAndSend();
  }

  function startRecorder(stream) {
    const chosen = pickRecorderMime();
    activeMicStream = stream;
    mediaRecorder = chosen.mimeType ? new MediaRecorder(stream, { mimeType: chosen.mimeType }) : new MediaRecorder(stream);
    recordedChunks = [];
    recordingCancelled = false;
    recordingSeconds = 0;
    mediaRecorder.addEventListener("dataavailable", (e) => {
      if (e.data && e.data.size > 0) recordedChunks.push(e.data);
    });
    mediaRecorder.addEventListener("stop", () => finishRecording(chosen));
    mediaRecorder.start(250);
    holdMore(MAX_HOLD_MS);
    showRecordingBar();
    recordingTimerId = setInterval(countRecordingSecond, 1000);
  }

  function microphoneError(err) {
    if (["NotAllowedError", "PermissionDeniedError"].includes(err?.name)) {
      return "Permissão de microfone negada no navegador. Libere o acesso ao microfone no cadeado da barra de endereço e tente novamente.";
    }
    if (["NotFoundError", "DevicesNotFoundError"].includes(err?.name)) {
      return "Nenhum microfone foi detectado neste dispositivo. Você pode continuar digitando sua mensagem normalmente.";
    }
    return "Não foi possível ativar o microfone agora. Verifique a permissão do navegador e tente novamente.";
  }

  async function toggleVoiceRecording() {
    if (isRecording()) {
      stopAndSend();
      return;
    }
    if (isRequestingMic) return;
    if (typeof navigator.mediaDevices?.getUserMedia !== "function" || typeof MediaRecorder === "undefined") {
      sayInChat("Seu navegador não liberou o microfone nesta página. Verifique se está usando um navegador atualizado com permissão de microfone ou digite sua mensagem normalmente.");
      return;
    }
    clearInactivityTimer();
    clearPendingMedia();
    isRequestingMic = true;
    try {
      startRecorder(await navigator.mediaDevices.getUserMedia({ audio: true }));
    } catch (err) {
      stopMicStream();
      sayInChat(microphoneError(err));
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
      if (prompt) sendMessage(prompt, true);
    });
  });

  window.alphatrixOpenOnRequest = async function (productId) {
    openDrawer();
    // O historico limpa a tela quando chega
    await historyReady;
    messagesEl.querySelector(".wa-on-request")?.remove();
    try {
      const p = await window.AlphatrixStore.apiJson(`/api/v1/products/${productId}`);
      if (!p.available_on_request) {
        appendBubble({ sender: "agent", text: `${p.name} voltou ao estoque. Atualize a página para comprar.` });
        return;
      }
      appendBubble({
        sender: "agent",
        text:
          `${p.name} está sem estoque, mas a loja vende sob encomenda. Você paga pelo site e a loja busca com o ` +
          "fornecedor. Se ele não tiver, devolvemos o valor.",
      });
      messagesEl.appendChild(onRequestCard(p));
      messagesEl.scrollTop = messagesEl.scrollHeight;
    } catch (err) {
      appendBubble({ sender: "agent", text: err.message });
    }
  };

  window.alphatrixOpenChatWithPrompt = function (prompt) {
    openDrawer();
    sendMessage(prompt, true);
  };
})();
