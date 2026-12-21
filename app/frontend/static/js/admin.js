/* Painel administrativo ALPHATRIX: upload de PDFs, status dos vetores e teste de busca */
(function () {
  "use strict";

  function extractAdminErrorMessage(data, fallback) {
    const baseMsg = data?.error?.message || data?.detail || fallback;
    const errList = data?.error?.details?.errors;
    if (Array.isArray(errList) && errList.length > 0 && baseMsg === "Request validation failed") {
      const reasons = errList.map((item) => {
        const fld = item.field || (Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : "campo");
        return `${fld}: ${item.msg || "valor inválido"}`;
      });
      return `Erro de validação — ${reasons.join(" | ")}`;
    }
    return baseMsg;
  }

  async function adminApi(url, options = {}) {
    const { headers: optHeaders, ...restOptions } = options;
    const baseHeaders = restOptions.body instanceof FormData ? {} : { "Content-Type": "application/json" };
    const resp = await fetch(url, {
      credentials: "same-origin",
      ...restOptions,
      headers: { ...baseHeaders, ...(optHeaders || {}) },
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(extractAdminErrorMessage(data, `HTTP ${resp.status}`));
    }
    return data;
  }

  // Login do painel administrativo com 2FA obrigatorio (TOTP)
  const setupForm = document.getElementById("admin-setup-form");
  const loginForm = document.getElementById("admin-login-form");
  const twoFaPanel = document.getElementById("admin-2fa-panel");
  const twoFaForm = document.getElementById("admin-2fa-form");
  let pendingAdminChallenge = null;

  function triggerRecoveryFileDownload(btn, filename, res) {
    if (!btn) return;
    const lines = [
      "ALPHATRIX AI Commerce - Backup 2FA",
      "Guarde este arquivo em local seguro. Nenhuma chave é exibida na tela.",
      res?.totp_manual_secret ? `Chave secreta (TOTP): ${res.totp_manual_secret}` : "",
      "",
      "Códigos de recuperação (uso único):",
      ...((res?.recovery_codes) || []),
    ].filter((line, idx) => idx === 3 || Boolean(line));

    btn.onclick = () => {
      const blob = new Blob([lines.join("\n") + "\n"], { type: "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
    };
  }

  function renderAdmin2FA(res) {
    pendingAdminChallenge = res.challenge_token;
    if (setupForm) setupForm.hidden = true;
    if (loginForm) loginForm.hidden = true;
    if (twoFaPanel) twoFaPanel.hidden = false;
    const enrollBox = document.getElementById("admin-2fa-enroll-box");
    if (enrollBox) enrollBox.hidden = !res.enrollment_required;
    if (res.enrollment_required) {
      const qrEl = document.getElementById("admin-2fa-qr");
      if (qrEl && res.totp_qr_data_uri) qrEl.src = res.totp_qr_data_uri;
      triggerRecoveryFileDownload(
        document.getElementById("admin-2fa-download-codes-btn"),
        "alphatrix-admin-2fa-backup.txt",
        res
      );
    }
    document.getElementById("admin-2fa-code")?.focus();
  }

  const PANEL_ROLES = new Set(["admin", "company_admin", "super_admin", "staff"]);

  if (setupForm) {
    setupForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const alertEl = document.getElementById("admin-login-alert");
      alertEl.textContent = "";
      try {
        const res = await adminApi("/api/v1/auth/setup-admin", {
          method: "POST",
          body: JSON.stringify({
            full_name: document.getElementById("setup-name").value,
            email: document.getElementById("setup-email").value,
            password: document.getElementById("setup-password").value,
          }),
        });
        if (res.requires_2fa !== false || !res.access_token) {
          alertEl.style.color = "var(--ak-blue)";
          alertEl.textContent = res.message;
          renderAdmin2FA(res);
          return;
        }
        window.location.href = "/admin";
      } catch (err) {
        alertEl.style.color = "var(--danger)";
        alertEl.textContent = err.message;
      }
    });
  }

  if (loginForm) {
    loginForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const alertEl = document.getElementById("admin-login-alert");
      alertEl.textContent = "";
      try {
        const res = await adminApi("/api/v1/auth/login", {
          method: "POST",
          body: JSON.stringify({
            email: document.getElementById("admin-email").value,
            password: document.getElementById("admin-password").value,
          }),
        });
        if (!PANEL_ROLES.has(res.user?.role)) {
          await adminApi("/api/v1/auth/logout", { method: "POST" }).catch(() => {});
          throw new Error("Acesso negado: esta conta não possui perfil administrativo.");
        }
        if (res.requires_2fa !== false || !res.access_token) {
          alertEl.style.color = "var(--ak-blue)";
          alertEl.textContent = res.message;
          renderAdmin2FA(res);
          return;
        }
        window.location.href = "/admin";
      } catch (err) {
        alertEl.style.color = "var(--danger)";
        alertEl.textContent = err.message;
      }
    });
  }

  if (twoFaForm) {
    twoFaForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const alertEl = document.getElementById("admin-login-alert");
      alertEl.textContent = "";
      try {
        const res = await adminApi("/api/v1/auth/2fa/verify", {
          method: "POST",
          body: JSON.stringify({
            challenge_token: pendingAdminChallenge,
            code: document.getElementById("admin-2fa-code").value,
          }),
        });
        if (!PANEL_ROLES.has(res.user?.role) || res.requires_2fa !== false || !res.access_token) {
          await adminApi("/api/v1/auth/logout", { method: "POST" }).catch(() => {});
          throw new Error("Acesso negado ou verificação 2FA incompleta.");
        }
        window.location.href = "/admin";
      } catch (err) {
        alertEl.style.color = "var(--danger)";
        alertEl.textContent = err.message;
      }
    });
  }

  if (setupForm || loginForm) {
    return;
  }

  // Dashboard documental
  document.getElementById("admin-logout-btn")?.addEventListener("click", async () => {
    await adminApi("/api/v1/auth/logout", { method: "POST" }).catch(() => {});
    window.location.href = "/admin/login";
  });

  // Area de arrastar e soltar PDFs
  const fileInput = document.getElementById("pdf-file");
  const dropzone = document.getElementById("pdf-dropzone");
  const selectedBadge = document.getElementById("pdf-selected-badge");

  function updateSelectedFileBadge() {
    const file = fileInput?.files?.[0];
    if (!selectedBadge) return;
    if (!file) {
      selectedBadge.style.display = "none";
      selectedBadge.textContent = "";
      return;
    }
    const kb = Math.max(1, Math.round(file.size / 1024));
    selectedBadge.textContent = `📄 ${file.name} (${kb} KB)`;
    selectedBadge.style.display = "inline-flex";
  }

  if (dropzone && fileInput) {
    dropzone.addEventListener("click", () => fileInput.click());
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        fileInput.click();
      }
    });
    fileInput.addEventListener("change", updateSelectedFileBadge);

    ["dragenter", "dragover"].forEach((evt) => {
      dropzone.addEventListener(evt, (e) => {
        e.preventDefault();
        dropzone.classList.add("dragover");
      });
    });
    ["dragleave", "drop"].forEach((evt) => {
      dropzone.addEventListener(evt, (e) => {
        e.preventDefault();
        dropzone.classList.remove("dragover");
      });
    });
    dropzone.addEventListener("drop", (e) => {
      const files = e.dataTransfer?.files;
      if (files && files.length > 0) {
        fileInput.files = files;
        updateSelectedFileBadge();
      }
    });
  }

  async function loadStatus() {
    try {
      const st = await adminApi("/api/v1/admin/rag/status");
      const docsEl = document.getElementById("kpi-docs");
      const vecEl = document.getElementById("kpi-vectors");
      const lastUpdEl = document.getElementById("kpi-last-updated");
      const stateEl = document.getElementById("kpi-index-state");
      if (docsEl) docsEl.textContent = `${st.indexed_documents} / ${st.total_documents}`;
      if (vecEl) vecEl.textContent = String(st.indexed_vectors);
      if (lastUpdEl) {
        lastUpdEl.textContent = st.last_updated_at
          ? new Date(st.last_updated_at).toLocaleString("pt-BR")
          : "Aguardando importação";
      }
      const tabVecCount = document.getElementById("tab-vectors-count");
      if (tabVecCount) tabVecCount.textContent = String(st.total_documents || 0);
      const apiAlert = document.getElementById("rag-api-key-alert");
      if (apiAlert) apiAlert.hidden = Boolean(st.gemini_api_key_configured);
      if (stateEl) {
        if (!st.gemini_api_key_configured) {
          stateEl.textContent = "Chave API pendente";
          stateEl.style.color = "var(--danger)";
        } else {
          stateEl.textContent = st.vector_store_exists ? "Atualizada ✓" : "Pronta para importar";
          stateEl.style.color = "";
        }
      }

      // Status atual do 2FA da conta admin
      try {
        const tfaSt = await adminApi("/api/v1/auth/2fa/status");
        const tfaPill = document.getElementById("admin-2fa-status-pill");
        const tfaMeta = document.getElementById("admin-2fa-status-meta");
        if (tfaPill) {
          tfaPill.className = `status-pill ${tfaSt.totp_verified ? "approved" : "pending"}`;
          tfaPill.textContent = tfaSt.totp_verified ? "2FA Ativo ✓" : "2FA Pendente";
        }
        if (tfaMeta) {
          tfaMeta.textContent = `Chaves de recuperação restantes no seu arquivo .txt: ${tfaSt.remaining_recovery_codes ?? 0}.`;
        }
      } catch {
        /* ignora caso sessao ainda nao esteja completa */
      }
    } catch {
      /* auth handled server-side */
    }
  }

  function renderTableMessage(tbody, message, colorVar) {
    tbody.textContent = "";
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
    td.style.color = colorVar;
    td.textContent = message;
    tr.appendChild(td);
    tbody.appendChild(tr);
  }

  function renderConsoleBox(container, message, colorVar = null) {
    container.textContent = "";
    const box = document.createElement("div");
    box.className = "rag-output-box";
    if (colorVar) box.style.color = colorVar;
    box.textContent = message;
    container.appendChild(box);
  }

  async function loadDocuments() {
    const tbody = document.getElementById("documents-tbody");
    if (!tbody) return;
    try {
      const data = await adminApi("/api/v1/admin/documents");
      tbody.textContent = "";
      if (!data.items || data.items.length === 0) {
        renderTableMessage(
          tbody,
          "Nenhum documento PDF enviado ainda. Use a área acima para enviar o primeiro!",
          "var(--muted)"
        );
        return;
      }
      data.items.forEach((doc) => {
        const tr = document.createElement("tr");

        const tdName = document.createElement("td");
        const title = document.createElement("strong");
        title.textContent = doc.original_filename;
        tdName.appendChild(title);
        if (doc.error_message) {
          const errNote = document.createElement("div");
          errNote.style.color = "var(--danger)";
          errNote.style.fontSize = "0.76rem";
          errNote.textContent = doc.error_message;
          tdName.appendChild(errNote);
        }

        const tdCat = document.createElement("td");
        tdCat.textContent = doc.category;

        const tdStats = document.createElement("td");
        tdStats.textContent = `${doc.page_count} pág. · ${doc.chunk_count} registros`;

        const tdStatus = document.createElement("td");
        const pill = document.createElement("span");
        pill.className = `status-pill status-${doc.status}`;
        pill.textContent = doc.status === "indexed" ? "Sincronizado" : doc.status;
        tdStatus.appendChild(pill);

        const tdActions = document.createElement("td");
        tdActions.style.display = "flex";
        tdActions.style.gap = "8px";

        const reindexBtn = document.createElement("button");
        reindexBtn.type = "button";
        reindexBtn.className = "admin-btn admin-btn-ghost";
        reindexBtn.style.padding = "6px 12px";
        reindexBtn.style.fontSize = "0.8rem";
        reindexBtn.textContent = "Atualizar Leitura";
        reindexBtn.addEventListener("click", async () => {
          const originalLabel = reindexBtn.textContent;
          reindexBtn.disabled = true;
          reindexBtn.textContent = "Sincronizando...";
          try {
            await adminApi(`/api/v1/admin/documents/${doc.id}/reindex`, { method: "POST" });
            await refreshAll();
          } catch (err) {
            alert(err.message);
            await refreshAll();
          } finally {
            reindexBtn.disabled = false;
            reindexBtn.textContent = originalLabel;
          }
        });

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "admin-btn admin-btn-danger";
        delBtn.style.padding = "6px 12px";
        delBtn.style.fontSize = "0.8rem";
        delBtn.textContent = "Excluir";
        delBtn.addEventListener("click", async () => {
          if (!confirm(`Excluir "${doc.original_filename}" da base de estoque e documentos?`)) return;
          try {
            await adminApi(`/api/v1/admin/documents/${doc.id}`, { method: "DELETE" });
            await refreshAll();
          } catch (err) {
            alert(err.message);
          }
        });

        tdActions.append(reindexBtn, delBtn);
        tr.append(tdName, tdCat, tdStats, tdStatus, tdActions);
        tbody.appendChild(tr);
      });
    } catch (err) {
      renderTableMessage(tbody, err.message, "var(--danger)");
    }
  }

  async function loadHandoffs() {
    const tbody = document.getElementById("handoffs-tbody");
    if (!tbody) return;
    try {
      const data = await adminApi("/api/v1/admin/handoffs");
      const pendingCount = (data.items || []).filter((h) => h.status !== "resolved").length;
      const badge = document.getElementById("handoffs-count-badge");
      if (badge) badge.textContent = String(pendingCount);

      tbody.textContent = "";
      if (!data.items || data.items.length === 0) {
        renderTableMessage(tbody, "Nenhum atendimento encaminhado no momento.", "var(--muted)");
        return;
      }
      data.items.forEach((h) => {
        const tr = document.createElement("tr");

        const tdId = document.createElement("td");
        tdId.textContent = `#${h.id}`;

        const tdPrio = document.createElement("td");
        const pBadge = document.createElement("span");
        pBadge.className = `status-pill status-${h.priority}`;
        pBadge.textContent = h.priority;
        tdPrio.appendChild(pBadge);

        const tdCtx = document.createElement("td");
        const reason = document.createElement("strong");
        reason.textContent = h.reason;
        const summary = document.createElement("div");
        summary.style.fontSize = "0.8rem";
        summary.style.color = "var(--muted)";
        summary.textContent = h.context_summary;
        tdCtx.append(reason, summary);

        const tdStatus = document.createElement("td");
        const sBadge = document.createElement("span");
        sBadge.className = `status-pill status-${h.status}`;
        sBadge.textContent = h.status === "resolved" ? "Resolvido" : "Pendente";
        tdStatus.appendChild(sBadge);

        const tdAction = document.createElement("td");
        if (h.status !== "resolved") {
          const resolveBtn = document.createElement("button");
          resolveBtn.type = "button";
          resolveBtn.className = "admin-btn admin-btn-primary";
          resolveBtn.style.padding = "6px 12px";
          resolveBtn.style.fontSize = "0.8rem";
          resolveBtn.textContent = "Resolver";
          resolveBtn.addEventListener("click", async () => {
            await adminApi(`/api/v1/admin/handoffs/${h.id}`, {
              method: "PATCH",
              body: JSON.stringify({
                status: "resolved",
                resolution_notes: "Atendimento concluído pela equipe.",
              }),
            });
            await loadHandoffs();
          });
          tdAction.appendChild(resolveBtn);
        } else {
          tdAction.textContent = "Concluído";
        }

        tr.append(tdId, tdPrio, tdCtx, tdStatus, tdAction);
        tbody.appendChild(tr);
      });
    } catch (err) {
      renderTableMessage(tbody, err.message, "var(--danger)");
    }
  }

  // Envio e vetorizacao de PDF
  const uploadForm = document.getElementById("pdf-upload-form");
  uploadForm?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const feedback = document.getElementById("pdf-upload-feedback");
    const btn = document.getElementById("pdf-upload-btn");
    const file = fileInput?.files?.[0];
    if (!file) {
      feedback.style.color = "var(--danger)";
      feedback.textContent = "Selecione um arquivo PDF antes de enviar.";
      return;
    }

    const fd = new FormData();
    fd.append("file", file);
    fd.append("category", document.getElementById("pdf-category").value);
    fd.append("replace_existing", document.getElementById("pdf-replace").checked ? "true" : "false");

    btn.disabled = true;
    feedback.style.color = "var(--ak-blue)";
    feedback.textContent = "Importando arquivo e sincronizando base de informações...";

    try {
      const doc = await adminApi("/api/v1/admin/documents/upload", { method: "POST", body: fd });
      feedback.style.color = "var(--success)";
      feedback.textContent = `✓ "${doc.original_filename}" importado e sincronizado (${doc.page_count} pág., ${doc.chunk_count} registros)!`;
      fileInput.value = "";
      updateSelectedFileBadge();
      await refreshAll();
    } catch (err) {
      feedback.style.color = "var(--danger)";
      feedback.textContent = `Erro: ${err.message}`;
      await refreshAll();
    } finally {
      btn.disabled = false;
    }
  });

  // Consulta na base de documentos
  function renderSources(container, sources) {
    if (!sources || sources.length === 0) {
      const empty = document.createElement("p");
      empty.style.color = "var(--muted)";
      empty.style.marginTop = "12px";
      empty.textContent = "Nenhum trecho correspondente encontrado nos documentos anexados.";
      container.appendChild(empty);
      return;
    }
    sources.forEach((src) => {
      const card = document.createElement("div");
      card.className = "source-card";
      const header = document.createElement("div");
      header.style.fontWeight = "800";
      header.style.color = "var(--ak-blue)";
      header.textContent = `📄 ${src.original_filename || src.filename} · Página ${src.page || "?"} · Categoria: ${src.category}`;
      const excerpt = document.createElement("div");
      excerpt.style.marginTop = "6px";
      excerpt.style.color = "var(--ink)";
      excerpt.textContent = src.excerpt;
      card.append(header, excerpt);
      container.appendChild(card);
    });
  }

  const ragForm = document.getElementById("rag-test-form");
  const ragOutput = document.getElementById("rag-console-output");

  ragForm?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const question = document.getElementById("rag-question").value.trim();
    if (!question) return;
    renderConsoleBox(ragOutput, "Consultando base de informações...");
    try {
      const res = await adminApi("/api/v1/admin/rag/query", {
        method: "POST",
        body: JSON.stringify({
          question,
          category: document.getElementById("rag-category-filter").value || null,
          structured: document.getElementById("rag-structured").checked,
        }),
      });
      ragOutput.textContent = "";
      const box = document.createElement("div");
      box.className = "rag-output-box";
      box.textContent = res.answer;
      if (res.structured_output) {
        const pre = document.createElement("pre");
        pre.style.marginTop = "10px";
        pre.style.fontSize = "0.8rem";
        pre.textContent = JSON.stringify(res.structured_output, null, 2);
        box.appendChild(pre);
      }
      ragOutput.appendChild(box);
      renderSources(ragOutput, res.sources);
    } catch (err) {
      renderConsoleBox(ragOutput, err.message, "var(--danger)");
    }
  });

  document.getElementById("rag-search-only-btn")?.addEventListener("click", async () => {
    const query = document.getElementById("rag-question").value.trim();
    if (!query) return;
    renderConsoleBox(ragOutput, "Buscando trechos relevantes...");
    try {
      const res = await adminApi("/api/v1/admin/rag/search", {
        method: "POST",
        body: JSON.stringify({
          query,
          category: document.getElementById("rag-category-filter").value || null,
        }),
      });
      ragOutput.textContent = "";
      renderSources(ragOutput, res.results);
    } catch (err) {
      renderConsoleBox(ragOutput, err.message, "var(--danger)");
    }
  });

  // Alternancia hierarquica entre abas principais e sub-abas (Gestao de Estoque e Configuracoes)
  function initAdminTabs() {
    const tabBtns = document.querySelectorAll('.admin-tabs-bar [data-admin-tab]');
    const panels = document.querySelectorAll('[data-tab-panel]');
    const stockSubBar = document.getElementById("stock-subtabs-bar");
    const settingsSubBar = document.getElementById("settings-subtabs-bar");
    const subTabBtns = document.querySelectorAll('[data-admin-subtab]');
    if (!tabBtns.length || !panels.length) return;

    const tabRouteMap = {
      dashboard: { parent: "dashboard", panel: "dashboard" },
      stock: { parent: "stock", panel: "products" },
      products: { parent: "stock", panel: "products" },
      vectors: { parent: "stock", panel: "vectors" },
      operations: { parent: "operations", panel: "operations" },
      settings: { parent: "settings", panel: "settings" },
      integrations: { parent: "settings", panel: "integrations" },
      website: { parent: "settings", panel: "website" },
    };

    const activateTab = (tabName) => {
      const route = tabRouteMap[tabName] || { parent: "dashboard", panel: "dashboard" };
      tabBtns.forEach((btn) => {
        const active = btn.dataset.adminTab === route.parent;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
      if (stockSubBar) stockSubBar.hidden = route.parent !== "stock";
      if (settingsSubBar) settingsSubBar.hidden = route.parent !== "settings";
      subTabBtns.forEach((btn) => {
        const active = btn.dataset.adminSubtab === route.panel;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
      panels.forEach((panel) => {
        panel.hidden = panel.dataset.tabPanel !== route.panel;
      });
    };

    const params = new URLSearchParams(window.location.search);
    const initialTab = params.get("tab");
    if (initialTab && tabRouteMap[initialTab]) {
      activateTab(initialTab);
    }

    document.querySelectorAll("[data-admin-tab]").forEach((trigger) => {
      trigger.addEventListener("click", () => {
        const target = trigger.dataset.adminTab;
        if (target) activateTab(target);
      });
    });

    subTabBtns.forEach((trigger) => {
      trigger.addEventListener("click", () => {
        const target = trigger.dataset.adminSubtab;
        if (target) activateTab(target);
      });
    });
  }

  // Dashboard Comercial Interativo (SVG nativo, sparklines, donut, filtros e busca)
  const SVG_NS = "http://www.w3.org/2000/svg";
  const dashboardState = {
    period: "7d",
    channel: "all",
    chartMode: "revenue",
    orderStatus: "all",
    orderSearch: "",
    data: null,
  };

  function svgEl(tag, attrs = {}) {
    const el = document.createElementNS(SVG_NS, tag);
    Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, String(v)));
    return el;
  }

  function formatBRL(val) {
    return Number(val || 0).toLocaleString("pt-BR", {
      style: "currency",
      currency: "BRL",
    });
  }

  function formatCompactBRL(val) {
    const n = Number(val || 0);
    if (n >= 1000) return `R$ ${(n / 1000).toFixed(1).replace(".", ",")}k`;
    return `R$ ${Math.round(n)}`;
  }

  function animateValue(el, target, formatter) {
    if (!el) return;
    const duration = 420;
    const startVal = Number(el.dataset.lastVal || 0);
    el.dataset.lastVal = String(target);
    const startTs = performance.now();

    function step(now) {
      const progress = Math.min(1, (now - startTs) / duration);
      const eased = 1 - Math.pow(1 - progress, 3);
      const current = startVal + (target - startVal) * eased;
      el.textContent = formatter(current);
      if (progress < 1) requestAnimationFrame(step);
      else el.textContent = formatter(target);
    }
    requestAnimationFrame(step);
  }

  function renderSparkline(mountId, values, strokeColor) {
    const mount = document.getElementById(mountId);
    if (!mount || !Array.isArray(values) || values.length < 2) return;
    mount.textContent = "";

    const w = 68;
    const h = 28;
    const pad = 3;
    const min = Math.min(...values);
    const max = Math.max(...values);
    const span = Math.max(1, max - min);

    const pts = values.map((v, i) => {
      const x = pad + (i / (values.length - 1)) * (w - pad * 2);
      const y = h - pad - ((v - min) / span) * (h - pad * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });

    const svg = svgEl("svg", { viewBox: `0 0 ${w} ${h}`, width: w, height: h });
    const poly = svgEl("polyline", {
      fill: "none",
      stroke: strokeColor,
      "stroke-width": 2.4,
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      points: pts.join(" "),
    });
    svg.appendChild(poly);
    mount.appendChild(svg);
  }

  function renderRevenueChart() {
    const mount = document.getElementById("revenue-svg-mount");
    const tooltip = document.getElementById("chart-tooltip");
    const series = dashboardState.data?.series || [];
    if (!mount || !series.length) return;
    mount.textContent = "";

    const mode = dashboardState.chartMode;
    const values = series.map((pt) => (mode === "revenue" ? pt.revenue : pt.orders));
    const maxVal = Math.max(...values, 1) * 1.14;

    const w = 560;
    const h = 250;
    const padL = 56;
    const padR = 20;
    const padT = 18;
    const padB = 34;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    const svg = svgEl("svg", { viewBox: `0 0 ${w} ${h}`, class: "revenue-svg" });
    const defs = svgEl("defs");
    const grad = svgEl("linearGradient", { id: "akAreaGrad", x1: "0", y1: "0", x2: "0", y2: "1" });
    grad.appendChild(svgEl("stop", { offset: "0%", "stop-color": "#ff4d00", "stop-opacity": "0.26" }));
    grad.appendChild(svgEl("stop", { offset: "100%", "stop-color": "#0f1115", "stop-opacity": "0.02" }));
    defs.appendChild(grad);
    svg.appendChild(defs);

    // Linhas horizontais e eixo Y
    const steps = 4;
    for (let i = 0; i <= steps; i++) {
      const ratio = i / steps;
      const y = padT + plotH - ratio * plotH;
      svg.appendChild(svgEl("line", { x1: padL, y1: y, x2: w - padR, y2: y, class: "chart-grid-line" }));
      const label = svgEl("text", { x: padL - 8, y: y + 4, "text-anchor": "end", class: "chart-axis-text" });
      const tickVal = maxVal * ratio;
      label.textContent = mode === "revenue" ? formatCompactBRL(tickVal) : `${Math.round(tickVal)}`;
      svg.appendChild(label);
    }

    const coords = series.map((pt, idx) => {
      const x = series.length === 1 ? padL + plotW / 2 : padL + (idx / (series.length - 1)) * plotW;
      const val = mode === "revenue" ? pt.revenue : pt.orders;
      const y = padT + plotH - (val / maxVal) * plotH;
      return { x, y, pt };
    });

    // Area suave sob a curva
    const linePath = coords.map((c, idx) => `${idx === 0 ? "M" : "L"} ${c.x.toFixed(1)} ${c.y.toFixed(1)}`).join(" ");
    const areaPath = `${linePath} L ${coords[coords.length - 1].x.toFixed(1)} ${(padT + plotH).toFixed(1)} L ${coords[0].x.toFixed(1)} ${(padT + plotH).toFixed(1)} Z`;
    svg.appendChild(svgEl("path", { d: areaPath, fill: "url(#akAreaGrad)" }));
    svg.appendChild(svgEl("path", { d: linePath, class: "chart-line-path" }));

    // Pontos interativos + rotulos do eixo X
    coords.forEach(({ x, y, pt }) => {
      const xLabel = svgEl("text", { x, y: h - 10, "text-anchor": "middle", class: "chart-axis-text" });
      xLabel.textContent = pt.label;
      svg.appendChild(xLabel);

      const node = svgEl("circle", { cx: x, cy: y, r: 5.5, class: "chart-node" });
      const showTip = () => {
        if (!tooltip) return;
        tooltip.textContent = "";
        const title = document.createElement("strong");
        title.textContent = `${pt.label} · ${dashboardState.data.period_label}`;
        const l1 = document.createElement("div");
        l1.textContent = `Faturamento: ${formatBRL(pt.revenue)}`;
        const l2 = document.createElement("div");
        l2.textContent = `Vendas: ${pt.orders} pedidos`;
        const l3 = document.createElement("div");
        l3.textContent = `Ticket médio: ${formatBRL(pt.avg_ticket)}`;
        tooltip.append(title, l1, l2, l3);
        tooltip.hidden = false;
        node.setAttribute("r", "7.5");
      };
      const hideTip = () => {
        if (tooltip) tooltip.hidden = true;
        node.setAttribute("r", "5.5");
      };

      node.addEventListener("mouseenter", showTip);
      node.addEventListener("mouseleave", hideTip);
      node.addEventListener("click", showTip);
      svg.appendChild(node);
    });

    mount.appendChild(svg);
  }

  function renderChannelDonutAndCategories() {
    const donutMount = document.getElementById("channel-donut-mount");
    const legendMount = document.getElementById("channel-legend");
    const catMount = document.getElementById("category-bars-mount");
    const channels = dashboardState.data?.channels || [];
    const categories = dashboardState.data?.categories || [];
    if (!donutMount || !legendMount || !catMount) return;

    donutMount.textContent = "";
    legendMount.textContent = "";
    catMount.textContent = "";

    const size = 136;
    const r = 48;
    const cx = size / 2;
    const cy = size / 2;
    const circ = 2 * Math.PI * r;
    const svg = svgEl("svg", { viewBox: `0 0 ${size} ${size}`, width: size, height: size });

    svg.appendChild(svgEl("circle", { cx, cy, r, fill: "none", stroke: "#e2e8f0", "stroke-width": 16 }));

    let offset = 0;
    channels.forEach((ch) => {
      const segLen = (ch.share / 100) * circ;
      const circle = svgEl("circle", {
        cx,
        cy,
        r,
        fill: "none",
        stroke: ch.color,
        "stroke-width": 16,
        "stroke-dasharray": `${segLen.toFixed(1)} ${(circ - segLen).toFixed(1)}`,
        "stroke-dashoffset": (-offset).toFixed(1),
        transform: `rotate(-90 ${cx} ${cy})`,
      });
      svg.appendChild(circle);
      offset += segLen;

      const item = document.createElement("div");
      item.className = "legend-item";

      const left = document.createElement("div");
      left.className = "legend-left";
      const swatch = document.createElement("span");
      swatch.className = "legend-swatch";
      swatch.style.background = ch.color;
      const name = document.createElement("span");
      name.textContent = ch.label;
      left.append(swatch, name);

      const right = document.createElement("div");
      right.className = "legend-right";
      const pct = document.createElement("strong");
      pct.textContent = `${ch.share}%`;
      const meta = document.createElement("small");
      meta.textContent = `${formatCompactBRL(ch.revenue)} · ${ch.orders} ped.`;
      right.append(pct, meta);

      item.append(left, right);
      legendMount.appendChild(item);
    });

    const centerMain = svgEl("text", {
      x: cx,
      y: cy + 2,
      "text-anchor": "middle",
      fill: "#ff4d00",
      "font-size": "15",
      "font-weight": "900",
    });
    centerMain.textContent = `${channels[0]?.share || 0}%`;
    const centerSub = svgEl("text", {
      x: cx,
      y: cy + 16,
      "text-anchor": "middle",
      fill: "#64748b",
      "font-size": "9.5",
      "font-weight": "700",
    });
    centerSub.textContent = "WhatsApp";
    svg.append(centerMain, centerSub);
    donutMount.appendChild(svg);

    if (!categories.length) {
      const emptyCat = document.createElement("div");
      emptyCat.style.padding = "12px 0";
      emptyCat.style.fontSize = "0.85rem";
      emptyCat.style.color = "var(--muted)";
      emptyCat.textContent = "Nenhuma venda por categoria neste período.";
      catMount.appendChild(emptyCat);
    }

    categories.forEach((cat) => {
      const row = document.createElement("div");
      row.className = "cat-bar-row";
      const head = document.createElement("div");
      head.className = "cat-bar-head";
      const lbl = document.createElement("span");
      lbl.textContent = cat.name;
      const val = document.createElement("span");
      val.textContent = `${cat.share}% · ${formatCompactBRL(cat.revenue)}`;
      val.style.color = "var(--muted)";
      head.append(lbl, val);

      const track = document.createElement("div");
      track.className = "cat-bar-track";
      const fill = document.createElement("div");
      fill.className = "cat-bar-fill";
      fill.style.width = `${cat.share}%`;
      fill.style.background = cat.color;
      track.appendChild(fill);

      row.append(head, track);
      catMount.appendChild(row);
    });
  }

  function renderTopProducts() {
    const mount = document.getElementById("top-products-mount");
    const pill = document.getElementById("top-products-period-pill");
    const products = dashboardState.data?.top_products || [];
    if (!mount) return;
    mount.textContent = "";
    if (pill && dashboardState.data?.period_label) {
      pill.textContent = dashboardState.data.period_label;
    }

    if (!products.length) {
      const emptyProd = document.createElement("div");
      emptyProd.style.padding = "18px 0";
      emptyProd.style.textAlign = "center";
      emptyProd.style.fontSize = "0.86rem";
      emptyProd.style.color = "var(--muted)";
      emptyProd.textContent = "Nenhuma venda registrada neste período.";
      mount.appendChild(emptyProd);
      return;
    }

    products.forEach((p, idx) => {
      const row = document.createElement("div");
      row.className = "rank-product-row";

      const pos = document.createElement("span");
      pos.className = "rank-pos";
      pos.textContent = `${idx + 1}`;

      const img = document.createElement("img");
      img.className = "rank-thumb";
      img.src = p.image_url;
      img.alt = p.name;
      img.loading = "lazy";

      const info = document.createElement("div");
      info.className = "rank-info";

      const titleRow = document.createElement("div");
      titleRow.className = "rank-title-row";
      const title = document.createElement("span");
      title.className = "rank-title";
      title.textContent = p.name;
      const rev = document.createElement("span");
      rev.className = "rank-revenue";
      rev.textContent = formatBRL(p.revenue);
      titleRow.append(title, rev);

      const subRow = document.createElement("div");
      subRow.className = "rank-sub-row";
      const metaLeft = document.createElement("span");
      metaLeft.textContent = `${p.sku} · ${p.category}`;
      const metaRight = document.createElement("span");
      metaRight.textContent = `${p.units_sold} un. · Estoque: ${p.stock}`;
      subRow.append(metaLeft, metaRight);

      const barBg = document.createElement("div");
      barBg.className = "top-bar-bg";
      const barFill = document.createElement("div");
      barFill.className = "top-bar-fill";
      barFill.style.width = `${p.bar_pct}%`;
      barBg.appendChild(barFill);

      info.append(titleRow, subRow, barBg);
      row.append(pos, img, info);
      mount.appendChild(row);
    });
  }

  function renderOrdersFeed() {
    const feed = document.getElementById("recent-orders-feed");
    const orders = dashboardState.data?.recent_orders || [];
    if (!feed) return;
    feed.textContent = "";

    const query = dashboardState.orderSearch.trim().toLowerCase();
    const filtered = orders.filter((ord) => {
      if (dashboardState.orderStatus !== "all" && ord.status_key !== dashboardState.orderStatus) {
        return false;
      }
      if (!query) return true;
      return (
        ord.customer_name.toLowerCase().includes(query) ||
        ord.order_code.toLowerCase().includes(query) ||
        ord.items_summary.toLowerCase().includes(query)
      );
    });

    if (!filtered.length) {
      const empty = document.createElement("div");
      empty.style.padding = "20px";
      empty.style.textAlign = "center";
      empty.style.color = "var(--muted)";
      empty.style.fontSize = "0.86rem";
      empty.textContent = "Nenhuma venda encontrada para esse filtro.";
      feed.appendChild(empty);
      return;
    }

    filtered.forEach((ord) => {
      const card = document.createElement("div");
      card.className = "order-feed-item";

      const avatar = document.createElement("div");
      avatar.className = "order-avatar";
      avatar.textContent = ord.initials || "CL";

      const main = document.createElement("div");
      main.className = "order-feed-main";

      const top = document.createElement("div");
      top.className = "order-feed-top";
      const name = document.createElement("strong");
      name.textContent = ord.customer_name;
      const code = document.createElement("span");
      code.className = "order-code-tag";
      code.textContent = ord.order_code;
      const ch = document.createElement("span");
      ch.className = `channel-pill ${ord.channel === "whatsapp" ? "wa" : "web"}`;
      ch.textContent = ord.channel_label;
      const timeTag = document.createElement("span");
      timeTag.className = "order-time-tag";
      timeTag.textContent = ord.time_ago;
      top.append(name, code, ch, timeTag);

      const items = document.createElement("div");
      items.className = "order-items-line";
      items.textContent = ord.items_summary;
      main.append(top, items);

      const right = document.createElement("div");
      right.className = "order-feed-right";
      const amt = document.createElement("span");
      amt.className = "order-amount";
      amt.textContent = formatBRL(ord.amount);
      const st = document.createElement("span");
      st.className = `status-pill ${ord.status_key}`;
      st.textContent = ord.status_label;
      right.append(amt, st);

      if (ord.order_code && String(ord.order_code).startsWith("AKI-")) {
        const sel = document.createElement("select");
        sel.className = "admin-input";
        sel.style.padding = "4px 8px";
        sel.style.fontSize = "0.75rem";
        sel.style.width = "auto";
        sel.setAttribute("aria-label", `Atualizar status do pedido ${ord.order_code}`);
        const opts = [
          ["confirmed", "Confirmado"],
          ["preparing", "Em separação"],
          ["shipped", "Saiu p/ entrega"],
          ["delivered", "Entregue"],
          ["cancelled", "Cancelado"],
        ];
        opts.forEach(([val, lbl]) => {
          const o = document.createElement("option");
          o.value = val;
          o.textContent = lbl;
          if (ord.raw_status === val) o.selected = true;
          sel.appendChild(o);
        });
        sel.addEventListener("change", async () => {
          sel.disabled = true;
          try {
            const res = await adminApi(`/api/v1/admin/orders/${encodeURIComponent(ord.order_code)}/status`, {
              method: "PATCH",
              body: JSON.stringify({ status: sel.value, notify_customer: true }),
            });
            st.textContent = res.status_label || sel.value;
          } catch (err) {
            alert(err.message || "Não foi possível atualizar o status do pedido.");
          } finally {
            sel.disabled = false;
          }
        });
        right.append(sel);
      }

      card.append(avatar, main, right);
      feed.appendChild(card);
    });
  }

  async function loadDashboardAnalytics() {
    if (!document.getElementById("tab-panel-dashboard")) return;
    try {
      const params = new URLSearchParams({
        period: dashboardState.period,
        channel: dashboardState.channel,
      });
      const data = await adminApi(`/api/v1/admin/analytics?${params.toString()}`);
      dashboardState.data = data;

      // Atualiza KPIs com animacao suave
      animateValue(document.getElementById("metric-revenue"), data.kpis.revenue, formatBRL);
      animateValue(document.getElementById("metric-orders"), data.kpis.orders, (v) =>
        Math.round(v).toLocaleString("pt-BR")
      );
      animateValue(document.getElementById("metric-customers"), data.kpis.customers, (v) =>
        Math.round(v).toLocaleString("pt-BR")
      );
      animateValue(document.getElementById("metric-conversion"), data.kpis.conversion_rate, (v) =>
        `${v.toFixed(1).replace(".", ",")}%`
      );

      const setTxt = (id, text) => {
        const el = document.getElementById(id);
        if (el) el.textContent = text;
      };
      setTxt("metric-revenue-delta", data.kpis.revenue_delta);
      setTxt("metric-ticket", `Ticket médio ${formatBRL(data.kpis.avg_ticket)}`);
      setTxt("metric-customers-delta", data.kpis.customers_delta);
      setTxt(
        "metric-satisfaction",
        data.kpis.orders > 0
          ? `${data.kpis.satisfaction_rate.toFixed(1).replace(".", ",")}% de satisfação`
          : "Aguardando pedidos"
      );

      const liveTxt = document.getElementById("live-status-text");
      if (liveTxt && data.live_counts) {
        liveTxt.textContent = `${data.live_counts.active_products} produtos ativos · ${data.live_counts.indexed_vectors} vetores · ${data.live_counts.real_orders} pedido(s) real(is)`;
      }

      renderSparkline("spark-revenue", data.sparklines.revenue, "#ff4d00");
      renderSparkline("spark-orders", data.sparklines.orders, "#d97706");
      renderSparkline("spark-customers", data.sparklines.customers, "#16a34a");
      renderSparkline("spark-conversion", data.sparklines.conversion, "#7c3aed");

      renderRevenueChart();
      renderChannelDonutAndCategories();
      renderTopProducts();
      renderOrdersFeed();
      loadHealthOverview();
    } catch {
      /* erro de sessao ja tratado no servidor */
    }
  }

  async function loadHealthOverview() {
    const card = document.getElementById("health-onboarding-card");
    if (!card) return;
    try {
      const data = await adminApi("/api/v1/admin/health-overview");
      const integ = data.integrations || {};
      const setBadge = (id, label, ok, warnText) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.className = `status-pill ${ok ? "approved" : "pickup"}`;
        el.textContent = ok ? `${label}: OK` : `${label}: ${warnText}`;
      };
      setBadge("health-badge-whatsapp", "WhatsApp", Boolean(integ.whatsapp_connected), integ.whatsapp_configured ? "Desconectado" : "Pendente");
      setBadge("health-badge-mp", "Mercado Pago", Boolean(integ.mercadopago_configured), "Pendente");
      setBadge("health-badge-gemini", "IA Gemini", Boolean(integ.gemini_configured), "Sem chave");

      const ob = data.onboarding || {};
      const kpis = data.ecosystem_kpis || {};
      const summary = document.getElementById("onboarding-summary-text");
      if (summary) {
        summary.textContent = `Onboarding: ${ob.completed || 0}/${ob.total || 4} etapas concluídas · ${kpis.orders_total || 0} pedidos · ${kpis.reservations_total || 0} reservas · ${kpis.exchanges_total || 0} trocas triadas.`;
      }

      const strip = document.getElementById("onboarding-steps-strip");
      if (strip && Array.isArray(ob.steps)) {
        strip.innerHTML = "";
        ob.steps.forEach((step, idx) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "admin-btn admin-btn-ghost";
          btn.style.justifyContent = "flex-start";
          btn.style.fontSize = "0.82rem";
          btn.style.padding = "9px 12px";
          btn.style.borderColor = step.done ? "rgba(22, 163, 74, 0.35)" : "rgba(15, 17, 21, 0.14)";
          btn.textContent = `${step.done ? "✓" : idx + 1 + "."} ${step.label}`;
          btn.addEventListener("click", () => {
            const target = document.querySelector(`[data-admin-subtab="${step.tab}"]`) || document.querySelector(`[data-admin-tab="${step.tab}"]`);
            if (target) target.click();
          });
          strip.appendChild(btn);
        });
      }
    } catch {
      /* falha silenciosa no widget de resumo */
    }
  }

  function initDashboardControls() {
    document.querySelectorAll("#period-filters [data-period]").forEach((btn) => {
      btn.addEventListener("click", () => {
        dashboardState.period = btn.dataset.period;
        document.querySelectorAll("#period-filters .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        loadDashboardAnalytics();
      });
    });

    document.querySelectorAll("#channel-filters [data-channel]").forEach((btn) => {
      btn.addEventListener("click", () => {
        dashboardState.channel = btn.dataset.channel;
        document.querySelectorAll("#channel-filters .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        loadDashboardAnalytics();
      });
    });

    document.querySelectorAll("#chart-metric-toggle [data-chart-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        dashboardState.chartMode = btn.dataset.chartMode;
        document
          .querySelectorAll("#chart-metric-toggle .seg-btn")
          .forEach((b) => b.classList.toggle("active", b === btn));
        renderRevenueChart();
      });
    });

    document.querySelectorAll("#orders-status-filters [data-order-status]").forEach((btn) => {
      btn.addEventListener("click", () => {
        dashboardState.orderStatus = btn.dataset.orderStatus;
        document
          .querySelectorAll("#orders-status-filters .pill-filter")
          .forEach((b) => b.classList.toggle("active", b === btn));
        renderOrdersFeed();
      });
    });

    document.getElementById("orders-search-input")?.addEventListener("input", (e) => {
      dashboardState.orderSearch = e.target.value || "";
      renderOrdersFeed();
    });

    document.getElementById("dashboard-refresh-btn")?.addEventListener("click", loadDashboardAnalytics);
  }

  function renderOpsRows(tbodyId, items, emptyMsg, colSpan, buildCells) {
    const tbody = document.getElementById(tbodyId);
    if (!tbody) return;
    tbody.textContent = "";
    if (!items || !items.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = colSpan;
      td.style.color = "var(--muted)";
      td.textContent = emptyMsg;
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    items.forEach((item) => {
      const tr = document.createElement("tr");
      buildCells(item).forEach((cellVal) => {
        const td = document.createElement("td");
        td.textContent = cellVal == null ? "-" : String(cellVal);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
  }

  async function loadOperationsPanel() {
    if (!document.getElementById("ops-candidates-tbody")) return;
    try {
      const data = await adminApi("/api/v1/admin/operations");
      const totalCount =
        (data.counts?.candidates || 0) +
        (data.counts?.deliveries || 0) +
        (data.counts?.reservations || 0) +
        (data.counts?.exchanges || 0);
      const badge = document.getElementById("tab-operations-count");
      if (badge) badge.textContent = String(totalCount);

      renderOpsRows(
        "ops-candidates-tbody",
        data.candidates,
        "Nenhum candidato cadastrado no banco de talentos ainda.",
        5,
        (c) => [
          c.full_name,
          c.age ? `${c.age} anos` : "-",
          (c.experience || "-").slice(0, 140),
          `${c.disc_profile} · ${c.enneagram_profile}`,
          c.status === "talent_bank" ? "Banco de Talentos" : c.status,
        ]
      );
      const delivTbody = document.getElementById("ops-deliveries-tbody");
      if (delivTbody) {
        delivTbody.textContent = "";
        const delivList = data.deliveries || [];
        if (!delivList.length) {
          const tr = document.createElement("tr");
          const td = document.createElement("td");
          td.colSpan = 6;
          td.style.color = "var(--muted)";
          td.textContent = "Nenhum recebimento de fornecedor agendado ainda.";
          tr.appendChild(td);
          delivTbody.appendChild(tr);
        } else {
          delivList.forEach((d) => {
            const tr = document.createElement("tr");
            const tdId = document.createElement("td");
            tdId.textContent = `#${d.id}`;
            const tdDate = document.createElement("td");
            tdDate.textContent = d.date;
            const tdWin = document.createElement("td");
            tdWin.textContent = d.window;
            const tdNotes = document.createElement("td");
            tdNotes.textContent = d.notes || "-";
            const tdSt = document.createElement("td");
            tdSt.textContent = d.status;

            const tdCal = document.createElement("td");
            tdCal.style.display = "flex";
            tdCal.style.flexWrap = "wrap";
            tdCal.style.gap = "6px";
            if (d.google_event_link) {
              const link = document.createElement("a");
              link.href = d.google_event_link;
              link.target = "_blank";
              link.rel = "noopener noreferrer";
              link.className = "admin-btn admin-btn-ghost";
              link.style.padding = "4px 10px";
              link.style.fontSize = "0.76rem";
              link.textContent = "📅 Abrir no Google";
              tdCal.appendChild(link);
            } else {
              const pushBtn = document.createElement("button");
              pushBtn.type = "button";
              pushBtn.className = "admin-btn admin-btn-ghost";
              pushBtn.style.padding = "4px 10px";
              pushBtn.style.fontSize = "0.76rem";
              pushBtn.textContent = d.google_sync_status === "synced" ? "Sincronizado ✓" : "Enviar ao Google";
              pushBtn.addEventListener("click", async () => {
                pushBtn.disabled = true;
                try {
                  await adminApi(`/api/v1/admin/integrations/deliveries/${d.id}/sync-google`, { method: "POST" });
                  await loadOperationsPanel();
                } catch (err) {
                  pushBtn.textContent = err.message;
                }
              });
              tdCal.appendChild(pushBtn);
            }
            if (d.status !== "cancelled" && d.status !== "delivered") {
              const cancelBtn = document.createElement("button");
              cancelBtn.type = "button";
              cancelBtn.className = "admin-btn admin-btn-danger";
              cancelBtn.style.padding = "4px 10px";
              cancelBtn.style.fontSize = "0.76rem";
              cancelBtn.textContent = "Cancelar";
              cancelBtn.addEventListener("click", async () => {
                await adminApi(`/api/v1/admin/integrations/deliveries/${d.id}/cancel`, {
                  method: "POST",
                  body: JSON.stringify({ reason: "Cancelado pelo painel administrativo" }),
                });
                await loadOperationsPanel();
                await loadIntegrationsPanel();
              });
              tdCal.appendChild(cancelBtn);
            }

            tr.append(tdId, tdDate, tdWin, tdNotes, tdSt, tdCal);
            delivTbody.appendChild(tr);
          });
        }
      }
      const resvTtlBadge = document.getElementById("ops-resv-ttl-badge");
      if (resvTtlBadge && data.reservation_ttl_minutes) {
        resvTtlBadge.textContent = `${data.reservation_ttl_minutes} min`;
      }
      const resvStatusLabel = (st) => {
        if (st === "active") return "Ativa (aguardando pagamento)";
        if (st === "expired") return "Expirada (voltou ao estoque)";
        if (st === "completed") return "Concluída / Paga ✓";
        if (st === "converted") return "Pagamento em andamento";
        return st || "-";
      };
      renderOpsRows(
        "ops-reservations-tbody",
        data.reservations,
        "Nenhuma reserva registrada ainda.",
        5,
        (r) => [
          r.reservation_code,
          `${r.product_name} (${r.product_sku})`,
          r.quantity,
          r.customer_name ? `${r.customer_name}${r.customer_phone ? ` (${r.customer_phone})` : ""} · ${r.payment_method || "-"}` : r.notes,
          resvStatusLabel(r.status),
        ]
      );
      renderOpsRows(
        "ops-exchanges-tbody",
        data.exchanges,
        "Nenhuma solicitação de troca aberta ainda.",
        4,
        (e) => [e.protocol, e.product_description, e.notes, e.status]
      );
    } catch {
      /* erro de autenticacao ja tratado no servidor */
    }
  }

  async function loadIntegrationsPanel() {
    if (!document.getElementById("tab-panel-integrations") && !document.getElementById("tab-panel-settings")) return;
    try {
      const data = await adminApi("/api/v1/admin/integrations/status");
      const g = data.google_calendar || {};
      const mp = data.mercadopago || {};
      const w = data.wuzapi || {};
      const recs = data.recipients || [];
      const logs = data.dispatch_logs || [];
      const mpTxs = data.payment_transactions || [];

      const countEl = document.getElementById("tab-integrations-count");
      if (countEl) {
        const activeCount = (g.connected ? 1 : 0) + (w.logged_in ? 1 : 0) + (mp.connected ? 1 : 0);
        countEl.textContent = String(activeCount);
      }

      // Gemini & Nano Banana card
      renderGeminiStatusCard(data.gemini_ai || {});

      // Google Calendar card
      const gPill = document.getElementById("google-status-pill");
      const gEmail = document.getElementById("google-connected-email");
      const gMeta = document.getElementById("google-cal-meta");
      const gSync = document.getElementById("google-last-sync");
      const gDiscBtn = document.getElementById("google-disconnect-btn");
      if (gPill) {
        gPill.className = `status-pill ${g.connected ? "approved" : "pickup"}`;
        gPill.textContent = g.connected ? "Conectado ✓" : "Desconectado";
      }
      if (gEmail) gEmail.textContent = g.connected_email || "Nenhuma conta conectada";
      if (gMeta) gMeta.textContent = `${g.calendar_id || "primary"} · ${g.timezone || "America/Sao_Paulo"}`;
      if (gSync) gSync.textContent = g.last_sync_at ? new Date(g.last_sync_at).toLocaleString("pt-BR") : "-";
      if (gDiscBtn) gDiscBtn.hidden = !g.connected;

      const qParams = new URLSearchParams(window.location.search);
      const gFeed = document.getElementById("google-feedback");
      if (gFeed && qParams.get("google") === "connected") {
        gFeed.style.color = "var(--success)";
        gFeed.textContent = "Conta Google Calendar conectada com sucesso!";
      } else if (gFeed && qParams.get("google_error")) {
        gFeed.style.color = "var(--danger)";
        gFeed.textContent = `Falha na autenticação Google: ${qParams.get("google_error")}`;
      }

      // Mercado Pago Sandbox / OAuth2 card
      const mpPill = document.getElementById("mp-status-pill");
      const mpCol = document.getElementById("mp-collector-label");
      const mpMode = document.getElementById("mp-mode-label");
      const mpHook = document.getElementById("mp-webhook-url-label");
      const mpDiscBtn = document.getElementById("mp-disconnect-btn");
      const mpLocalBtn = document.getElementById("mp-local-sandbox-btn");
      const mpSetBox = document.getElementById("mp-settings-box");
      const mpSbxToggle = document.getElementById("mp-sandbox-toggle");
      const mpChkToggle = document.getElementById("mp-checkout-toggle");
      const mpFeed = document.getElementById("mp-feedback");

      if (mpPill) {
        mpPill.className = `status-pill ${mp.connected ? "approved" : "pickup"}`;
        mpPill.textContent = mp.connected
          ? mp.sandbox_enabled
            ? "Sandbox Ativo ✓"
            : "Produção Conectada ✓"
          : "Desconectado";
      }
      if (mpCol) {
        mpCol.textContent = mp.connected
          ? mp.collector_nickname || mp.collector_email || mp.mp_user_id || "Conta Mercado Pago"
          : "Nenhuma conta conectada";
      }
      if (mpMode) {
        mpMode.textContent = mp.connection_mode
          ? `${mp.connection_mode}${mp.checkout_enabled ? " · /checkout ativo" : " · /checkout pausado"}`
          : "Não conectado";
      }
      if (mpHook) mpHook.textContent = `${window.location.origin}/api/v1/webhooks/mercadopago`;
      if (mpDiscBtn) mpDiscBtn.hidden = !mp.connected;
      if (mpLocalBtn) mpLocalBtn.hidden = mp.local_sandbox_allowed === false;
      if (mpSetBox) mpSetBox.hidden = !mp.connected;
      if (mpSbxToggle) mpSbxToggle.checked = Boolean(mp.sandbox_enabled);
      if (mpChkToggle) mpChkToggle.checked = Boolean(mp.checkout_enabled);
      if (mpFeed && qParams.get("mp") === "connected") {
        mpFeed.style.color = "var(--success)";
        mpFeed.textContent = "Conta Mercado Pago vinculada e pronta no Sandbox!";
      } else if (mpFeed && qParams.get("mp_error")) {
        mpFeed.style.color = "var(--danger)";
        mpFeed.textContent = `Falha na autenticação Mercado Pago: ${qParams.get("mp_error")}`;
      }

      const mpTbody = document.getElementById("mp-transactions-tbody");
      if (mpTbody) {
        mpTbody.textContent = "";
        if (!mpTxs.length) {
          const tr = document.createElement("tr");
          const td = document.createElement("td");
          td.colSpan = 5;
          td.style.color = "var(--muted)";
          td.textContent = "Nenhuma transação Mercado Pago registrada ainda.";
          tr.appendChild(td);
          mpTbody.appendChild(tr);
        } else {
          mpTxs.forEach((tx) => {
            const tr = document.createElement("tr");
            const tdOrder = document.createElement("td");
            tdOrder.textContent = tx.external_reference || "-";
            const tdEnv = document.createElement("td");
            tdEnv.textContent = tx.environment || "sandbox";
            const tdAmt = document.createElement("td");
            tdAmt.textContent = formatBRL(tx.amount);
            const tdSt = document.createElement("td");
            const pill = document.createElement("span");
            pill.className = `status-pill ${tx.status === "approved" ? "approved" : tx.status === "rejected" || tx.status === "cancelled" ? "pickup" : "packing"}`;
            pill.textContent = tx.status;
            tdSt.appendChild(pill);
            const tdPid = document.createElement("td");
            tdPid.textContent = tx.provider_payment_id || tx.preference_id || "-";
            tr.append(tdOrder, tdEnv, tdAmt, tdSt, tdPid);
            mpTbody.appendChild(tr);
          });
        }
      }

      // Wuzapi card
      const wPill = document.getElementById("wuzapi-status-pill");
      const wUrl = document.getElementById("wuzapi-base-url");
      const wAdminTok = document.getElementById("wuzapi-admin-token");
      const wToken = document.getElementById("wuzapi-user-token");
      const wSecret = document.getElementById("wuzapi-webhook-secret");
      const wHookUrl = document.getElementById("wuzapi-webhook-url");
      const wDiscBtn = document.getElementById("wuzapi-disconnect-btn");
      const qrBox = document.getElementById("wuzapi-qr-box");
      const qrImg = document.getElementById("wuzapi-qr-img");

      if (wUrl && w.base_url && document.activeElement !== wUrl) wUrl.value = w.base_url;
      if (wAdminTok && w.has_admin_token) wAdminTok.placeholder = "Configurado no servidor (.env)";
      if (wToken && w.has_user_token) wToken.placeholder = `Salvo (${w.user_token_masked || "****"})`;
      if (wSecret && w.has_webhook_secret) wSecret.placeholder = "Segredo salvo (automático)";
      if (wHookUrl) wHookUrl.value = `${window.location.origin}/api/v1/webhooks/wuzapi`;
      if (wPill) {
        wPill.className = `status-pill ${w.logged_in ? "approved" : w.configured || w.has_admin_token ? "packing" : "pickup"}`;
        wPill.textContent = w.logged_in
          ? `Pareado (${w.phone_jid || "WhatsApp ativo"})`
          : w.connected
          ? "Aguardando leitura do QR Code"
          : w.configured || w.has_admin_token
          ? "Pronto para conectar"
          : "Configure no avançado ou inicie Wuzapi";
      }
      if (wDiscBtn) wDiscBtn.hidden = !w.connected && !w.logged_in;
      const wuzFeed = document.getElementById("wuzapi-feedback");
      if (wuzFeed && w.last_error && !w.logged_in && !wuzFeed.textContent) {
        wuzFeed.style.color = "var(--danger)";
        wuzFeed.textContent = `Último aviso Wuzapi: ${w.last_error}`;
      }
      if (qrBox && qrImg) {
        if (w.qr_data_uri && !w.logged_in) {
          qrImg.src = w.qr_data_uri;
          qrBox.hidden = false;
        } else {
          qrBox.hidden = true;
        }
      }
      syncWuzapiPolling(Boolean(w.connected && !w.logged_in));

      // Aviso se algum setor operacional ainda nao tem destinatario dedicado
      const warnBanner = document.getElementById("recipients-warning-banner");
      const warnText = document.getElementById("recipients-warning-text");
      const autofillBtn = document.getElementById("recipients-autofill-btn");
      const activeEventSet = new Set(recs.filter((r) => r.is_active && r.event_type !== "courier").map((r) => r.event_type));
      const staffRecs = recs.filter((r) => r.event_type !== "courier");
      const courierRecs = recs.filter((r) => r.event_type === "courier");
      const coreLabels = [
        ["sales_reservation", "Vendas"],
        ["exchange", "Trocas"],
        ["delivery_manager", "Gestor de Entregas"],
        ["human_handoff", "Atendimento Humano"],
      ];
      const missingCore = coreLabels.filter(([ev]) => !activeEventSet.has(ev)).map(([, lbl]) => lbl);
      const pairedDigits = (w.phone_jid || "").endsWith("@s.whatsapp.net")
        ? w.phone_jid.split("@")[0].split(":")[0]
        : "";
      if (warnBanner && warnText) {
        if (missingCore.length) {
          warnBanner.hidden = false;
          warnBanner.style.display = "flex";
          warnText.textContent = w.logged_in && pairedDigits
            ? `Setores sem destinatário próprio (${missingCore.join(", ")}). Enquanto você não cadastrar números específicos abaixo, os avisos irão automaticamente para o WhatsApp conectado (${pairedDigits}).`
            : `Setores sem destinatário ativo: ${missingCore.join(", ")}. Cadastre pelo menos um número abaixo para receber os avisos no WhatsApp.`;
          if (autofillBtn) autofillBtn.hidden = !(w.logged_in && pairedDigits);
        } else {
          warnBanner.hidden = true;
          warnBanner.style.display = "none";
          if (autofillBtn) autofillBtn.hidden = true;
        }
      }
      const phoneInput = document.getElementById("recipient-phone");
      if (phoneInput && pairedDigits && !phoneInput.value) {
        phoneInput.placeholder = `Ex.: ${pairedDigits}`;
      }

      // Tabela de destinatarios (colaboradores/setores — sem entregadores)
      const recTbody = document.getElementById("recipients-tbody");
      if (recTbody) {
        recTbody.textContent = "";
        if (!staffRecs.length) {
          renderTableMessage(recTbody, "Nenhum responsável cadastrado. Adicione acima quem recebe reservas, trocas e agendamentos.", "var(--muted)");
        } else {
          staffRecs.forEach((rec) => {
            const tr = document.createElement("tr");
            const tdEv = document.createElement("td");
            tdEv.textContent = rec.event_label || rec.event_type;
            const tdName = document.createElement("td");
            tdName.textContent = rec.recipient_name;
            const tdPhone = document.createElement("td");
            tdPhone.textContent = rec.whatsapp_phone;
            const tdSt = document.createElement("td");
            const stPill = document.createElement("span");
            stPill.className = `status-pill ${rec.is_active ? "approved" : "pickup"}`;
            stPill.textContent = rec.is_active ? "Ativo" : "Pausado";
            tdSt.appendChild(stPill);

            const tdAct = document.createElement("td");
            tdAct.style.display = "flex";
            tdAct.style.gap = "6px";
            const tglBtn = document.createElement("button");
            tglBtn.type = "button";
            tglBtn.className = "admin-btn admin-btn-ghost";
            tglBtn.style.padding = "5px 10px";
            tglBtn.style.fontSize = "0.78rem";
            tglBtn.textContent = rec.is_active ? "Pausar" : "Ativar";
            tglBtn.addEventListener("click", async () => {
              await adminApi(`/api/v1/admin/integrations/recipients/${rec.id}/toggle`, { method: "PATCH" });
              await loadIntegrationsPanel();
            });
            const delBtn = document.createElement("button");
            delBtn.type = "button";
            delBtn.className = "admin-btn admin-btn-danger";
            delBtn.style.padding = "5px 10px";
            delBtn.style.fontSize = "0.78rem";
            delBtn.textContent = "Remover";
            delBtn.addEventListener("click", async () => {
              await adminApi(`/api/v1/admin/integrations/recipients/${rec.id}`, { method: "DELETE" });
              await loadIntegrationsPanel();
            });
            tdAct.append(tglBtn, delBtn);
            tr.append(tdEv, tdName, tdPhone, tdSt, tdAct);
            recTbody.appendChild(tr);
          });
        }
      }

      // Tabela separada de entregadores (maximo 3)
      const courierBadge = document.getElementById("couriers-count-badge");
      const courierSubmitBtn = document.getElementById("courier-submit-btn");
      if (courierBadge) {
        courierBadge.className = `status-pill ${courierRecs.length > 0 ? "approved" : "pickup"}`;
        courierBadge.textContent = `${courierRecs.length}/3 cadastrados`;
      }
      if (courierSubmitBtn) {
        courierSubmitBtn.disabled = courierRecs.length >= 3;
      }
      const couriersTbody = document.getElementById("couriers-tbody");
      if (couriersTbody) {
        couriersTbody.textContent = "";
        if (!courierRecs.length) {
          const tr = document.createElement("tr");
          const td = document.createElement("td");
          td.colSpan = 4;
          td.style.color = "var(--muted)";
          td.textContent = "Nenhum entregador cadastrado ainda (máximo 3).";
          tr.appendChild(td);
          couriersTbody.appendChild(tr);
        } else {
          courierRecs.forEach((rec) => {
            const tr = document.createElement("tr");
            const tdName = document.createElement("td");
            tdName.textContent = rec.recipient_name;
            const tdPhone = document.createElement("td");
            tdPhone.textContent = rec.whatsapp_phone;
            const tdSt = document.createElement("td");
            const stPill = document.createElement("span");
            stPill.className = `status-pill ${rec.is_active ? "approved" : "pickup"}`;
            stPill.textContent = rec.is_active ? "Ativo" : "Pausado";
            tdSt.appendChild(stPill);

            const tdAct = document.createElement("td");
            tdAct.style.display = "flex";
            tdAct.style.gap = "6px";
            const tglBtn = document.createElement("button");
            tglBtn.type = "button";
            tglBtn.className = "admin-btn admin-btn-ghost";
            tglBtn.style.padding = "5px 10px";
            tglBtn.style.fontSize = "0.78rem";
            tglBtn.textContent = rec.is_active ? "Pausar" : "Ativar";
            tglBtn.addEventListener("click", async () => {
              await adminApi(`/api/v1/admin/integrations/recipients/${rec.id}/toggle`, { method: "PATCH" });
              await loadIntegrationsPanel();
            });
            const delBtn = document.createElement("button");
            delBtn.type = "button";
            delBtn.className = "admin-btn admin-btn-danger";
            delBtn.style.padding = "5px 10px";
            delBtn.style.fontSize = "0.78rem";
            delBtn.textContent = "Remover";
            delBtn.addEventListener("click", async () => {
              await adminApi(`/api/v1/admin/integrations/recipients/${rec.id}`, { method: "DELETE" });
              await loadIntegrationsPanel();
            });
            tdAct.append(tglBtn, delBtn);
            tr.append(tdName, tdPhone, tdSt, tdAct);
            couriersTbody.appendChild(tr);
          });
        }
      }

      // Historico de disparos WhatsApp
      const logTbody = document.getElementById("dispatch-logs-tbody");
      if (logTbody) {
        logTbody.textContent = "";
        if (!logs.length) {
          const tr = document.createElement("tr");
          const td = document.createElement("td");
          td.colSpan = 5;
          td.style.color = "var(--muted)";
          td.textContent = "Nenhum disparo registrado ainda.";
          tr.appendChild(td);
          logTbody.appendChild(tr);
        } else {
          const statusLabelMap = {
            sent: "Enviado ✓",
            pending_retry: "Pendente / Erro",
            failed: "Falhou",
            logged_only: "Somente log local",
          };
          logs.forEach((lg) => {
            const tr = document.createElement("tr");
            const tdEv = document.createElement("td");
            tdEv.textContent = lg.event_type;
            const tdRef = document.createElement("td");
            tdRef.textContent = lg.reference_code || "-";
            const tdRec = document.createElement("td");
            tdRec.textContent = `${lg.recipient_name}${lg.recipient_phone ? ` (${lg.recipient_phone})` : ""}`;
            const tdSt = document.createElement("td");
            tdSt.textContent = statusLabelMap[lg.status] || lg.status;
            const tdErr = document.createElement("td");
            tdErr.style.fontSize = "0.78rem";
            tdErr.style.color = lg.error_message ? "var(--danger)" : "var(--success)";
            tdErr.textContent = lg.error_message || (lg.status === "sent" ? "Entregue ao Wuzapi ✓" : "-");
            tr.append(tdEv, tdRef, tdRec, tdSt, tdErr);
            logTbody.appendChild(tr);
          });
        }
      }

      // Carrega prazo atual de reserva avulsa na aba Configuracoes
      try {
        const cfgSnap = await adminApi("/api/v1/store/config");
        const ttlInput = document.getElementById("reservation-ttl-minutes-input");
        if (ttlInput && document.activeElement !== ttlInput && cfgSnap.reservation_ttl_minutes) {
          ttlInput.value = String(cfgSnap.reservation_ttl_minutes);
        }
      } catch {
        /* mantem valor SSR */
      }

      // Status atual do 2FA da conta admin
      try {
        const tfaSt = await adminApi("/api/v1/auth/2fa/status");
        const tfaPill = document.getElementById("admin-2fa-status-pill");
        const tfaMeta = document.getElementById("admin-2fa-status-meta");
        if (tfaPill) {
          tfaPill.className = `status-pill ${tfaSt.totp_verified ? "approved" : "pending"}`;
          tfaPill.textContent = tfaSt.totp_verified ? "2FA Ativo ✓" : "2FA Pendente";
        }
        if (tfaMeta) {
          tfaMeta.textContent = `Chaves de recuperação restantes no seu arquivo .txt: ${tfaSt.remaining_recovery_codes ?? 0}.`;
        }
      } catch {
        /* ignora caso sessao ainda nao esteja completa */
      }
    } catch {
      /* erro de autenticacao tratado pelo servidor */
    }
  }

  let wuzapiPollTimer = null;
  function syncWuzapiPolling(shouldPoll) {
    if (shouldPoll && !wuzapiPollTimer) {
      wuzapiPollTimer = window.setInterval(async () => {
        try {
          const st = await adminApi("/api/v1/admin/integrations/wuzapi/status");
          await loadIntegrationsPanel();
          if (st.logged_in) {
            const feed = document.getElementById("wuzapi-feedback");
            if (feed) {
              feed.style.color = "var(--success)";
              feed.textContent = "WhatsApp conectado e pareado com sucesso!";
            }
          }
        } catch {
          /* ignora erro transitorio de polling */
        }
      }, 2500);
    } else if (!shouldPoll && wuzapiPollTimer) {
      window.clearInterval(wuzapiPollTimer);
      wuzapiPollTimer = null;
    }
  }

  function initIntegrationsControls() {
    document.getElementById("integrations-refresh-btn")?.addEventListener("click", loadIntegrationsPanel);
    document.getElementById("settings-refresh-btn")?.addEventListener("click", loadIntegrationsPanel);

    document.getElementById("google-connect-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("google-feedback");
      if (feed) feed.textContent = "";
      try {
        const res = await adminApi("/api/v1/admin/integrations/google/authorize");
        window.location.href = res.authorize_url;
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("google-sync-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("google-feedback");
      try {
        const res = await adminApi("/api/v1/admin/integrations/google/sync", { method: "POST" });
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = `Sincronizado: ${res.checked} evento(s) verificados, ${res.updated} atualizado(s), ${res.cancelled} cancelado(s).`;
        }
        await loadIntegrationsPanel();
        await loadOperationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("google-disconnect-btn")?.addEventListener("click", async () => {
      await adminApi("/api/v1/admin/integrations/google/disconnect", { method: "POST" });
      await loadIntegrationsPanel();
    });

    document.getElementById("mp-oauth-connect-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("mp-feedback");
      if (feed) feed.textContent = "";
      try {
        const sbx = document.getElementById("mp-sandbox-toggle")?.checked ?? true;
        const res = await adminApi(
          `/api/v1/admin/integrations/mercadopago/authorize?return_to=${encodeURIComponent("/admin")}&sandbox=${sbx ? "true" : "false"}`
        );
        window.location.href = res.authorize_url;
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("mp-local-sandbox-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("mp-feedback");
      try {
        await adminApi("/api/v1/admin/integrations/mercadopago/connect-sandbox", {
          method: "POST",
          body: JSON.stringify({}),
        });
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Sandbox local do Mercado Pago ativado! O /checkout online de testes está liberado.";
        }
        await loadIntegrationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("mp-save-settings-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("mp-feedback");
      try {
        await adminApi("/api/v1/admin/integrations/mercadopago/settings", {
          method: "PUT",
          body: JSON.stringify({
            sandbox_enabled: Boolean(document.getElementById("mp-sandbox-toggle")?.checked),
            checkout_enabled: Boolean(document.getElementById("mp-checkout-toggle")?.checked),
          }),
        });
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Configurações Mercado Pago salvas!";
        }
        await loadIntegrationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("mp-token-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const feed = document.getElementById("mp-feedback");
      try {
        await adminApi("/api/v1/admin/integrations/mercadopago/connect-token", {
          method: "POST",
          body: JSON.stringify({
            access_token: document.getElementById("mp-token-input").value.trim(),
            webhook_secret: document.getElementById("mp-webhook-secret-input")?.value?.trim() || null,
            sandbox_enabled: true,
          }),
        });
        e.target.reset();
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Token Sandbox Mercado Pago validado e conectado!";
        }
        await loadIntegrationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("mp-disconnect-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("mp-feedback");
      await adminApi("/api/v1/admin/integrations/mercadopago/disconnect", { method: "POST" });
      if (feed) {
        feed.style.color = "var(--muted)";
        feed.textContent = "Conta Mercado Pago desconectada.";
      }
      await loadIntegrationsPanel();
    });

    document.getElementById("wuzapi-config-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const feed = document.getElementById("wuzapi-feedback");
      try {
        await adminApi("/api/v1/admin/integrations/wuzapi/config", {
          method: "PUT",
          body: JSON.stringify({
            base_url: document.getElementById("wuzapi-base-url").value.trim(),
            user_token: document.getElementById("wuzapi-user-token").value.trim() || null,
            webhook_secret: document.getElementById("wuzapi-webhook-secret").value.trim() || null,
          }),
        });
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Configuração Wuzapi salva com criptografia.";
        }
        await loadIntegrationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("wuzapi-connect-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("wuzapi-feedback");
      const btn = document.getElementById("wuzapi-connect-btn");
      if (btn) btn.disabled = true;
      if (feed) {
        feed.style.color = "var(--ak-blue)";
        feed.textContent = "Conectando ao Wuzapi e preparando o QR Code...";
      }
      try {
        const res = await adminApi("/api/v1/admin/integrations/wuzapi/provision", {
          method: "POST",
          body: JSON.stringify({
            base_url: document.getElementById("wuzapi-base-url")?.value.trim() || null,
            admin_token: document.getElementById("wuzapi-admin-token")?.value.trim() || null,
            user_token: document.getElementById("wuzapi-user-token")?.value.trim() || null,
            webhook_secret: document.getElementById("wuzapi-webhook-secret")?.value.trim() || null,
          }),
        });
        if (feed) {
          feed.style.color = res.logged_in ? "var(--success)" : "var(--ak-blue)";
          feed.textContent = res.logged_in
            ? "WhatsApp já está conectado e pareado!"
            : "QR Code pronto! Aponte a câmera do WhatsApp da loja abaixo.";
        }
        await loadIntegrationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    document.getElementById("wuzapi-status-btn")?.addEventListener("click", async () => {
      await adminApi("/api/v1/admin/integrations/wuzapi/status");
      await loadIntegrationsPanel();
    });

    document.getElementById("wuzapi-disconnect-btn")?.addEventListener("click", async () => {
      await adminApi("/api/v1/admin/integrations/wuzapi/disconnect", { method: "POST" });
      await loadIntegrationsPanel();
    });

    document.getElementById("wuzapi-test-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const feed = document.getElementById("wuzapi-feedback");
      const phone = document.getElementById("wuzapi-test-phone")?.value.trim();
      if (!phone) return;
      try {
        await adminApi("/api/v1/admin/integrations/wuzapi/test", {
          method: "POST",
          body: JSON.stringify({ phone }),
        });
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = `Mensagem de teste enviada para ${phone}!`;
        }
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("recipients-test-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("recipient-feedback");
      if (feed) {
        feed.style.color = "var(--ak-blue)";
        feed.textContent = "Enviando alerta de teste para os responsáveis cadastrados...";
      }
      try {
        const res = await adminApi("/api/v1/admin/integrations/recipients/test", {
          method: "POST",
          body: JSON.stringify({}),
        });
        const firstErr = (res.results || [])
          .flatMap((r) => r.deliveries || [])
          .find((d) => d.error)?.error;
        if (feed) {
          feed.style.color = res.total_sent > 0 ? "var(--success)" : "var(--danger)";
          feed.textContent =
            res.total_sent > 0
              ? `Sucesso: ${res.total_sent} mensagem(ns) entregue(s) ao WhatsApp dos setores!`
              : `Nenhuma mensagem entregue (${firstErr || "verifique o pareamento Wuzapi e os destinatários"}).`;
        }
        await loadIntegrationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("dispatch-retry-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("dispatch-feedback");
      try {
        const res = await adminApi("/api/v1/admin/integrations/dispatch-logs/retry", {
          method: "POST",
        });
        if (feed) {
          feed.style.color = res.sent > 0 ? "var(--success)" : "var(--muted)";
          feed.textContent = `Reenvio concluído: verificados ${res.checked || 0} · enviados ${res.sent || 0} · pendentes ${res.deferred || 0} · falhas ${res.failed || 0}.`;
        }
        await loadIntegrationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("reservation-timeout-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const feed = document.getElementById("reservation-ttl-feedback");
      const rawVal = Number(document.getElementById("reservation-ttl-minutes-input")?.value || 5);
      try {
        const res = await adminApi("/api/v1/admin/store/reservation-timeout", {
          method: "PUT",
          body: JSON.stringify({ reservation_ttl_minutes: rawVal }),
        });
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = `Prazo das reservas avulsas salvo para ${res.reservation_ttl_minutes} minuto(s)!`;
        }
        const opsBadge = document.getElementById("ops-resv-ttl-badge");
        if (opsBadge && res.reservation_ttl_minutes) {
          opsBadge.textContent = `${res.reservation_ttl_minutes} min`;
        }
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("recipients-autofill-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("recipient-feedback");
      try {
        const res = await adminApi("/api/v1/admin/integrations/recipients/auto-fill-connected", {
          method: "POST",
        });
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = res.created_event_types?.length
            ? `WhatsApp ${res.phone} vinculado automaticamente aos setores configurados!`
            : `Todos os setores já possuíam configuração cadastrada.`;
        }
        await loadIntegrationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("courier-add-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const feed = document.getElementById("courier-feedback");
      try {
        await adminApi("/api/v1/admin/integrations/recipients", {
          method: "POST",
          body: JSON.stringify({
            event_type: "courier",
            recipient_name: document.getElementById("courier-name").value.trim(),
            whatsapp_phone: document.getElementById("courier-phone").value.trim(),
          }),
        });
        document.getElementById("courier-name").value = "";
        document.getElementById("courier-phone").value = "";
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Entregador adicionado com sucesso!";
        }
        await loadIntegrationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("couriers-test-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("courier-feedback");
      if (feed) {
        feed.style.color = "var(--ak-blue)";
        feed.textContent = "Enviando teste para os entregadores cadastrados...";
      }
      try {
        const res = await adminApi("/api/v1/admin/integrations/recipients/test", {
          method: "POST",
          body: JSON.stringify({ event_type: "courier" }),
        });
        const firstErr = (res.results || [])
          .flatMap((r) => r.deliveries || [])
          .find((d) => d.error)?.error;
        if (feed) {
          feed.style.color = res.total_sent > 0 ? "var(--success)" : "var(--danger)";
          feed.textContent =
            res.total_sent > 0
              ? `Sucesso: ${res.total_sent} mensagem(ns) entregue(s) aos entregadores!`
              : `Nenhuma mensagem entregue (${firstErr || "cadastre entregadores e verifique o Wuzapi"}).`;
        }
        await loadIntegrationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("recipient-add-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const feed = document.getElementById("recipient-feedback");
      try {
        await adminApi("/api/v1/admin/integrations/recipients", {
          method: "POST",
          body: JSON.stringify({
            event_type: document.getElementById("recipient-event-type").value,
            recipient_name: document.getElementById("recipient-name").value.trim(),
            whatsapp_phone: document.getElementById("recipient-phone").value.trim(),
          }),
        });
        document.getElementById("recipient-name").value = "";
        document.getElementById("recipient-phone").value = "";
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Responsável adicionado com sucesso!";
        }
        await loadIntegrationsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    let rotateChallengeToken = null;
    document.getElementById("admin-rotate-2fa-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const feed = document.getElementById("admin-2fa-rotate-feedback");
      const curCode = document.getElementById("admin-rotate-current-code")?.value.trim();
      if (!curCode) return;
      try {
        const res = await adminApi("/api/v1/auth/2fa/rotate", {
          method: "POST",
          body: JSON.stringify({ current_code: curCode }),
        });
        rotateChallengeToken = res.challenge_token;
        const box = document.getElementById("admin-2fa-rotate-box");
        const img = document.getElementById("admin-2fa-rotate-qr");
        const dlBtn = document.getElementById("admin-2fa-rotate-download-btn");
        if (box && img) {
          img.src = res.totp_qr_data_uri;
          triggerRecoveryFileDownload(dlBtn, "alphatrix-admin-2fa-novas-chaves.txt", res);
          box.hidden = false;
        }
        if (feed) {
          feed.style.color = "var(--ak-blue)";
          feed.textContent = "Escaneie o novo QR Code no autenticador ou baixe o arquivo .txt, depois confirme o código abaixo.";
        }
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("admin-rotate-confirm-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const feed = document.getElementById("admin-2fa-rotate-feedback");
      const newCode = document.getElementById("admin-rotate-new-code")?.value.trim();
      if (!rotateChallengeToken || !newCode) return;
      try {
        await adminApi("/api/v1/auth/2fa/verify", {
          method: "POST",
          body: JSON.stringify({ challenge_token: rotateChallengeToken, code: newCode }),
        });
        rotateChallengeToken = null;
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Novo 2FA ativado e validado com sucesso!";
        }
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });
  }

  function renderGeminiStatusCard(g) {
    const pill = document.getElementById("gemini-status-pill");
    const llmEl = document.getElementById("gemini-llm-model");
    const imgEl = document.getElementById("gemini-image-model");
    const imgToggle = document.getElementById("gemini-enable-image-toggle");
    const imgWrap = document.getElementById("gemini-image-model-wrap");
    const imgSelect = document.getElementById("gemini-image-model-select");
    const prodImgOpt = document.getElementById("wm-prod-generate-image-opt");
    const diagEl = document.getElementById("gemini-diag-msg");
    const listEl = document.getElementById("gemini-models-list");
    const imgEnabled = Boolean(g.ai_image_generation_enabled);

    if (llmEl) llmEl.textContent = g.llm_model || "-";
    if (imgEl) imgEl.textContent = imgEnabled ? `${g.image_model || "-"} (Ativo)` : "Desligada (Opcional — usa fotos próprias)";
    if (imgToggle) imgToggle.checked = imgEnabled;
    if (imgWrap) imgWrap.hidden = !imgEnabled;
    if (prodImgOpt && !prodImgOpt.dataset.userTouched) {
      prodImgOpt.checked = imgEnabled;
    }

    if (imgSelect) {
      const modelsPool = Array.isArray(g.available_image_models) && g.available_image_models.length
        ? g.available_image_models
        : Array.isArray(g.candidate_image_models)
        ? g.candidate_image_models
        : [];
      const curVal = g.image_model || imgSelect.value;
      modelsPool.forEach((mName) => {
        const clean = String(mName || "").replace(/^models\//, "");
        if (!clean) return;
        const exists = Array.from(imgSelect.options).some((opt) => opt.value === clean);
        if (!exists) {
          const opt = document.createElement("option");
          opt.value = clean;
          opt.textContent = clean;
          imgSelect.appendChild(opt);
        }
      });
      if (curVal) imgSelect.value = curVal;
    }

    if (pill) {
      if (!g.configured) {
        pill.className = "status-pill pending";
        pill.textContent = "Chave API ausente";
      } else if (g.live_checked && g.llm_working === true && !imgEnabled) {
        pill.className = "status-pill approved";
        pill.textContent = "Gemini Ativo ✓";
      } else if (g.live_checked && g.image_generation_working === true) {
        pill.className = "status-pill approved";
        pill.textContent = "Visão & Imagem Ativos ✓";
      } else if (g.live_checked && imgEnabled && g.image_quota_status === "free_tier_zero_limit") {
        pill.className = "status-pill pending";
        pill.textContent = "Visão Ativa · Imagem requer plano pago";
      } else if (g.live_checked && g.llm_model_available) {
        pill.className = "status-pill approved";
        pill.textContent = "Gemini Conectado ✓";
      } else {
        pill.className = "status-pill approved";
        pill.textContent = "Chave Configurada ✓";
      }
    }
    if (diagEl) {
      if (!g.configured || g.image_quota_status === "error" || g.llm_working === false) {
        diagEl.style.color = "var(--danger)";
      } else if (imgEnabled && (g.image_quota_status === "free_tier_zero_limit" || g.image_quota_status === "quota_exceeded")) {
        diagEl.style.color = "#b45309";
      } else {
        diagEl.style.color = "var(--success)";
      }
      diagEl.textContent = g.diagnostic_message || "";
    }
    if (listEl) {
      listEl.textContent =
        imgEnabled && Array.isArray(g.available_image_models) && g.available_image_models.length
          ? `Modelos opcionais de imagem detectados: ${g.available_image_models.join(", ")}`
          : "";
    }
  }

  // Gestao de Estoque simplificada: consulta e ajuste rapido de saldo
  async function loadStockSearchResults(query = "") {
    const tbody = document.getElementById("stock-search-tbody");
    if (!tbody) return;
    try {
      const qs = query ? `?q=${encodeURIComponent(query)}&limit=30` : "?limit=30";
      const data = await adminApi(`/api/v1/admin/website/search${qs}`);
      const items = data.items || [];
      tbody.textContent = "";
      if (!items.length) {
        renderTableMessage(tbody, "Nenhum produto encontrado para essa consulta.", "var(--muted)");
        return;
      }
      items.forEach((p) => {
        const tr = document.createElement("tr");
        const tdSku = document.createElement("td");
        tdSku.textContent = p.sku;
        const tdName = document.createElement("td");
        tdName.textContent = p.name;
        const tdPrice = document.createElement("td");
        tdPrice.textContent = formatBRL(p.price);

        const tdQty = document.createElement("td");
        const qtyInput = document.createElement("input");
        qtyInput.type = "number";
        qtyInput.min = "0";
        qtyInput.className = "admin-input";
        qtyInput.style.width = "88px";
        qtyInput.style.padding = "5px 8px";
        qtyInput.value = String(p.inventory?.sellable_quantity ?? 0);
        tdQty.appendChild(qtyInput);

        const tdAct = document.createElement("td");
        const saveBtn = document.createElement("button");
        saveBtn.type = "button";
        saveBtn.className = "admin-btn admin-btn-ghost";
        saveBtn.style.padding = "5px 10px";
        saveBtn.style.fontSize = "0.78rem";
        saveBtn.textContent = "Atualizar Saldo";
        saveBtn.onclick = async () => {
          const feed = document.getElementById("stock-adjust-feedback");
          saveBtn.disabled = true;
          try {
            const newQty = Math.max(0, Number(qtyInput.value || 0));
            await adminApi(`/api/v1/admin/website/products/${p.id}`, {
              method: "PUT",
              body: JSON.stringify({ quantity_available: newQty }),
            });
            if (feed) {
              feed.style.color = "var(--success)";
              feed.textContent = `Estoque de ${p.sku} atualizado para ${newQty} unidade(s).`;
            }
            await loadProductsPanel();
          } catch (err) {
            if (feed) {
              feed.style.color = "var(--danger)";
              feed.textContent = err.message;
            }
          } finally {
            saveBtn.disabled = false;
          }
        };
        tdAct.appendChild(saveBtn);
        tr.append(tdSku, tdName, tdPrice, tdQty, tdAct);
        tbody.appendChild(tr);
      });
    } catch (err) {
      renderTableMessage(tbody, err.message, "var(--danger)");
    }
  }

  function initStockManagementControls() {
    document.getElementById("stock-search-form")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const q = document.getElementById("stock-search-query")?.value?.trim() || "";
      await loadStockSearchResults(q);
    });
  }

  // Produtos Inteligentes: cadastro, revisao IA + Nano Banana e publicacao apos aprovacao
  let activeReviewState = { productId: null, versionId: null };

  function renderAIReviewPanel(review) {
    const panel = document.getElementById("wm-ai-review-panel");
    if (!panel || !review) return;
    activeReviewState = {
      productId: review.product_id,
      versionId: review.version_id,
    };
    panel.hidden = false;

    const skuEl = document.getElementById("wm-rev-sku");
    const priceEl = document.getElementById("wm-rev-price");
    const stockEl = document.getElementById("wm-rev-stock");
    const statusPill = document.getElementById("wm-ai-preview-status");
    if (skuEl) skuEl.textContent = review.sku || "-";
    if (priceEl) priceEl.textContent = formatBRL(review.official_price);
    if (stockEl) stockEl.textContent = `${review.quantity_available ?? 0} un.`;
    if (statusPill) {
      statusPill.className = "status-pill pending";
      statusPill.textContent = `Versão v${review.version_number || 1} · Aguardando aprovação`;
    }

    const origImg = document.getElementById("wm-ai-img-original");
    const genImg = document.getElementById("wm-ai-img-generated");
    const imgWarnEl = document.getElementById("wm-ai-image-warning");
    const applyImgEl = document.getElementById("wm-rev-apply-image");
    if (origImg) origImg.src = review.original_image_url || "/static/images/favicon.svg";
    if (genImg) genImg.src = review.proposed_image_url || review.original_image_url || "";
    if (imgWarnEl) {
      if (review.image_warning || review.image_generation_status === "quota_blocked") {
        imgWarnEl.hidden = false;
        imgWarnEl.textContent = review.image_warning || "Nano Banana sem cota neste momento — foto original preservada junto ao título e descrição gerados por IA.";
      } else {
        imgWarnEl.hidden = true;
        imgWarnEl.textContent = "";
      }
    }
    if (applyImgEl) {
      applyImgEl.checked = review.image_generation_status !== "quota_blocked";
    }
    const metaParts = [];
    if (review.image_generation_status === "generated" && review.image_model) {
      metaParts.push(`Imagem IA: ${review.image_model}`);
    } else {
      metaParts.push("Foto original do lojista preservada");
    }
    if (review.vision_summary) metaParts.push(review.vision_summary);

    const origTitle = document.getElementById("wm-rev-orig-title");
    const origDesc = document.getElementById("wm-rev-orig-desc");
    const aiTitle = document.getElementById("wm-rev-ai-title");
    const aiDesc = document.getElementById("wm-rev-ai-desc");
    const metaEl = document.getElementById("wm-ai-preview-meta");

    if (origTitle) origTitle.textContent = review.original_title || "";
    if (origDesc) origDesc.textContent = review.original_description || "";
    if (aiTitle) aiTitle.value = review.proposed_title || "";
    if (aiDesc) aiDesc.value = review.proposed_description || "";
    if (metaEl) {
      const highlights = Array.isArray(review.highlights) && review.highlights.length
        ? `Destaques: ${review.highlights.join(" · ")}`
        : "";
      if (highlights) metaParts.push(highlights);
      metaEl.textContent = metaParts.filter(Boolean).join(" | ");
    }
    const revFeed = document.getElementById("wm-rev-feedback");
    if (revFeed) revFeed.textContent = "";
    panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function resetProductForm() {
    const form = document.getElementById("wm-product-form");
    if (form) form.reset();
    const editId = document.getElementById("wm-edit-product-id");
    const skuInput = document.getElementById("wm-prod-sku");
    const skuRandomBtn = document.getElementById("wm-prod-sku-random-btn");
    const titleEl = document.getElementById("wm-product-form-title");
    const cancelBtn = document.getElementById("wm-cancel-edit-btn");
    if (editId) editId.value = "";
    if (skuInput) skuInput.readOnly = false;
    if (skuRandomBtn) skuRandomBtn.disabled = false;
    if (titleEl) titleEl.textContent = "Cadastrar ou Revisar Produto";
    if (cancelBtn) cancelBtn.hidden = true;
  }

  async function saveOrUpdateProductForm({ publishImmediately }) {
    const editId = document.getElementById("wm-edit-product-id")?.value?.trim();
    const payload = {
      name: document.getElementById("wm-prod-name").value.trim(),
      sku: document.getElementById("wm-prod-sku").value.trim(),
      category_id: Number(document.getElementById("wm-prod-category").value),
      price: Number(document.getElementById("wm-prod-price").value),
      quantity_available: Number(document.getElementById("wm-prod-stock").value || 0),
      description: document.getElementById("wm-prod-desc").value.trim(),
      publish_immediately: publishImmediately,
    };

    const product = editId
      ? await adminApi(`/api/v1/admin/website/products/${editId}`, {
          method: "PUT",
          body: JSON.stringify({
            name: payload.name,
            category_id: payload.category_id,
            price: payload.price,
            quantity_available: payload.quantity_available,
            description: payload.description,
            publish_immediately: publishImmediately,
          }),
        })
      : await adminApi("/api/v1/admin/website/products", {
          method: "POST",
          body: JSON.stringify(payload),
        });

    const imgInput = document.getElementById("wm-prod-image");
    if (imgInput?.files?.[0]) {
      const fd = new FormData();
      fd.append("file", imgInput.files[0]);
      fd.append("role", "original");
      fd.append("is_primary", publishImmediately ? "true" : "false");
      await adminApi(`/api/v1/admin/website/products/${product.id}/images`, {
        method: "POST",
        body: fd,
      });
    }
    return product;
  }

  async function runAIReviewOnProduct(productId, { styleHint, instructions, customPrompt = null, generateImage = null, requireImage = false }) {
    const body = {
      style_hint: styleHint || "clean_studio",
      instructions: instructions || null,
      custom_prompt: customPrompt || null,
      require_image: Boolean(requireImage),
    };
    if (generateImage !== null && generateImage !== undefined) {
      body.generate_image = Boolean(generateImage);
    }
    return adminApi(`/api/v1/admin/website/products/${productId}/ai-review`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  }

  async function loadProductsPanel() {
    const tbody = document.getElementById("wm-products-tbody");
    const catSelect = document.getElementById("wm-prod-category");
    if (!tbody) return;
    try {
      const [catRes, prodRes] = await Promise.all([
        adminApi("/api/v1/admin/website/categories"),
        adminApi("/api/v1/admin/website/products"),
      ]);
      const pill = document.getElementById("wm-showcase-pill");
      const badgeCount = document.getElementById("tab-website-count");
      if (pill) pill.textContent = `Vitrine: ${prodRes.showcase_count} / ${prodRes.showcase_limit}`;
      if (badgeCount) badgeCount.textContent = String(prodRes.total || 0);

      if (catSelect) {
        const prevVal = catSelect.value;
        catSelect.textContent = "";
        (catRes.items || []).forEach((c) => {
          const opt = document.createElement("option");
          opt.value = String(c.id);
          opt.textContent = c.name;
          catSelect.appendChild(opt);
        });
        if (prevVal) catSelect.value = prevVal;
      }

      tbody.textContent = "";
      const items = prodRes.items || [];
      if (!items.length) {
        renderTableMessage(tbody, "Nenhum produto cadastrado ainda.", "var(--muted)");
        return;
      }

      items.forEach((p) => {
        const tr = document.createElement("tr");
        const cells = [
          p.sku,
          p.name,
          formatBRL(p.price),
          String(p.inventory?.sellable_quantity ?? 0),
          p.workflow_status || "PUBLISHED",
          p.is_featured ? `Destaque #${p.showcase_position || ""}` : "Catálogo",
        ];
        cells.forEach((val) => {
          const td = document.createElement("td");
          td.textContent = val;
          tr.appendChild(td);
        });

        const actTd = document.createElement("td");
        actTd.style.display = "flex";
        actTd.style.gap = "6px";
        actTd.style.flexWrap = "wrap";

        const revBtn = document.createElement("button");
        revBtn.type = "button";
        revBtn.className = "admin-btn admin-btn-primary";
        revBtn.style.padding = "4px 8px";
        revBtn.style.fontSize = "0.75rem";
        revBtn.textContent = "✨ Revisar IA";
        revBtn.onclick = async () => {
          const feed = document.getElementById("wm-product-feedback");
          revBtn.disabled = true;
          if (feed) {
            feed.style.color = "var(--ak-blue)";
            feed.textContent = `Analisando ${p.sku} e otimizando título e descrição...`;
          }
          try {
            const styleHint = document.getElementById("wm-prod-ai-style")?.value || "clean_studio";
            const instructions = document.getElementById("wm-prod-ai-instructions")?.value?.trim() || null;
            const wantImg = Boolean(document.getElementById("wm-prod-generate-image-opt")?.checked);
            const rev = await runAIReviewOnProduct(p.id, { styleHint, instructions, generateImage: wantImg });
            renderAIReviewPanel(rev);
            if (feed) {
              const quotaFallback = rev.image_generation_status === "quota_blocked";
              feed.style.color = quotaFallback ? "#b45309" : "var(--success)";
              feed.textContent = quotaFallback
                ? `Título e descrição v${rev.version_number} gerados para ${p.sku} (foto original mantida). Aprove abaixo se desejar.`
                : `Prévia v${rev.version_number} gerada para ${p.sku} com foto preservada. Compare e aprove abaixo.`;
            }
          } catch (err) {
            if (feed) {
              feed.style.color = "var(--danger)";
              feed.textContent = err.message;
            }
          } finally {
            revBtn.disabled = false;
          }
        };
        actTd.appendChild(revBtn);

        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "admin-btn admin-btn-ghost";
        editBtn.style.padding = "4px 8px";
        editBtn.style.fontSize = "0.75rem";
        editBtn.textContent = "Editar";
        editBtn.onclick = () => {
          document.getElementById("wm-edit-product-id").value = String(p.id);
          document.getElementById("wm-prod-name").value = p.name;
          const skuIn = document.getElementById("wm-prod-sku");
          skuIn.value = p.sku;
          skuIn.readOnly = true;
          const skuRand = document.getElementById("wm-prod-sku-random-btn");
          if (skuRand) skuRand.disabled = true;
          if (catSelect && p.category_id) catSelect.value = String(p.category_id);
          document.getElementById("wm-prod-price").value = String(p.price);
          document.getElementById("wm-prod-stock").value = String(p.inventory?.sellable_quantity ?? 0);
          document.getElementById("wm-prod-desc").value = p.description || "";
          document.getElementById("wm-product-form-title").textContent = `Editando Produto ${p.sku}`;
          document.getElementById("wm-cancel-edit-btn").hidden = false;
          document.getElementById("wm-product-form").scrollIntoView({ behavior: "smooth", block: "nearest" });
        };
        actTd.appendChild(editBtn);

        const featBtn = document.createElement("button");
        featBtn.type = "button";
        featBtn.className = "admin-btn admin-btn-ghost";
        featBtn.style.padding = "4px 8px";
        featBtn.style.fontSize = "0.75rem";
        featBtn.textContent = p.is_featured ? "Remover Vitrine" : "★ Vitrine";
        featBtn.onclick = async () => {
          try {
            await adminApi(`/api/v1/admin/website/products/${p.id}/showcase`, {
              method: "POST",
              body: JSON.stringify({ is_featured: !p.is_featured }),
            });
            await loadProductsPanel();
          } catch (err) {
            const feed = document.getElementById("wm-product-feedback");
            if (feed) {
              feed.style.color = "var(--danger)";
              feed.textContent = err.message;
            }
          }
        };
        actTd.appendChild(featBtn);

        const histBtn = document.createElement("button");
        histBtn.type = "button";
        histBtn.className = "admin-btn admin-btn-ghost";
        histBtn.style.padding = "4px 8px";
        histBtn.style.fontSize = "0.75rem";
        histBtn.textContent = "Histórico";
        histBtn.onclick = async () => {
          const h = await adminApi(`/api/v1/admin/website/products/${p.id}/history`);
          const box = document.getElementById("wm-history-box");
          if (box) {
            box.hidden = false;
            box.textContent = JSON.stringify(h.versions, null, 2);
          }
        };
        actTd.appendChild(histBtn);

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "admin-btn admin-btn-danger";
        delBtn.style.padding = "4px 8px";
        delBtn.style.fontSize = "0.75rem";
        delBtn.textContent = "Excluir";
        delBtn.onclick = async () => {
          if (!confirm(`Desativar o produto "${p.name}" (${p.sku}) da vitrine?`)) return;
          await adminApi(`/api/v1/admin/website/products/${p.id}`, { method: "DELETE" });
          await loadProductsPanel();
          await loadStockSearchResults(document.getElementById("stock-search-query")?.value?.trim() || "");
        };
        actTd.appendChild(delBtn);

        tr.appendChild(actTd);
        tbody.appendChild(tr);
      });
    } catch (err) {
      renderTableMessage(tbody, err.message, "var(--danger)");
    }
  }

  function initProductsControls() {
    document.getElementById("wm-refresh-btn")?.addEventListener("click", loadProductsPanel);
    document.getElementById("wm-cancel-edit-btn")?.addEventListener("click", resetProductForm);
    document.getElementById("wm-prod-sku-random-btn")?.addEventListener("click", async () => {
      const btn = document.getElementById("wm-prod-sku-random-btn");
      const skuInput = document.getElementById("wm-prod-sku");
      const feed = document.getElementById("wm-product-feedback");
      if (!skuInput || skuInput.readOnly) return;
      if (btn) btn.disabled = true;
      try {
        const res = await adminApi("/api/v1/admin/website/products/next-sku");
        if (res && res.sku) {
          skuInput.value = res.sku;
          skuInput.focus();
          if (feed) {
            feed.style.color = "var(--success)";
            feed.textContent = res.based_on
              ? `Código ${res.sku} gerado em sequência após ${res.based_on}.`
              : `Código inicial ${res.sku} gerado automaticamente.`;
          }
        }
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message || "Não foi possível gerar o próximo SKU.";
        }
      } finally {
        if (btn && !skuInput.readOnly) btn.disabled = false;
      }
    });

    document.getElementById("wm-category-form")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const input = document.getElementById("wm-new-category");
      const feed = document.getElementById("wm-product-feedback");
      const name = input?.value?.trim();
      if (!name) return;
      try {
        await adminApi("/api/v1/admin/website/categories", {
          method: "POST",
          body: JSON.stringify({ name }),
        });
        input.value = "";
        await loadProductsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("wm-review-ai-btn")?.addEventListener("click", async () => {
      const form = document.getElementById("wm-product-form");
      const feed = document.getElementById("wm-product-feedback");
      const btn = document.getElementById("wm-review-ai-btn");
      if (form && !form.reportValidity()) return;

      const prodOptCheckbox = document.getElementById("wm-prod-generate-image-opt");
      prodOptCheckbox?.addEventListener("change", () => {
        prodOptCheckbox.dataset.userTouched = "1";
      });

      const editId = document.getElementById("wm-edit-product-id")?.value?.trim();
      const imgFile = document.getElementById("wm-prod-image")?.files?.[0];
      if (!editId && !imgFile) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = "Envie a foto do produto antes de gerar a prévia com IA.";
        }
        return;
      }

      btn.disabled = true;
      if (feed) {
        feed.style.color = "var(--ak-blue)";
        feed.textContent = "Salvando rascunho e otimizando título e descrição com Gemini...";
      }
      try {
        const saved = await saveOrUpdateProductForm({ publishImmediately: false });
        document.getElementById("wm-edit-product-id").value = String(saved.id);
        const skuEl = document.getElementById("wm-prod-sku");
        if (skuEl) skuEl.readOnly = true;
        const skuRand = document.getElementById("wm-prod-sku-random-btn");
        if (skuRand) skuRand.disabled = true;
        document.getElementById("wm-cancel-edit-btn").hidden = false;

        const styleHint = document.getElementById("wm-prod-ai-style")?.value || "clean_studio";
        const instructions = document.getElementById("wm-prod-ai-instructions")?.value?.trim() || null;
        const wantImg = Boolean(document.getElementById("wm-prod-generate-image-opt")?.checked);
        const review = await runAIReviewOnProduct(saved.id, { styleHint, instructions, generateImage: wantImg });
        renderAIReviewPanel(review);
        if (feed) {
          const quotaFallback = review.image_generation_status === "quota_blocked";
          feed.style.color = quotaFallback ? "#b45309" : "var(--success)";
          feed.textContent = quotaFallback
            ? `Título e descrição gerados para ${saved.sku} (foto original mantida). Revise e publique abaixo.`
            : `Prévia gerada para ${saved.sku}. Revise texto e foto e aprove para publicar.`;
        }
        await loadProductsPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = `Falha ao processar com IA: ${err.message} (dados originais preservados).`;
        }
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("wm-product-form")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const feed = document.getElementById("wm-product-feedback");
      try {
        const saved = await saveOrUpdateProductForm({ publishImmediately: true });
        resetProductForm();
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = `Produto ${saved.sku} salvo e publicado no catálogo.`;
        }
        await loadProductsPanel();
        await loadStockSearchResults(document.getElementById("stock-search-query")?.value?.trim() || "");
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("wm-rev-regenerate-btn")?.addEventListener("click", async () => {
      if (!activeReviewState.productId) return;
      const btn = document.getElementById("wm-rev-regenerate-btn");
      const revFeed = document.getElementById("wm-rev-feedback");
      btn.disabled = true;
      if (revFeed) {
        revFeed.style.color = "var(--ak-blue)";
        revFeed.textContent = "Gerando nova apresentação visual com o Nano Banana...";
      }
      try {
        const styleHint = document.getElementById("wm-prod-ai-style")?.value || "clean_studio";
        const customPrompt = document.getElementById("wm-rev-custom-prompt")?.value?.trim() || null;
        const rev = await runAIReviewOnProduct(activeReviewState.productId, {
          styleHint,
          instructions: document.getElementById("wm-prod-ai-instructions")?.value?.trim() || null,
          customPrompt,
          generateImage: true,
          requireImage: true,
        });
        renderAIReviewPanel(rev);
        if (revFeed) {
          revFeed.style.color = "var(--success)";
          revFeed.textContent = `Nova imagem v${rev.version_number} gerada! Compare e aprove quando estiver satisfeito.`;
        }
      } catch (err) {
        if (revFeed) {
          revFeed.style.color = "var(--danger)";
          revFeed.textContent = `${err.message} (clique para tentar novamente; os dados originais permanecem intactos).`;
        }
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("wm-rev-approve-btn")?.addEventListener("click", async () => {
      if (!activeReviewState.productId || !activeReviewState.versionId) return;
      const btn = document.getElementById("wm-rev-approve-btn");
      const revFeed = document.getElementById("wm-rev-feedback");
      const feed = document.getElementById("wm-product-feedback");
      btn.disabled = true;
      try {
        const published = await adminApi(
          `/api/v1/admin/website/products/${activeReviewState.productId}/ai-review/approve`,
          {
            method: "POST",
            body: JSON.stringify({
              version_id: activeReviewState.versionId,
              apply_title: document.getElementById("wm-rev-apply-title")?.checked !== false,
              apply_description: document.getElementById("wm-rev-apply-desc")?.checked !== false,
              apply_image: document.getElementById("wm-rev-apply-image")?.checked !== false,
              override_title: document.getElementById("wm-rev-ai-title")?.value?.trim() || null,
              override_description: document.getElementById("wm-rev-ai-desc")?.value?.trim() || null,
              publish: true,
            }),
          }
        );
        document.getElementById("wm-ai-review-panel").hidden = true;
        activeReviewState = { productId: null, versionId: null };
        resetProductForm();
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = `Produto ${published.sku} aprovado e publicado com preço (R$ ${published.price}) e estoque preservados!`;
        }
        await loadProductsPanel();
        await loadStockSearchResults(document.getElementById("stock-search-query")?.value?.trim() || "");
      } catch (err) {
        if (revFeed) {
          revFeed.style.color = "var(--danger)";
          revFeed.textContent = err.message;
        }
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("wm-rev-reject-btn")?.addEventListener("click", async () => {
      if (!activeReviewState.productId || !activeReviewState.versionId) return;
      const revFeed = document.getElementById("wm-rev-feedback");
      try {
        await adminApi(
          `/api/v1/admin/website/products/${activeReviewState.productId}/ai-review/reject`,
          {
            method: "POST",
            body: JSON.stringify({
              version_id: activeReviewState.versionId,
              reason: "Rejeitado pelo administrador na prévia",
            }),
          }
        );
        document.getElementById("wm-ai-review-panel").hidden = true;
        activeReviewState = { productId: null, versionId: null };
        const feed = document.getElementById("wm-product-feedback");
        if (feed) {
          feed.style.color = "var(--muted)";
          feed.textContent = "Proposta rejeitada. Dados e imagem originais foram preservados.";
        }
        await loadProductsPanel();
      } catch (err) {
        if (revFeed) {
          revFeed.style.color = "var(--danger)";
          revFeed.textContent = err.message;
        }
      }
    });

    const micBtn = document.getElementById("wm-desc-mic-btn");
    const micStatus = document.getElementById("wm-desc-mic-status");
    const descField = document.getElementById("wm-prod-desc");
    if (micBtn) {
      let rec = null;
      let streamRef = null;
      let chunks = [];
      let timerId = null;
      let secs = 0;

      const pickAudioMime = () => {
        if (typeof MediaRecorder === "undefined") return { mimeType: "", ext: ".webm" };
        const candidates = [
          { mimeType: "audio/webm;codecs=opus", ext: ".webm" },
          { mimeType: "audio/webm", ext: ".webm" },
          { mimeType: "audio/mp4", ext: ".m4a" },
          { mimeType: "audio/ogg;codecs=opus", ext: ".ogg" },
          { mimeType: "audio/ogg", ext: ".ogg" },
        ];
        for (const item of candidates) {
          if (typeof MediaRecorder.isTypeSupported === "function" && MediaRecorder.isTypeSupported(item.mimeType)) {
            return item;
          }
        }
        return { mimeType: "", ext: ".webm" };
      };

      const detectBlobFormat = async (blob, fallbackMime, fallbackExt) => {
        try {
          const head = new Uint8Array(await blob.slice(0, 12).arrayBuffer());
          if (head.length >= 4 && head[0] === 0x1a && head[1] === 0x45 && head[2] === 0xdf && head[3] === 0xa3) {
            return { mime: "audio/webm", ext: ".webm" };
          }
          if (head.length >= 4 && head[0] === 0x4f && head[1] === 0x67 && head[2] === 0x67 && head[3] === 0x53) {
            return { mime: "audio/ogg", ext: ".ogg" };
          }
          if (head.length >= 8 && head[4] === 0x66 && head[5] === 0x74 && head[6] === 0x79 && head[7] === 0x70) {
            return { mime: "audio/mp4", ext: ".m4a" };
          }
          if (
            head.length >= 12 &&
            head[0] === 0x52 && head[1] === 0x49 && head[2] === 0x46 && head[3] === 0x46 &&
            head[8] === 0x57 && head[9] === 0x41 && head[10] === 0x56 && head[11] === 0x45
          ) {
            return { mime: "audio/wav", ext: ".wav" };
          }
        } catch {
          /* mantem fallback MIME */
        }
        const clean = (fallbackMime || "audio/webm").split(";")[0].trim().toLowerCase();
        if (clean.includes("ogg")) return { mime: "audio/ogg", ext: ".ogg" };
        if (clean.includes("mp4") || clean.includes("m4a")) return { mime: "audio/mp4", ext: ".m4a" };
        if (clean.includes("wav")) return { mime: "audio/wav", ext: ".wav" };
        return { mime: clean || "audio/webm", ext: fallbackExt || ".webm" };
      };

      const cleanupMic = () => {
        if (timerId !== null) {
          clearInterval(timerId);
          timerId = null;
        }
        if (streamRef) {
          streamRef.getTracks().forEach((t) => t.stop());
          streamRef = null;
        }
        micBtn.classList.remove("recording");
        micBtn.textContent = "🎤 Falar Descrição";
      };

      micBtn.addEventListener("click", async () => {
        if (rec && rec.state === "recording") {
          rec.stop();
          return;
        }
        if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function" || typeof MediaRecorder === "undefined") {
          if (micStatus) {
            micStatus.style.color = "var(--danger)";
            micStatus.textContent = "Microfone indisponível neste navegador. Digite a descrição manualmente.";
          }
          return;
        }
        try {
          const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
          streamRef = stream;
          const picked = pickAudioMime();
          rec = picked.mimeType ? new MediaRecorder(stream, { mimeType: picked.mimeType }) : new MediaRecorder(stream);
          chunks = [];
          secs = 0;

          rec.addEventListener("dataavailable", (evt) => {
            if (evt.data && evt.data.size > 0) chunks.push(evt.data);
          });

          rec.addEventListener("stop", async () => {
            const snapshot = chunks.slice();
            const firstMime = snapshot.find((c) => c && c.type)?.type || "";
            const usedMime = rec?.mimeType || firstMime || picked.mimeType || "audio/webm";
            rec = null;
            chunks = [];
            cleanupMic();

            const blob = new Blob(snapshot, { type: usedMime });
            if (!blob.size || blob.size < 200) {
              if (micStatus) {
                micStatus.style.color = "var(--muted)";
                micStatus.textContent = "Gravação muito curta. Fale mais perto do microfone.";
              }
              return;
            }
            micBtn.disabled = true;
            if (micStatus) {
              micStatus.style.color = "var(--ak-blue)";
              micStatus.textContent = "Transcrevendo áudio para a Descrição Original...";
            }
            try {
              const detected = await detectBlobFormat(blob, usedMime, picked.ext);
              const audioFile = new File([blob], `produto_voz${detected.ext}`, { type: detected.mime });
              const fd = new FormData();
              fd.append("file", audioFile);
              const out = await adminApi("/api/v1/admin/website/products/transcribe-description", {
                method: "POST",
                body: fd,
              });
              if (descField && out.transcript) {
                const existing = descField.value.trim();
                descField.value = existing ? `${existing} ${out.transcript}` : out.transcript;
                descField.focus();
              }
              if (micStatus) {
                micStatus.style.color = "var(--success)";
                micStatus.textContent = "Descrição preenchida por voz! Revise se desejar.";
              }
            } catch (err) {
              if (micStatus) {
                micStatus.style.color = "var(--danger)";
                micStatus.textContent = err.message;
              }
            } finally {
              micBtn.disabled = false;
            }
          });

          rec.start(250);
          micBtn.classList.add("recording");
          micBtn.textContent = "⏹️ Parar e Preencher";
          if (micStatus) {
            micStatus.style.color = "#dc2626";
            micStatus.textContent = "Gravando 00:00 — clique para concluir";
          }
          timerId = setInterval(() => {
            secs += 1;
            const mm = String(Math.floor(secs / 60)).padStart(2, "0");
            const ss = String(secs % 60).padStart(2, "0");
            if (micStatus) {
              micStatus.textContent = `Gravando ${mm}:${ss} — clique para concluir`;
            }
            if (secs >= 60 && rec && rec.state === "recording") {
              rec.stop();
            }
          }, 1000);
        } catch (err) {
          cleanupMic();
          const denied = err && (err.name === "NotAllowedError" || err.name === "PermissionDeniedError");
          if (micStatus) {
            micStatus.style.color = "var(--danger)";
            micStatus.textContent = denied
              ? "Permissão de microfone negada. Libere no navegador para usar a gravação."
              : "Não foi possível acessar o microfone deste dispositivo.";
          }
        }
      });
    }
  }

  // Modulo Website (Identidade, Logotipo Manual/IA, Favicon e Temas Fixos) protegido por 2FA
  let cachedActiveBranding = null;
  let cachedThemePresets = [];
  let previewingThemeSlug = "";

  function applyThemeTokensGloballyInAdmin(cfg) {
    if (!cfg) return;
    const t = cfg.theme_tokens || {};
    const root = document.documentElement.style;
    if (t.primary_color) root.setProperty("--ax-primary", t.primary_color);
    if (t.secondary_color) root.setProperty("--ax-secondary", t.secondary_color);
    if (t.accent_color) root.setProperty("--ax-accent", t.accent_color);
    if (t.bg_color) root.setProperty("--ax-bg", t.bg_color);
    if (t.surface_color) root.setProperty("--ax-surface", t.surface_color);
    if (t.text_color) root.setProperty("--ax-text", t.text_color);
    if (t.text_muted_color) root.setProperty("--ax-text-muted", t.text_muted_color);
    if (t.hero_bg_color) root.setProperty("--ax-hero-bg", t.hero_bg_color);
    if (t.hero_text_color) root.setProperty("--ax-hero-text", t.hero_text_color);

    const brandEl = document.getElementById("admin-header-brand-name");
    const tagEl = document.getElementById("admin-header-tagline");
    if (brandEl && cfg.store_name) brandEl.textContent = cfg.store_name;
    if (tagEl && cfg.tagline) tagEl.textContent = cfg.tagline;
    if (cfg.store_name) document.title = `Painel Administrativo — ${cfg.store_name}`;

    const customFav = cfg.favicon_url || t.favicon_url || "";
    const logoUrl = cfg.logo_url || t.logo_url || "";
    const effectiveFavicon = customFav || logoUrl || "/static/images/favicon.svg";
    const favLink = document.getElementById("site-favicon-link");
    const favPrevImg = document.getElementById("ws-favicon-preview-img");
    const favPrevTitle = document.getElementById("ws-favicon-preview-title");
    const favCaption = document.getElementById("ws-active-favicon-caption");
    if (favLink) favLink.href = effectiveFavicon;
    if (favPrevImg) favPrevImg.src = effectiveFavicon;
    if (favPrevTitle && cfg.store_name) favPrevTitle.textContent = `${cfg.store_name} — Aba do Navegador`;
    if (favCaption) {
      favCaption.textContent = customFav
        ? `Ícone personalizado ativo (${customFav})`
        : logoUrl
        ? "Usando logotipo da loja na aba do navegador"
        : "Usando ícone padrão do sistema";
    }
  }

  function findSelectedThemePreset() {
    const slug = previewingThemeSlug || cachedActiveBranding?.active_theme_slug || "";
    return cachedThemePresets.find((item) => item.slug === slug) || null;
  }

  function renderLiveThemePreview() {
    const selectedPreset = findSelectedThemePreset();
    const t = selectedPreset?.theme_tokens || cachedActiveBranding?.theme_tokens || {};
    const p = t.primary_color || "#0f1115";
    const s = t.secondary_color || "#252932";
    const a = t.accent_color || "#ff4d00";
    const bg = t.bg_color || "#eceff4";
    const sf = t.surface_color || "#ffffff";
    const tx = t.text_color || "#0f1115";
    const tm = t.text_muted_color || "#556070";
    const hbg = t.hero_bg_color || "#8d949e";
    const htx = t.hero_text_color || "#ffffff";

    const card = document.getElementById("ws-live-preview-card");
    const badge = document.getElementById("ws-prev-badge");
    const heroBox = document.getElementById("ws-prev-hero-box");
    const heroTitle = document.getElementById("ws-prev-hero-title");
    const themeLabel = document.getElementById("ws-theme-selected-label");
    const box = document.getElementById("ws-prev-surface-box");
    const muted = document.getElementById("ws-prev-muted-text");
    const cta = document.getElementById("ws-prev-cta");
    const brandPrev = document.getElementById("ws-prev-brand");
    const sloganPrev = document.getElementById("ws-prev-slogan");
    const applyBtn = document.getElementById("ws-theme-apply-btn");

    const storeLabel = document.getElementById("ws-store-name")?.value || cachedActiveBranding?.store_name || "ALPHATRIX";
    const activeSlug = cachedActiveBranding?.active_theme_slug || "";
    if (brandPrev) brandPrev.textContent = storeLabel;
    if (heroTitle) heroTitle.textContent = document.getElementById("ws-hero-title")?.value?.trim() || storeLabel;
    if (sloganPrev) sloganPrev.textContent = document.getElementById("ws-tagline")?.value || cachedActiveBranding?.tagline || "";
    if (themeLabel) {
      themeLabel.textContent = selectedPreset
        ? `${selectedPreset.name}${selectedPreset.slug === activeSlug ? " (Ativo)" : " (Pré-visualização)"}`
        : "Tema atual";
    }
    if (badge) {
      badge.textContent = selectedPreset?.vibe || "Tema Fixo";
      badge.style.background = p;
      badge.style.color = "#ffffff";
    }
    if (card) {
      card.style.background = `linear-gradient(135deg, ${bg} 0%, ${sf} 100%)`;
      card.style.color = tx;
      card.style.borderColor = s;
    }
    if (heroBox) {
      heroBox.style.background = hbg;
      heroBox.style.color = htx;
      heroBox.style.border = `1px solid ${htx}44`;
    }
    if (box) {
      box.style.background = sf;
      box.style.border = `1px solid ${s}33`;
    }
    if (muted) {
      muted.style.color = tm;
      if (selectedPreset?.description) muted.textContent = selectedPreset.description;
    }
    if (cta) {
      cta.style.background = a;
      cta.style.color = "#ffffff";
    }
    if (applyBtn) {
      const isAlreadyActive = Boolean(selectedPreset && selectedPreset.slug === activeSlug);
      applyBtn.disabled = !selectedPreset || isAlreadyActive;
      applyBtn.textContent = isAlreadyActive
        ? `✅ Tema "${selectedPreset.name}" já está ativo`
        : `✅ Aplicar "${selectedPreset?.name || "Tema Selecionado"}" em Todo o Projeto`;
    }
  }

  async function applyFixedThemeSlug(slug) {
    if (!slug) return;
    const feed = document.getElementById("ws-theme-feedback");
    if (feed) {
      feed.style.color = "var(--ak-blue)";
      feed.textContent = "Aplicando tema visual em todo o projeto...";
    }
    try {
      const updated = await adminApi(`/api/v1/admin/website/themes/${encodeURIComponent(slug)}/apply`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      if (cachedActiveBranding) {
        cachedActiveBranding = {
          ...cachedActiveBranding,
          ...updated,
          available_themes: cachedThemePresets,
        };
      } else {
        cachedActiveBranding = updated;
      }
      previewingThemeSlug = updated.active_theme_slug || slug;
      applyThemeTokensGloballyInAdmin(updated);
      renderFixedThemePresets(cachedActiveBranding);
      if (feed) {
        feed.style.color = "var(--success)";
        feed.textContent = `Tema "${updated.applied_preset?.name || slug}" aplicado e salvo em todo o sistema!`;
      }
    } catch (err) {
      if (feed) {
        feed.style.color = "var(--danger)";
        feed.textContent = err.message;
      }
    }
  }

  async function renderFixedThemePresets(state) {
    const grid = document.getElementById("ws-themes-grid");
    if (!grid) return;

    let presets = Array.isArray(state?.available_themes) ? state.available_themes : cachedThemePresets;
    if (!presets.length) {
      try {
        const res = await adminApi("/api/v1/admin/website/themes");
        presets = Array.isArray(res?.items) ? res.items : [];
      } catch {
        presets = [];
      }
    }
    cachedThemePresets = presets;

    const activeSlug = state?.active_theme_slug || cachedActiveBranding?.active_theme_slug || "";
    if (!previewingThemeSlug || !presets.some((item) => item.slug === previewingThemeSlug)) {
      previewingThemeSlug = activeSlug || presets[0]?.slug || "";
    }

    grid.textContent = "";
    const storeLabel = document.getElementById("ws-store-name")?.value || state?.store_name || "ALPHATRIX";

    presets.forEach((preset) => {
      const t = preset.theme_tokens || {};
      const isActive = preset.slug === activeSlug;
      const isSelected = preset.slug === previewingThemeSlug;

      const card = document.createElement("div");
      card.className = `theme-preset-card${isActive ? " is-active" : ""}${isSelected ? " is-selected" : ""}`;
      card.setAttribute("role", "listitem");
      card.dataset.themeSlug = preset.slug;

      const miniHero = document.createElement("div");
      miniHero.className = "theme-mini-hero";
      miniHero.style.background = t.hero_bg_color || "#8d949e";
      miniHero.style.color = t.hero_text_color || "#ffffff";

      const heroBrand = document.createElement("span");
      heroBrand.className = "theme-mini-hero-brand";
      heroBrand.textContent = storeLabel;

      const heroPill = document.createElement("span");
      heroPill.className = "theme-mini-hero-pill";
      heroPill.style.background = t.accent_color || "#ff4d00";
      heroPill.style.color = "#ffffff";
      heroPill.textContent = isActive ? "Ativo" : "Destaque";

      miniHero.append(heroBrand, heroPill);

      const body = document.createElement("div");
      body.className = "theme-mini-body";

      const head = document.createElement("div");
      head.className = "theme-card-head";
      const title = document.createElement("strong");
      title.textContent = preset.name;
      head.appendChild(title);

      if (isActive) {
        const badge = document.createElement("span");
        badge.className = "status-pill approved";
        badge.textContent = "Ativo ✓";
        head.appendChild(badge);
      } else if (isSelected) {
        const badge = document.createElement("span");
        badge.className = "status-pill pending";
        badge.textContent = "Em prévia";
        head.appendChild(badge);
      }

      const vibe = document.createElement("div");
      vibe.className = "theme-card-vibe";
      vibe.textContent = preset.vibe || preset.inspired_by || "";

      const swatches = document.createElement("div");
      swatches.className = "theme-swatch-row";
      [
        ["Hero", t.hero_bg_color],
        ["Primária", t.primary_color],
        ["Destaque", t.accent_color],
        ["Fundo", t.bg_color],
      ].forEach(([label, color]) => {
        const dot = document.createElement("span");
        dot.className = "theme-swatch-dot";
        dot.style.background = color || "#0f1115";
        dot.title = label;
        swatches.appendChild(dot);
      });

      const actions = document.createElement("div");
      actions.className = "theme-card-actions";

      const previewBtn = document.createElement("button");
      previewBtn.type = "button";
      previewBtn.className = "admin-btn admin-btn-ghost";
      previewBtn.textContent = "Pré-visualizar";
      previewBtn.onclick = (ev) => {
        ev.stopPropagation();
        previewingThemeSlug = preset.slug;
        renderFixedThemePresets(cachedActiveBranding);
      };

      const applyCardBtn = document.createElement("button");
      applyCardBtn.type = "button";
      applyCardBtn.className = `admin-btn ${isActive ? "admin-btn-ghost" : "admin-btn-primary"}`;
      applyCardBtn.disabled = isActive;
      applyCardBtn.textContent = isActive ? "Em Uso ✓" : "Aplicar";
      applyCardBtn.onclick = (ev) => {
        ev.stopPropagation();
        previewingThemeSlug = preset.slug;
        applyFixedThemeSlug(preset.slug);
      };

      actions.append(previewBtn, applyCardBtn);
      body.append(head, vibe, swatches, actions);
      card.append(miniHero, body);

      card.addEventListener("click", () => {
        previewingThemeSlug = preset.slug;
        renderFixedThemePresets(cachedActiveBranding);
      });

      grid.appendChild(card);
    });

    renderLiveThemePreview();
  }

  function renderLogoProposals(state) {
    const activePreview = document.getElementById("ws-active-logo-preview");
    const activeCaption = document.getElementById("ws-active-logo-caption");
    const logoUrl = state.logo_url || state.theme_tokens?.logo_url || "";
    const logoMark = state.theme_tokens?.logo_mark || (state.store_name || "AX").slice(0, 2).toUpperCase();
    if (activePreview) {
      activePreview.textContent = "";
      if (logoUrl) {
        const img = document.createElement("img");
        img.src = logoUrl;
        img.alt = state.store_name || "Logotipo";
        activePreview.appendChild(img);
      } else {
        const markSpan = document.createElement("span");
        markSpan.style.fontWeight = "900";
        markSpan.style.fontSize = "1.2rem";
        markSpan.textContent = logoMark;
        activePreview.appendChild(markSpan);
      }
    }
    if (activeCaption) {
      activeCaption.textContent = logoUrl
        ? `Imagem ativa (${logoUrl}) aplicada globalmente`
        : `Usando monograma tipográfico "${logoMark}"`;
    }

    const grid = document.getElementById("ws-logo-proposals-grid");
    if (!grid) return;
    grid.textContent = "";
    const proposals = state.logo_proposals || [];
    if (!proposals.length) {
      const p = document.createElement("p");
      p.style.color = "var(--muted)";
      p.style.fontSize = "0.84rem";
      p.textContent = "Nenhuma proposta de logotipo enviada ou gerada ainda.";
      grid.appendChild(p);
      return;
    }

    proposals.forEach((prop) => {
      const card = document.createElement("div");
      card.className = `logo-proposal-card${prop.status === "APPROVED" ? " is-approved" : ""}`;

      const thumb = document.createElement("div");
      thumb.className = "logo-proposal-thumb";
      const img = document.createElement("img");
      img.src = prop.preview_url;
      img.alt = prop.prompt_description || "Proposta de logotipo";
      thumb.appendChild(img);

      const meta = document.createElement("div");
      meta.style.fontSize = "0.76rem";
      meta.style.color = "var(--muted)";
      meta.textContent = `${prop.source === "nano_banana_ai" ? "IA Nano Banana" : "Upload Manual"} · ${prop.status}`;

      const actRow = document.createElement("div");
      actRow.style.display = "flex";
      actRow.style.gap = "6px";

      const apBtn = document.createElement("button");
      apBtn.type = "button";
      apBtn.className = "admin-btn admin-btn-primary";
      apBtn.style.padding = "5px 10px";
      apBtn.style.fontSize = "0.74rem";
      apBtn.style.flex = "1";
      apBtn.textContent = prop.status === "APPROVED" ? "Ativo ✓" : "Aprovar";
      apBtn.onclick = async () => {
        const updated = await adminApi("/api/v1/admin/website/branding/logo/decide", {
          method: "POST",
          body: JSON.stringify({ proposal_id: prop.proposal_id, approve: true }),
        });
        cachedActiveBranding = updated;
        applyThemeTokensGloballyInAdmin(updated);
        renderLogoProposals(updated);
        const feed = document.getElementById("ws-logo-feedback");
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Logotipo aprovado e aplicado em todo o sistema!";
        }
      };

      const rejBtn = document.createElement("button");
      rejBtn.type = "button";
      rejBtn.className = "admin-btn admin-btn-danger";
      rejBtn.style.padding = "5px 8px";
      rejBtn.style.fontSize = "0.74rem";
      rejBtn.textContent = "Rejeitar";
      rejBtn.onclick = async () => {
        const updated = await adminApi("/api/v1/admin/website/branding/logo/decide", {
          method: "POST",
          body: JSON.stringify({ proposal_id: prop.proposal_id, approve: false }),
        });
        cachedActiveBranding = updated;
        renderLogoProposals(updated);
      };

      actRow.append(apBtn, rejBtn);
      card.append(thumb, meta, actRow);
      grid.appendChild(card);
    });
  }

  async function loadWebsiteBrandingPanel() {
    const gate = document.getElementById("website-2fa-gate");
    const ws = document.getElementById("website-config-workspace");
    const statusPill = document.getElementById("website-2fa-status-pill");
    const lockBadge = document.getElementById("tab-branding-lock-badge");
    const lockBtn = document.getElementById("website-lock-btn");
    if (!gate || !ws) return;

    try {
      const lockSt = await adminApi("/api/v1/admin/website/branding/status");
      if (!lockSt.unlocked) {
        gate.hidden = false;
        ws.hidden = true;
        if (lockBtn) lockBtn.hidden = true;
        if (lockBadge) lockBadge.textContent = "🔒";
        if (statusPill) {
          statusPill.className = "status-pill pending";
          statusPill.textContent = "🔒 Protegido por 2FA";
        }
        return;
      }

      const data = await adminApi("/api/v1/admin/website/branding");
      cachedActiveBranding = data;
      gate.hidden = true;
      ws.hidden = false;
      if (lockBtn) lockBtn.hidden = false;
      if (lockBadge) lockBadge.textContent = "✓";
      if (statusPill) {
        statusPill.className = "status-pill approved";
        statusPill.textContent = "🔓 Liberado via 2FA";
      }

      document.getElementById("ws-store-name").value = data.store_name || "";
      document.getElementById("ws-tagline").value = data.tagline || "";
      document.getElementById("ws-legal-name").value = data.legal_name || "";
      document.getElementById("ws-address").value = data.address || "";
      document.getElementById("ws-support-channels").value = data.support_channels || "";
      const heroTitleEl = document.getElementById("ws-hero-title");
      if (heroTitleEl) heroTitleEl.value = (data.theme_tokens || {}).hero_title || "";

      renderLogoProposals(data);
      previewingThemeSlug = data.active_theme_slug || "";
      await renderFixedThemePresets(data);
      applyThemeTokensGloballyInAdmin(data);
    } catch {
      gate.hidden = false;
      ws.hidden = true;
    }
  }

  function initWebsiteBrandingControls() {
    document.getElementById("website-2fa-unlock-form")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const feed = document.getElementById("website-2fa-feedback");
      const code = document.getElementById("website-2fa-code")?.value?.trim();
      if (!code) return;
      try {
        await adminApi("/api/v1/admin/website/branding/unlock-2fa", {
          method: "POST",
          body: JSON.stringify({ code }),
        });
        document.getElementById("website-2fa-code").value = "";
        if (feed) feed.textContent = "";
        await loadWebsiteBrandingPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("website-lock-btn")?.addEventListener("click", async () => {
      await adminApi("/api/v1/admin/website/branding/lock-2fa", { method: "POST" });
      await loadWebsiteBrandingPanel();
    });

    document.getElementById("website-identity-form")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const feed = document.getElementById("website-identity-feedback");
      try {
        const updated = await adminApi("/api/v1/admin/website/branding/identity", {
          method: "PUT",
          body: JSON.stringify({
            store_name: document.getElementById("ws-store-name").value.trim(),
            tagline: document.getElementById("ws-tagline").value.trim(),
            legal_name: document.getElementById("ws-legal-name").value.trim(),
            address: document.getElementById("ws-address").value.trim(),
            support_channels: document.getElementById("ws-support-channels").value.trim(),
            hero_title: document.getElementById("ws-hero-title")?.value?.trim() || "",
          }),
        });
        cachedActiveBranding = updated;
        applyThemeTokensGloballyInAdmin(updated);
        renderLogoProposals(updated);
        renderLiveThemePreview();
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Identidade institucional salva e aplicada em todo o sistema!";
        }
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("ws-logo-upload-form")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const feed = document.getElementById("ws-logo-feedback");
      const file = document.getElementById("ws-logo-file")?.files?.[0];
      if (!file) return;
      try {
        const fd = new FormData();
        fd.append("file", file);
        await adminApi("/api/v1/admin/website/branding/logo/upload", { method: "POST", body: fd });
        ev.target.reset();
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Logotipo enviado para comparação. Clique em Aprovar abaixo para aplicar no site.";
        }
        await loadWebsiteBrandingPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("ws-logo-ai-form")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const feed = document.getElementById("ws-logo-feedback");
      const btn = document.getElementById("ws-logo-ai-btn");
      btn.disabled = true;
      if (feed) {
        feed.style.color = "var(--ak-blue)";
        feed.textContent = "Gerando proposta de logotipo com Nano Banana...";
      }
      try {
        await adminApi("/api/v1/admin/website/branding/logo/ai-generate", {
          method: "POST",
          body: JSON.stringify({
            style_hint: document.getElementById("ws-logo-ai-style").value,
            prompt_description: document.getElementById("ws-logo-ai-prompt").value.trim(),
          }),
        });
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Nova proposta gerada! Compare abaixo, regenere se desejar ou clique em Aprovar.";
        }
        await loadWebsiteBrandingPanel();
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = `${err.message} (tente novamente ou envie manualmente).`;
        }
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("ws-logo-clear-btn")?.addEventListener("click", async () => {
      const updated = await adminApi("/api/v1/admin/website/branding/logo/clear", { method: "POST" });
      cachedActiveBranding = updated;
      applyThemeTokensGloballyInAdmin(updated);
      renderLogoProposals(updated);
      const feed = document.getElementById("ws-logo-feedback");
      if (feed) {
        feed.style.color = "var(--muted)";
        feed.textContent = "Logo revertido para monograma padrão.";
      }
    });

    document.getElementById("ws-favicon-form")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const feed = document.getElementById("ws-favicon-feedback");
      const file = document.getElementById("ws-favicon-file")?.files?.[0];
      if (!file) return;
      try {
        const fd = new FormData();
        fd.append("file", file);
        const updated = await adminApi("/api/v1/admin/website/branding/favicon/upload", {
          method: "POST",
          body: fd,
        });
        cachedActiveBranding = updated;
        applyThemeTokensGloballyInAdmin(updated);
        ev.target.reset();
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = "Ícone da aba do navegador atualizado em todo o site!";
        }
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    document.getElementById("ws-favicon-clear-btn")?.addEventListener("click", async () => {
      const feed = document.getElementById("ws-favicon-feedback");
      try {
        const updated = await adminApi("/api/v1/admin/website/branding/favicon/clear", {
          method: "POST",
        });
        cachedActiveBranding = updated;
        applyThemeTokensGloballyInAdmin(updated);
        if (feed) {
          feed.style.color = "var(--muted)";
          feed.textContent = "Ícone da aba restaurado para o padrão.";
        }
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      }
    });

    ["ws-store-name", "ws-tagline", "ws-hero-title"].forEach((id) => {
      document.getElementById(id)?.addEventListener("input", () => {
        renderLiveThemePreview();
      });
    });

    document.getElementById("ws-theme-apply-btn")?.addEventListener("click", async () => {
      const targetSlug = previewingThemeSlug || cachedActiveBranding?.active_theme_slug;
      await applyFixedThemeSlug(targetSlug);
    });

    document.getElementById("ws-theme-reset-btn")?.addEventListener("click", () => {
      previewingThemeSlug = cachedActiveBranding?.active_theme_slug || cachedThemePresets[0]?.slug || "";
      renderFixedThemePresets(cachedActiveBranding);
      const feed = document.getElementById("ws-theme-feedback");
      if (feed) {
        feed.style.color = "var(--muted)";
        feed.textContent = "Pré-visualização restaurada para o tema ativo no site.";
      }
    });

    document.getElementById("gemini-enable-image-toggle")?.addEventListener("change", (ev) => {
      const wrap = document.getElementById("gemini-image-model-wrap");
      if (wrap) wrap.hidden = !ev.target.checked;
    });

    document.getElementById("gemini-model-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const sel = document.getElementById("gemini-image-model-select");
      const toggle = document.getElementById("gemini-enable-image-toggle");
      const feed = document.getElementById("gemini-config-feedback");
      const btn = document.getElementById("gemini-save-model-btn");
      if (btn) btn.disabled = true;
      try {
        const res = await adminApi("/api/v1/admin/integrations/gemini-config", {
          method: "PUT",
          body: JSON.stringify({
            ai_image_generation_enabled: Boolean(toggle?.checked),
            image_model: sel?.value || "gemini-2.5-flash-image",
          }),
        });
        renderGeminiStatusCard(res);
        if (feed) {
          feed.style.color = "var(--success)";
          feed.textContent = res.ai_image_generation_enabled
            ? `Geração opcional de imagens ativada (${res.image_model}).`
            : "Preferência salva: geração de imagens por IA desligada (clientes usam fotos próprias).";
        }
      } catch (err) {
        if (feed) {
          feed.style.color = "var(--danger)";
          feed.textContent = err.message;
        }
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    document.getElementById("gemini-check-live-btn")?.addEventListener("click", async () => {
      const btn = document.getElementById("gemini-check-live-btn");
      const diagEl = document.getElementById("gemini-diag-msg");
      const prevText = btn?.textContent || "";
      if (btn) {
        btn.disabled = true;
        btn.textContent = "⏳ Testando conexão Gemini...";
      }
      if (diagEl) {
        diagEl.style.color = "var(--muted)";
        diagEl.textContent = "Executando teste na API Gemini...";
      }
      try {
        const res = await adminApi("/api/v1/admin/integrations/gemini-status?live=true&probe=true");
        renderGeminiStatusCard(res);
      } catch (err) {
        if (diagEl) {
          diagEl.style.color = "var(--danger)";
          diagEl.textContent = err.message;
        }
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = prevText || "🔍 Testar Conexão Gemini";
        }
      }
    });
  }

  async function refreshAll() {
    await Promise.all([
      loadDashboardAnalytics(),
      loadStatus(),
      loadDocuments(),
      loadStockSearchResults(),
      loadHandoffs(),
      loadOperationsPanel(),
      loadIntegrationsPanel(),
      loadProductsPanel(),
      loadWebsiteBrandingPanel(),
    ]);
  }

  document.getElementById("admin-refresh-all")?.addEventListener("click", refreshAll);
  document.getElementById("ops-refresh-btn")?.addEventListener("click", loadOperationsPanel);
  document.addEventListener("DOMContentLoaded", () => {
    initAdminTabs();
    initDashboardControls();
    initStockManagementControls();
    initIntegrationsControls();
    initProductsControls();
    initWebsiteBrandingControls();
    refreshAll();
  });
})();
