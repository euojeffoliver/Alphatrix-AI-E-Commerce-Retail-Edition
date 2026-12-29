/* Abas de integracoes: WhatsApp, quem recebe avisos, entregadores, Mercado Pago, Google Agenda e 2FA. */
(function () {
  "use strict";

  const A = window.AlphatrixAdmin;
  if (!A) return;

  const { adminApi, note, renderTableMessage, triggerRecoveryFileDownload } = A;

  const API = "/api/v1/admin/integrations";
  const RED = "var(--danger)";
  const BLUE = "var(--ax-blue)";
  const GRAY = "var(--muted)";

  const byId = (id) => document.getElementById(id);
  const valueOf = (id) => byId(id)?.value.trim() || null;
  const setText = (id, text) => { if (byId(id)) byId(id).textContent = text; };
  const setHidden = (id, hidden) => { if (byId(id)) byId(id).hidden = hidden; };
  const setPill = (id, kind, text) => {
    if (byId(id)) byId(id).className = `status-pill ${kind}`;
    setText(id, text);
  };

  let wuzapiPollTimer = null;
  let settingsOpen = false;
  // O QR Code so aparece depois do clique em "Gerar QR Code"
  let qrRequested = false;

  function syncWuzapiPolling(shouldPoll) {
    if (shouldPoll && !wuzapiPollTimer) {
      wuzapiPollTimer = window.setInterval(async () => {
        try {
          const st = await adminApi("/api/v1/admin/integrations/wuzapi/status");
          await loadIntegrationsPanel();
          if (st.logged_in) {
            note("wuzapi-feedback", "WhatsApp conectado e pareado com sucesso!");
          }
        } catch {
          /* tenta na proxima volta */
        }
      }, 2500);
    } else if (!shouldPoll && wuzapiPollTimer) {
      window.clearInterval(wuzapiPollTimer);
      wuzapiPollTimer = null;
    }
  }

  /** Cartoes protegidos por 2FA: o mesmo codigo libera todos. Ver templates/admin/_lock.html. */
  function lockCards() {
    return [...document.querySelectorAll("[data-lock-card]")].map((card) => {
      const parts = {};
      card.querySelectorAll("[data-lock]").forEach((node) => { parts[node.dataset.lock] = node; });
      return parts;
    });
  }

  function closeLockForm(card) {
    card.form.hidden = true;
    card.open.hidden = false;
    card.code.value = "";
    card.feedback.textContent = "";
  }

  function renderLocks(unlocked) {
    lockCards().forEach((card) => {
      card.stage.classList.toggle("is-locked", !unlocked);
      card.content.classList.toggle("ax-dev-blur-content", !unlocked);
      card.content.toggleAttribute("inert", !unlocked);
      card.overlay.hidden = unlocked;
      card.relock.hidden = !unlocked;
      card.pill.className = `status-pill ${unlocked ? "approved" : "pending"}`;
      card.pill.textContent = unlocked ? "2FA Liberado" : "Protegido por 2FA";
      if (unlocked) closeLockForm(card);
    });
  }

  function initLocks() {
    const api = "/api/v1/admin/integrations/mercadopago/2fa";
    lockCards().forEach((card) => {
      card.open.addEventListener("click", () => {
        card.open.hidden = true;
        card.form.hidden = false;
        card.code.focus();
      });
      card.cancel.addEventListener("click", () => closeLockForm(card));
      card.form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const code = card.code.value.trim();
        if (!code) return;
        card.submit.disabled = true;
        card.feedback.textContent = "";
        try {
          await adminApi(`${api}/unlock`, { method: "POST", body: JSON.stringify({ code }) });
          await loadIntegrationsPanel();
        } catch (err) {
          card.feedback.style.color = "var(--danger)";
          card.feedback.textContent = err.message;
        } finally {
          card.submit.disabled = false;
        }
      });
      card.relock.addEventListener("click", async () => {
        await adminApi(`${api}/lock`, { method: "POST" });
        await loadIntegrationsPanel();
      });
    });
  }

  function renderSimulator(mp, simulated) {
    if (!byId("mp-sim-form")) return;
    const allowed = mp.local_sandbox_allowed !== false;
    const active = simulated && Boolean(mp.checkout_enabled);
    const replacesReal = Boolean(mp.connected && !simulated);
    byId("mp-sim-pill").className = `status-pill ${active ? "packing" : "pickup"}`;
    byId("mp-sim-pill").textContent = active ? "Em uso" : "Desligada";
    byId("mp-sim-state").textContent = active ? "Em uso na loja agora" : "Desligada";
    byId("mp-sim-real").textContent = replacesReal
      ? "Será desligada quando o teste começar. Depois, é preciso conectá-la de novo."
      : active ? "Desligada durante o teste" : "Nenhuma conectada";
    // Na loja publicada nao ha o que liberar: some a janela e fica so a explicacao
    byId("mp-sim-unavailable").hidden = allowed;
    byId("mp-sim-2fa-stage").hidden = !allowed;
    if (!allowed) byId("mp-sim-2fa-lock-pill").parentElement.hidden = true;
    byId("mp-local-sandbox-btn").hidden = active;
    byId("mp-sim-stop-btn").hidden = !active;
    byId("mp-local-sandbox-btn").dataset.confirm = replacesReal
      ? "A conta real é desligada e a loja para de receber de verdade durante o teste."
      : "A loja passa a usar pagamentos de mentira. Ninguém é cobrado.";
  }

  const MP_MODES = {
    production_token: "Produção Real (Access Token + Public Key)",
    oauth_production: "Produção Real (OAuth2 Oficial)",
    sandbox_token: "Sandbox (Access Token de Teste)",
    oauth_sandbox: "Sandbox (OAuth2 de Teste)",
  };

  function publicKeyText(mp) {
    if (mp.stepup_2fa_unlocked && mp.public_key) return mp.public_key;
    if (mp.public_key_masked) return `${mp.public_key_masked} (desbloqueie 2FA para exibir)`;
    return "Não informada (opcional no Checkout Pro)";
  }

  function renderMpAccount(mp, connected) {
    setPill(
      "mp-status-pill",
      connected ? "approved" : "pickup",
      !connected ? "Desconectada" : mp.sandbox_enabled ? "Sandbox ativo" : "Produção ativa"
    );
    const account = mp.collector_nickname || mp.collector_email || mp.mp_user_id || "Conta Mercado Pago";
    setText("mp-collector-label", connected ? account : "Nenhuma conta conectada");
    const mode = `${MP_MODES[mp.connection_mode] || mp.connection_mode} · /checkout ${mp.checkout_enabled ? "ativo" : "pausado"}`;
    setText("mp-mode-label", connected ? mode : "Não conectado");
    setText("mp-public-key-label", connected ? publicKeyText(mp) : "—");
    const token = connected && mp.access_token_masked ? "salvo" : "—";
    const webhook = mp.has_webhook_secret ? "Configurado" : "Não configurado";
    setText("mp-secrets-meta-label", `Token: ${token} · Webhook x-signature: ${webhook}`);
    setText("mp-webhook-url-label", `${window.location.origin}/api/v1/webhooks/mercadopago`);
  }

  function renderMpControls(mp, connected) {
    setHidden("mp-manual-token-box", mp.manual_token_allowed === false);
    setHidden("mp-oauth-connect-btn", !mp.oauth_configured);
    setHidden("mp-disconnect-btn", !connected);
    setHidden("mp-settings-box", !connected);
    const sandbox = byId("mp-sandbox-toggle");
    if (sandbox) {
      sandbox.checked = Boolean(mp.sandbox_enabled);
      sandbox.dataset.saved = String(Boolean(mp.sandbox_enabled));
    }
    const checkout = byId("mp-checkout-toggle");
    if (checkout) checkout.checked = Boolean(mp.checkout_enabled);
  }

  function renderMpPendingChange(change) {
    setHidden("mp-pending-change", !change);
    if (!change) return;
    const when = new Date(change.effective_at).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" });
    setText("mp-pending-change-text", change.waiting_owner_alert
      ? `A conta ${change.new_account} só começa a receber 24 horas depois que o dono for avisado. O aviso ainda não foi enviado; tentamos de novo a cada 5 minutos.`
      : `A conta ${change.new_account} começa a receber em ${when}. Até lá, os pagamentos continuam em ${change.previous_account}.`);
  }

  function renderMpNotes(mp, connected) {
    const notes = [];
    if (mp.last_error) notes.push(mp.last_error);
    if (mp.should_reconnect_with_oauth) {
      notes.push("Reconecte com o botão Entrar com Mercado Pago para deixar de usar o token colado. Com a mesma conta, a mudança é imediata e as vendas não param.");
    }
    if (connected && !mp.owner_alert_configured) {
      notes.push("O e-mail do dono não está configurado no servidor, então ele não recebe alertas sobre esta conta.");
    }
    setText("mp-security-note", notes.join(" "));
    setHidden("mp-security-note", notes.length === 0);
  }

  /** Volta do login do Mercado Pago: o resultado chega no endereco da pagina. */
  function renderMpReturn(mp) {
    const params = new URLSearchParams(window.location.search);
    if (params.get("mp") === "connected") {
      note("mp-feedback", mp.sandbox_enabled
        ? "Conta Mercado Pago vinculada em modo Sandbox!"
        : "Conta Mercado Pago vinculada em modo Produção Real!");
    } else if (params.get("mp_error")) {
      note("mp-feedback", `Falha na autenticação Mercado Pago: ${params.get("mp_error")}`, RED);
    }
  }

  function renderMercadoPago(mp) {
    renderLocks(Boolean(mp.stepup_2fa_unlocked));
    // A conta simulada tem a propria aba: aqui ela conta como "sem conta real"
    const simulated = Boolean(mp.connected && mp.connection_mode === "local_sandbox");
    const connected = Boolean(mp.connected && !simulated);
    renderSimulator(mp, simulated);
    renderMpAccount(mp, connected);
    renderMpControls(mp, connected);
    renderMpPendingChange(mp.pending_change);
    renderMpNotes(mp, connected);
    renderMpReturn(mp);
  }

  function renderWuzapiFields(w) {
    const hint = (id, text) => { if (byId(id)) byId(id).placeholder = text; };
    const url = byId("wuzapi-base-url");
    if (url && w.base_url && document.activeElement !== url) url.value = w.base_url;
    if (w.has_admin_token) hint("wuzapi-admin-token", "Configurado no servidor (.env)");
    if (w.has_user_token) hint("wuzapi-user-token", `Salvo (${w.user_token_masked || "****"})`);
    if (w.has_webhook_secret) hint("wuzapi-webhook-secret", "Segredo salvo (automático)");
    const webhook = byId("wuzapi-webhook-url");
    if (webhook) webhook.value = `${window.location.origin}/api/v1/webhooks/wuzapi`;
  }

  function renderWuzapiState(w) {
    const ready = w.configured || w.has_admin_token;
    if (w.logged_in) {
      setPill("wuzapi-status-pill", "approved", `Pareado (${w.phone_jid || "WhatsApp ativo"})`);
    } else {
      const waiting = ready ? "Pronto para conectar" : "Configure no avançado ou inicie Wuzapi";
      setPill(
        "wuzapi-status-pill",
        ready ? "packing" : "pickup",
        w.connected && qrRequested ? "Aguardando leitura do QR Code" : waiting
      );
    }
    setHidden("wuzapi-disconnect-btn", !w.connected && !w.logged_in);
    if (w.last_error && !w.logged_in && !byId("wuzapi-feedback")?.textContent) {
      note("wuzapi-feedback", `Último aviso Wuzapi: ${w.last_error}`, RED);
    }
  }

  function renderWuzapiQr(w) {
    const box = byId("wuzapi-qr-box");
    const img = byId("wuzapi-qr-img");
    if (box && img) {
      const visible = Boolean(qrRequested && w.qr_data_uri && !w.logged_in);
      if (visible) img.src = w.qr_data_uri;
      box.hidden = !visible;
    }
    if (w.logged_in) qrRequested = false;
    syncWuzapiPolling(Boolean(qrRequested && w.connected && !w.logged_in));
  }

  function renderWuzapi(w) {
    renderWuzapiFields(w);
    renderWuzapiState(w);
    // Nao sobrescreve o que a pessoa esta mudando agora
    if (!byId("wuzapi-ai-form")?.contains(document.activeElement)) fillConversation(w);
    renderWuzapiQr(w);
  }

  const SECTORS = [
    ["sales_reservation", "Vendas"],
    ["exchange", "Trocas"],
    ["delivery_manager", "Gestor de Entregas"],
    ["human_handoff", "Atendimento Humano"],
  ];

  /** Aviso quando algum setor ainda nao tem quem receba. */
  function renderSectorWarning(staff, w) {
    const jid = w.phone_jid || "";
    const paired = jid.endsWith("@s.whatsapp.net") ? jid.split("@")[0].split(":")[0] : "";
    const covered = new Set(staff.filter((rec) => rec.is_active).map((rec) => rec.event_type));
    const missing = SECTORS.filter(([sector]) => !covered.has(sector)).map(([, label]) => label).join(", ");
    const canUsePaired = Boolean(w.logged_in && paired);
    const banner = byId("recipients-warning-banner");
    if (banner && byId("recipients-warning-text")) {
      banner.hidden = !missing;
      banner.style.display = missing ? "flex" : "none";
      setHidden("recipients-autofill-btn", !(missing && canUsePaired));
      if (missing) {
        setText("recipients-warning-text", canUsePaired
          ? `Setores sem destinatário próprio (${missing}). Enquanto você não cadastrar números específicos abaixo, os avisos irão automaticamente para o WhatsApp conectado (${paired}).`
          : `Setores sem destinatário ativo: ${missing}. Cadastre pelo menos um número abaixo para receber os avisos no WhatsApp.`);
      }
    }
    const phone = byId("recipient-phone");
    if (phone && paired && !phone.value) phone.placeholder = `Ex.: ${paired}`;
  }

  function textCell(text) {
    const td = document.createElement("td");
    td.textContent = text;
    return td;
  }

  function recipientButton(label, kind, confirm, request) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `admin-btn admin-btn-${kind}`;
    btn.style.padding = "5px 10px";
    btn.style.fontSize = "0.78rem";
    btn.textContent = label;
    btn.dataset.confirm = confirm;
    btn.addEventListener("click", async () => {
      await request();
      await loadIntegrationsPanel();
    });
    return btn;
  }

  /** Nome, telefone, situacao e botoes: iguais para responsaveis e entregadores. */
  function recipientCells(rec) {
    const url = `${API}/recipients/${rec.id}`;
    const status = document.createElement("td");
    const pill = document.createElement("span");
    pill.className = `status-pill ${rec.is_active ? "approved" : "pickup"}`;
    pill.textContent = rec.is_active ? "Ativo" : "Pausado";
    status.appendChild(pill);
    const actions = document.createElement("td");
    actions.className = "admin-cell-actions";
    actions.append(
      recipientButton(
        rec.is_active ? "Pausar" : "Ativar",
        "ghost",
        `${rec.recipient_name} ${rec.is_active ? "deixa de receber" : "volta a receber"} os avisos no WhatsApp.`,
        () => adminApi(`${url}/toggle`, { method: "PATCH" })
      ),
      recipientButton(
        "Remover",
        "danger",
        `${rec.recipient_name} sai da lista e deixa de receber os avisos.`,
        () => adminApi(url, { method: "DELETE" })
      )
    );
    return [textCell(rec.recipient_name), textCell(rec.whatsapp_phone), status, actions];
  }

  function fillRows(tbodyId, items, cellsOf, emptyText, columns = 5) {
    const tbody = byId(tbodyId);
    if (!tbody) return;
    if (!items.length) {
      renderTableMessage(tbody, emptyText, GRAY, columns);
      return;
    }
    tbody.replaceChildren(...items.map((item) => {
      const tr = document.createElement("tr");
      tr.append(...cellsOf(item));
      return tr;
    }));
  }

  function renderRecipients(staff, couriers) {
    fillRows(
      "recipients-tbody",
      staff,
      (rec) => [textCell(rec.event_label || rec.event_type), ...recipientCells(rec)],
      "Nenhum responsável cadastrado. Adicione acima quem recebe reservas, trocas e agendamentos."
    );
    const add = byId("courier-submit-btn");
    if (add) add.disabled = couriers.length >= 3;
    fillRows("couriers-tbody", couriers, recipientCells, "Nenhum entregador cadastrado ainda (máximo 3).", 4);
  }

  const DISPATCH_STATUS = {
    sent: "Enviado",
    pending_retry: "Vai tentar de novo",
    failed: "Falhou",
    logged_only: "Não enviado",
  };

  function dispatchStatus(log) {
    if (log.status === "pending_retry") {
      if (log.provider === "waiting_opening") return "Espera a loja abrir";
      if (!log.error_message) return "Na fila";
    }
    return DISPATCH_STATUS[log.status] || log.status;
  }

  function dispatchCells(log) {
    const result = textCell(log.error_message || (log.status === "sent" ? "Entregue ao Wuzapi" : "-"));
    result.style.fontSize = "0.78rem";
    result.style.color = log.error_message ? RED : "var(--success)";
    return [
      textCell(log.event_type),
      textCell(log.reference_code || "-"),
      textCell(`${log.recipient_name}${log.recipient_phone ? ` (${log.recipient_phone})` : ""}`),
      textCell(dispatchStatus(log)),
      result,
    ];
  }

  async function loadReservationTtl() {
    try {
      const config = await adminApi("/api/v1/store/config");
      const input = byId("reservation-ttl-minutes-input");
      if (input && document.activeElement !== input && config.reservation_ttl_minutes) {
        input.value = String(config.reservation_ttl_minutes);
      }
    } catch {
      /* mantem o valor que veio com a pagina */
    }
  }

  async function loadTwoFactorStatus() {
    try {
      const status = await adminApi("/api/v1/auth/2fa/status");
      setPill(
        "admin-2fa-status-pill",
        status.totp_verified ? "approved" : "pending",
        status.totp_verified ? "2FA Ativo" : "2FA Pendente"
      );
      setText(
        "admin-2fa-status-meta",
        `Chaves de recuperação restantes no seu arquivo .txt: ${status.remaining_recovery_codes ?? 0}.`
      );
    } catch {
      /* ignora caso a sessao ainda nao esteja completa */
    }
  }

  async function loadIntegrationsPanel() {
    // Fica atras da porta de Configuracoes, e so o administrador le
    if (!settingsOpen || !byId("tab-btn-integrations")) return;
    try {
      const data = await adminApi(`${API}/status`);
      const mp = data.mercadopago || {};
      const w = data.wuzapi || {};
      const recipients = data.recipients || [];
      const couriers = recipients.filter((rec) => rec.event_type === "courier");
      const staff = recipients.filter((rec) => rec.event_type !== "courier");

      setText("tab-integrations-count", String((w.logged_in ? 1 : 0) + (mp.connected ? 1 : 0)));
      renderMercadoPago(mp);
      renderWuzapi(w);
      renderSectorWarning(staff, w);
      renderRecipients(staff, couriers);
      fillRows("dispatch-logs-tbody", data.dispatch_logs || [], dispatchCells, "Nenhum disparo registrado ainda.");
      await loadReservationTtl();
      await loadTwoFactorStatus();
    } catch {
      /* erro de autenticacao tratado pelo servidor */
    }
  }

  function fillConversation(w) {
    const enabled = document.getElementById("wuzapi-ai-replies");
    if (!enabled || !w.conversation) return;
    enabled.checked = w.ai_replies !== false;
    window.AlphatrixAdmin.ui.conversation.fill("wuzapi", w.conversation);
    document.getElementById("wuzapi-ai-options").hidden = !enabled.checked;
  }

  function saveConversation(e) {
    e.preventDefault();
    const { run, send, conversation } = window.AlphatrixAdmin.ui;
    const enabled = document.getElementById("wuzapi-ai-replies").checked;
    const body = { enabled, ...conversation.read("wuzapi") };
    run(e.submitter, "wuzapi-ai-feedback", () => send("/api/v1/admin/integrations/wuzapi/conversation", "PUT", body),
      enabled ? "Atendimento salvo." : "A IA não responde mais neste WhatsApp.");
  }

  /** Faz a acao e mostra o erro no aviso do cartao. `btn` fica travado enquanto ela roda. */
  async function attempt(feedbackId, action, btn = null) {
    if (btn) btn.disabled = true;
    try {
      await action();
    } catch (err) {
      note(feedbackId, err.message, RED);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  const onClick = (id, action) => byId(id)?.addEventListener("click", action);
  const onSubmit = (id, action) => byId(id)?.addEventListener("submit", (e) => {
    e.preventDefault();
    return action(e);
  });
  const post = (path, body) =>
    adminApi(`${API}/${path}`, { method: "POST", ...(body ? { body: JSON.stringify(body) } : {}) });

  function syncMpEnvPlaceholders() {
    const sandbox = byId("mp-token-env-select")?.value === "sandbox";
    ["mp-token-input", "mp-public-key-input"].forEach((id) => {
      if (byId(id)) byId(id).placeholder = sandbox ? "APP_USR-... (ambiente Teste)" : "APP_USR-...";
    });
    setText("mp-token-submit-btn", sandbox
      ? "Salvar Credenciais de Teste (Sandbox)"
      : "Salvar Credenciais Reais e Ativar Produção");
  }

  async function openMpLogin() {
    setText("mp-feedback", "");
    await attempt("mp-feedback", async () => {
      const env = byId("mp-token-env-select");
      const sandbox = env ? env.value === "sandbox" : Boolean(byId("mp-sandbox-toggle")?.checked);
      const res = await adminApi(
        `${API}/mercadopago/authorize?return_to=${encodeURIComponent("/admin")}&sandbox=${sandbox}`
      );
      window.location.href = res.authorize_url;
    });
  }

  async function cancelMpChange(e) {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await post("mercadopago/account-change/cancel");
      await loadIntegrationsPanel();
    } catch (err) {
      setText("mp-pending-change-text", err.message);
    } finally {
      btn.disabled = false;
    }
  }

  async function switchSimulator(e) {
    const { run, send } = A.ui;
    const stopping = e.submitter?.dataset.action === "stop";
    const done = await run(e.submitter, "mp-sim-feedback", async () => {
      await send(`${API}/mercadopago/${stopping ? "disconnect" : "connect-sandbox"}`, "POST", {});
      return true;
    }, stopping ? "Teste encerrado. O pagamento online está desligado na loja." : "Pronto. Faça uma compra na loja e escolha Pagar agora (simulação).");
    if (done) await loadIntegrationsPanel();
  }

  /** Credencial nova ou cobranca real pedem o codigo na hora de salvar. */
  function settingsNeedCode() {
    const sandbox = byId("mp-sandbox-toggle");
    const goesLive = sandbox?.dataset.saved === "true" && !sandbox.checked;
    return goesLive || Boolean(valueOf("mp-settings-public-key-input") || valueOf("mp-settings-webhook-secret-input"));
  }

  function saveMpSettings() {
    return attempt("mp-feedback", async () => {
      const publicKey = valueOf("mp-settings-public-key-input");
      const webhook = valueOf("mp-settings-webhook-secret-input");
      const body = {
        sandbox_enabled: Boolean(byId("mp-sandbox-toggle")?.checked),
        checkout_enabled: Boolean(byId("mp-checkout-toggle")?.checked),
      };
      if (publicKey) body.public_key = publicKey;
      if (webhook) body.webhook_secret = webhook;
      if (settingsNeedCode()) body.code = byId("mp-settings-code").value.trim();
      await adminApi(`${API}/mercadopago/settings`, { method: "PUT", body: JSON.stringify(body) });
      ["mp-settings-public-key-input", "mp-settings-webhook-secret-input", "mp-settings-code"].forEach((id) => {
        if (byId(id)) byId(id).value = "";
      });
      byId("mp-settings-code-wrap").hidden = true;
      note("mp-feedback", "Configurações Mercado Pago salvas!");
      await loadIntegrationsPanel();
    });
  }

  function connectMpToken(e) {
    const env = byId("mp-token-env-select");
    const sandbox = env?.value === "sandbox";
    return attempt("mp-feedback", async () => {
      const saved = await post("mercadopago/connect-token", {
        access_token: byId("mp-token-input").value.trim(),
        public_key: valueOf("mp-public-key-input"),
        webhook_secret: valueOf("mp-webhook-secret-input"),
        sandbox_enabled: sandbox,
        code: byId("mp-token-code").value.trim(),
      });
      e.target.reset();
      if (env) env.value = sandbox ? "sandbox" : "production";
      syncMpEnvPlaceholders();
      const live = saved.pending_change
        ? "Credenciais validadas. A troca de conta aguarda a carência de 24 horas."
        : "Mercado Pago Produção Real validado e ativado com sucesso (sem simulação)!";
      note("mp-feedback", sandbox ? "Token Sandbox Mercado Pago validado e conectado!" : live);
      await loadIntegrationsPanel();
    }, byId("mp-token-submit-btn"));
  }

  function disconnectMp() {
    return attempt("mp-feedback", async () => {
      await post("mercadopago/disconnect");
      note("mp-feedback", "Conta Mercado Pago desconectada.", GRAY);
      await loadIntegrationsPanel();
    });
  }

  function initMercadoPago() {
    byId("mp-token-env-select")?.addEventListener("change", syncMpEnvPlaceholders);
    syncMpEnvPlaceholders();
    onClick("mp-oauth-connect-btn", openMpLogin);
    onClick("mp-cancel-change-btn", cancelMpChange);
    onSubmit("mp-sim-form", switchSimulator);
    byId("mp-settings-box")?.addEventListener("input", () => {
      byId("mp-settings-code-wrap").hidden = !settingsNeedCode();
    });
    onClick("mp-save-settings-btn", saveMpSettings);
    onSubmit("mp-token-form", connectMpToken);
    onClick("mp-disconnect-btn", disconnectMp);
  }

  function saveWuzapiConfig() {
    return attempt("wuzapi-feedback", async () => {
      await adminApi(`${API}/wuzapi/config`, {
        method: "PUT",
        body: JSON.stringify({
          base_url: byId("wuzapi-base-url").value.trim(),
          user_token: valueOf("wuzapi-user-token"),
          webhook_secret: valueOf("wuzapi-webhook-secret"),
        }),
      });
      note("wuzapi-feedback", "Configuração Wuzapi salva com criptografia.");
      await loadIntegrationsPanel();
    });
  }

  function connectWuzapi() {
    note("wuzapi-feedback", "Conectando ao Wuzapi e preparando o QR Code...", BLUE);
    return attempt("wuzapi-feedback", async () => {
      const res = await post("wuzapi/provision", {
        base_url: valueOf("wuzapi-base-url"),
        admin_token: valueOf("wuzapi-admin-token"),
        user_token: valueOf("wuzapi-user-token"),
        webhook_secret: valueOf("wuzapi-webhook-secret"),
      });
      if (res.logged_in) note("wuzapi-feedback", "WhatsApp já está conectado e pareado!");
      else note("wuzapi-feedback", "QR Code pronto! Aponte a câmera do WhatsApp da loja abaixo.", BLUE);
      qrRequested = !res.logged_in;
      await loadIntegrationsPanel();
    }, byId("wuzapi-connect-btn"));
  }

  function testWuzapi() {
    const phone = valueOf("wuzapi-test-phone");
    if (!phone) return undefined;
    return attempt("wuzapi-feedback", async () => {
      await post("wuzapi/test", { phone });
      note("wuzapi-feedback", `Mensagem de teste enviada para ${phone}!`);
    });
  }

  function initWuzapi() {
    onSubmit("wuzapi-config-form", saveWuzapiConfig);
    onClick("wuzapi-connect-btn", connectWuzapi);
    onClick("wuzapi-status-btn", async () => {
      await adminApi(`${API}/wuzapi/status`);
      await loadIntegrationsPanel();
    });
    onClick("wuzapi-disconnect-btn", async () => {
      await post("wuzapi/disconnect");
      qrRequested = false;
      await loadIntegrationsPanel();
    });
    onSubmit("wuzapi-test-form", testWuzapi);
  }

  /** Mensagem de teste para os responsaveis ou, com `body`, so para os entregadores. */
  function testRecipients(feedbackId, body, texts) {
    note(feedbackId, texts.sending, BLUE);
    return attempt(feedbackId, async () => {
      const res = await post("recipients/test", body);
      const error = (res.results || []).flatMap((r) => r.deliveries || []).find((d) => d.error)?.error;
      if (res.total_queued > 0) {
        note(feedbackId, `${res.total_queued} mensagem(ns) na fila. Elas saem uma por vez, com intervalo.`);
      } else if (res.total_sent > 0) {
        note(feedbackId, `Sucesso: ${res.total_sent} mensagem(ns) entregue(s) ${texts.to}!`);
      } else {
        note(feedbackId, `Nenhuma mensagem entregue (${error || texts.check}).`, RED);
      }
      await loadIntegrationsPanel();
    });
  }

  function retryDispatches() {
    return attempt("dispatch-feedback", async () => {
      const res = await post("dispatch-logs/retry");
      note(
        "dispatch-feedback",
        res.queued
          ? `${res.queued} aviso(s) na fila. Eles saem um por vez, com intervalo.`
          : `Reenvio concluído: verificados ${res.checked || 0} · enviados ${res.sent || 0} · pendentes ${res.deferred || 0} · falhas ${res.failed || 0}.`,
        res.sent > 0 ? "var(--success)" : GRAY
      );
      await loadIntegrationsPanel();
    });
  }

  function useConnectedPhone() {
    return attempt("recipient-feedback", async () => {
      const res = await post("recipients/auto-fill-connected");
      note("recipient-feedback", res.created_event_types?.length
        ? `WhatsApp ${res.phone} vinculado automaticamente aos setores configurados!`
        : "Todos os setores já possuíam configuração cadastrada.");
      await loadIntegrationsPanel();
    });
  }

  /** `prefix`: "recipient" (responsavel de um setor) ou "courier" (entregador). */
  function addRecipient(prefix, eventType, okText) {
    return attempt(`${prefix}-feedback`, async () => {
      const name = byId(`${prefix}-name`);
      const phone = byId(`${prefix}-phone`);
      await post("recipients", {
        event_type: eventType(),
        recipient_name: name.value.trim(),
        whatsapp_phone: phone.value.trim(),
      });
      name.value = "";
      phone.value = "";
      note(`${prefix}-feedback`, okText);
      await loadIntegrationsPanel();
    });
  }

  function initRecipients() {
    onClick("recipients-test-btn", () => testRecipients("recipient-feedback", {}, {
      sending: "Enviando alerta de teste para os responsáveis cadastrados...",
      to: "ao WhatsApp dos setores",
      check: "verifique o pareamento Wuzapi e os destinatários",
    }));
    onClick("couriers-test-btn", () => testRecipients("courier-feedback", { event_type: "courier" }, {
      sending: "Enviando teste para os entregadores cadastrados...",
      to: "aos entregadores",
      check: "cadastre entregadores e verifique o Wuzapi",
    }));
    onClick("dispatch-retry-btn", retryDispatches);
    onClick("recipients-autofill-btn", useConnectedPhone);
    onSubmit("courier-add-form", () => addRecipient("courier", () => "courier", "Entregador adicionado com sucesso!"));
    onSubmit("recipient-add-form", () =>
      addRecipient("recipient", () => byId("recipient-event-type").value, "Responsável adicionado com sucesso!"));
  }

  function saveReservationTtl() {
    const minutes = Number(byId("reservation-ttl-minutes-input")?.value || 5);
    return attempt("reservation-ttl-feedback", async () => {
      const res = await adminApi("/api/v1/admin/store/reservation-timeout", {
        method: "PUT",
        body: JSON.stringify({ reservation_ttl_minutes: minutes }),
      });
      note("reservation-ttl-feedback", `Prazo das reservas avulsas salvo para ${res.reservation_ttl_minutes} minuto(s)!`);
      if (res.reservation_ttl_minutes) setText("ops-resv-ttl-badge", `${res.reservation_ttl_minutes} min`);
    });
  }

  /** Troca do autenticador: o codigo atual libera o QR novo, e o codigo do QR novo confirma. */
  function initTwoFactorRotation() {
    const FEEDBACK = "admin-2fa-rotate-feedback";
    const send = (path, body) => adminApi(`/api/v1/auth/2fa/${path}`, { method: "POST", body: JSON.stringify(body) });
    let challenge = null;

    onSubmit("admin-rotate-2fa-form", () => {
      const code = valueOf("admin-rotate-current-code");
      if (!code) return undefined;
      return attempt(FEEDBACK, async () => {
        const res = await send("rotate", { current_code: code });
        challenge = res.challenge_token;
        const box = byId("admin-2fa-rotate-box");
        const img = byId("admin-2fa-rotate-qr");
        if (box && img) {
          img.src = res.totp_qr_data_uri;
          triggerRecoveryFileDownload(byId("admin-2fa-rotate-download-btn"), "alphatrix-admin-2fa-novas-chaves.txt", res);
          box.hidden = false;
        }
        note(FEEDBACK, "Escaneie o novo QR Code no autenticador ou baixe o arquivo .txt, depois confirme o código abaixo.", BLUE);
      });
    });

    onSubmit("admin-rotate-confirm-form", () => {
      const code = valueOf("admin-rotate-new-code");
      if (!challenge || !code) return undefined;
      return attempt(FEEDBACK, async () => {
        await send("verify", { challenge_token: challenge, code });
        challenge = null;
        note(FEEDBACK, "Novo 2FA ativado e validado com sucesso!");
      });
    });
  }

  function initIntegrationsControls() {
    onClick("integrations-refresh-btn", loadIntegrationsPanel);
    byId("wuzapi-ai-form")?.addEventListener("submit", saveConversation);
    byId("wuzapi-ai-replies")?.addEventListener("change", (e) => {
      byId("wuzapi-ai-options").hidden = !e.target.checked;
    });
    initLocks();
    initMercadoPago();
    initWuzapi();
    initRecipients();
    onSubmit("reservation-timeout-form", saveReservationTtl);
    initTwoFactorRotation();
  }

  document.addEventListener("admin:settings-open", () => { settingsOpen = true; loadIntegrationsPanel(); });
  document.addEventListener("admin:settings-closed", () => { settingsOpen = false; syncWuzapiPolling(false); });

  A.modules.integrations = {
    init: initIntegrationsControls,
    load: loadIntegrationsPanel,
  };
})();
