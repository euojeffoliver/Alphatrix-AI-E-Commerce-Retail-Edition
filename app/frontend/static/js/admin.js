/* Painel administrativo AKITEM: upload de PDFs, status dos vetores e teste de busca */
(function () {
  "use strict";

  async function adminApi(url, options = {}) {
    const headers = options.body instanceof FormData ? {} : { "Content-Type": "application/json" };
    const resp = await fetch(url, {
      credentials: "same-origin",
      headers: { ...headers, ...(options.headers || {}) },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const msg = data?.error?.message || data?.detail || `HTTP ${resp.status}`;
      throw new Error(msg);
    }
    return data;
  }

  // Login do painel administrativo com 2FA obrigatorio (TOTP)
  const setupForm = document.getElementById("admin-setup-form");
  const loginForm = document.getElementById("admin-login-form");
  const twoFaPanel = document.getElementById("admin-2fa-panel");
  const twoFaForm = document.getElementById("admin-2fa-form");
  let pendingAdminChallenge = null;

  function bindAdminRecoveryActions(codes) {
    const copyBtn = document.getElementById("admin-2fa-copy-codes-btn");
    const dlBtn = document.getElementById("admin-2fa-download-codes-btn");
    const formatted = [
      "AKITEM AI Commerce - Códigos de recuperação 2FA (uso único)",
      "Guarde em local seguro:",
      ...(codes || []),
    ].join("\n");

    if (copyBtn) {
      copyBtn.onclick = async () => {
        try {
          await navigator.clipboard.writeText((codes || []).join("\n"));
          copyBtn.textContent = "Códigos copiados!";
          setTimeout(() => { copyBtn.textContent = "Copiar códigos"; }, 2200);
        } catch {
          copyBtn.textContent = "Copie os códigos acima";
        }
      };
    }

    if (dlBtn) {
      dlBtn.onclick = () => {
        const blob = new Blob([formatted + "\n"], { type: "text/plain;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = "akitem-admin-recovery-codes.txt";
        document.body.appendChild(link);
        link.click();
        link.remove();
        URL.revokeObjectURL(url);
      };
    }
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
      const secEl = document.getElementById("admin-2fa-secret");
      const recEl = document.getElementById("admin-2fa-recovery-list");
      if (qrEl && res.totp_qr_data_uri) qrEl.src = res.totp_qr_data_uri;
      if (secEl) secEl.textContent = res.totp_manual_secret || "";
      if (recEl) {
        recEl.textContent = "";
        (res.recovery_codes || []).forEach((c) => {
          const item = document.createElement("code");
          item.style.padding = "4px 6px";
          item.style.background = "#fff";
          item.style.border = "1px solid var(--border)";
          item.style.borderRadius = "6px";
          item.textContent = c;
          recEl.appendChild(item);
        });
      }
      bindAdminRecoveryActions(res.recovery_codes || []);
    }
    document.getElementById("admin-2fa-code")?.focus();
  }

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
        if (res.requires_2fa) {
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
        if (res.user?.role !== "admin") {
          await adminApi("/api/v1/auth/logout", { method: "POST" }).catch(() => {});
          throw new Error("Acesso negado: esta conta não possui perfil de administrador.");
        }
        if (res.requires_2fa) {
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
        if (res.user?.role !== "admin") {
          await adminApi("/api/v1/auth/logout", { method: "POST" }).catch(() => {});
          throw new Error("Acesso negado: esta conta não possui perfil de administrador.");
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
      const stateEl = document.getElementById("kpi-index-state");
      if (docsEl) docsEl.textContent = `${st.indexed_documents} / ${st.total_documents}`;
      if (vecEl) vecEl.textContent = String(st.indexed_vectors);
      const tabVecCount = document.getElementById("tab-vectors-count");
      if (tabVecCount) tabVecCount.textContent = String(st.indexed_vectors);
      const apiAlert = document.getElementById("rag-api-key-alert");
      if (apiAlert) apiAlert.hidden = Boolean(st.gemini_api_key_configured);
      if (stateEl) {
        if (!st.gemini_api_key_configured) {
          stateEl.textContent = "Erro de API KEY";
          stateEl.style.color = "var(--danger)";
        } else {
          stateEl.textContent = st.vector_store_exists ? "Ativo ✓" : "Pronto para PDFs";
          stateEl.style.color = "";
        }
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
        tdStats.textContent = `${doc.page_count} pág. · ${doc.chunk_count} vetores`;

        const tdStatus = document.createElement("td");
        const pill = document.createElement("span");
        pill.className = `status-pill status-${doc.status}`;
        pill.textContent = doc.status === "indexed" ? "Indexado" : doc.status;
        tdStatus.appendChild(pill);

        const tdActions = document.createElement("td");
        tdActions.style.display = "flex";
        tdActions.style.gap = "8px";

        const reindexBtn = document.createElement("button");
        reindexBtn.type = "button";
        reindexBtn.className = "admin-btn admin-btn-ghost";
        reindexBtn.style.padding = "6px 12px";
        reindexBtn.style.fontSize = "0.8rem";
        reindexBtn.textContent = "Reindexar";
        reindexBtn.addEventListener("click", async () => {
          const originalLabel = reindexBtn.textContent;
          reindexBtn.disabled = true;
          reindexBtn.textContent = "Vetorizando...";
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
          if (!confirm(`Excluir "${doc.original_filename}" e remover seus vetores do índice?`)) return;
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
    feedback.textContent = "Processando PDF e vetorizando no índice...";

    try {
      const doc = await adminApi("/api/v1/admin/documents/upload", { method: "POST", body: fd });
      feedback.style.color = "var(--success)";
      feedback.textContent = `✓ "${doc.original_filename}" vetorizado com sucesso (${doc.page_count} pág., ${doc.chunk_count} vetores)!`;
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
    renderConsoleBox(ragOutput, "Consultando documentos vetorizados...");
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

  // Alternancia entre Dashboard Comercial (inicial) e Base Vetorial (secundaria)
  function initAdminTabs() {
    const tabBtns = document.querySelectorAll('.admin-tabs-bar [data-admin-tab]');
    const panels = document.querySelectorAll('[data-tab-panel]');
    if (!tabBtns.length || !panels.length) return;

    const activateTab = (tabName) => {
      tabBtns.forEach((btn) => {
        const active = btn.dataset.adminTab === tabName;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
      panels.forEach((panel) => {
        panel.hidden = panel.dataset.tabPanel !== tabName;
      });
    };

    const params = new URLSearchParams(window.location.search);
    const initialTab = params.get("tab");
    if (initialTab && document.querySelector(`.admin-tabs-bar [data-admin-tab="${initialTab}"]`)) {
      activateTab(initialTab);
    }

    document.querySelectorAll("[data-admin-tab]").forEach((trigger) => {
      trigger.addEventListener("click", () => {
        const target = trigger.dataset.adminTab;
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
    grad.appendChild(svgEl("stop", { offset: "0%", "stop-color": "#0b3d91", "stop-opacity": "0.28" }));
    grad.appendChild(svgEl("stop", { offset: "100%", "stop-color": "#ffd600", "stop-opacity": "0.03" }));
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
      fill: "#0b3d91",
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

      renderSparkline("spark-revenue", data.sparklines.revenue, "#0b3d91");
      renderSparkline("spark-orders", data.sparklines.orders, "#d97706");
      renderSparkline("spark-customers", data.sparklines.customers, "#16a34a");
      renderSparkline("spark-conversion", data.sparklines.conversion, "#7c3aed");

      renderRevenueChart();
      renderChannelDonutAndCategories();
      renderTopProducts();
      renderOrdersFeed();
    } catch {
      /* erro de sessao ja tratado no servidor */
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
      renderOpsRows(
        "ops-reservations-tbody",
        data.reservations,
        "Nenhuma reserva para retirada registrada ainda.",
        5,
        (r) => [r.reservation_code, `${r.product_name} (${r.product_sku})`, r.quantity, r.notes, r.status]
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
    if (!document.getElementById("tab-panel-integrations")) return;
    try {
      const data = await adminApi("/api/v1/admin/integrations/status");
      const g = data.google_calendar || {};
      const w = data.wuzapi || {};
      const recs = data.recipients || [];
      const logs = data.dispatch_logs || [];

      const countEl = document.getElementById("tab-integrations-count");
      if (countEl) {
        const activeCount = (g.connected ? 1 : 0) + (w.logged_in ? 1 : 0);
        countEl.textContent = String(activeCount);
      }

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
      const activeEventSet = new Set(recs.filter((r) => r.is_active).map((r) => r.event_type));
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

      // Tabela de destinatarios
      const recTbody = document.getElementById("recipients-tbody");
      if (recTbody) {
        recTbody.textContent = "";
        if (!recs.length) {
          renderTableMessage(recTbody, "Nenhum responsável cadastrado. Adicione acima quem recebe reservas, trocas e agendamentos.", "var(--muted)");
        } else {
          recs.forEach((rec) => {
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

      // Historico de disparos WhatsApp
      const logTbody = document.getElementById("dispatch-logs-tbody");
      if (logTbody) {
        logTbody.textContent = "";
        if (!logs.length) {
          const tr = document.createElement("tr");
          const td = document.createElement("td");
          td.colSpan = 4;
          td.style.color = "var(--muted)";
          td.textContent = "Nenhum disparo registrado ainda.";
          tr.appendChild(td);
          logTbody.appendChild(tr);
        } else {
          logs.forEach((lg) => {
            const tr = document.createElement("tr");
            const tdEv = document.createElement("td");
            tdEv.textContent = lg.event_type;
            const tdRef = document.createElement("td");
            tdRef.textContent = lg.reference_code || "-";
            const tdRec = document.createElement("td");
            tdRec.textContent = `${lg.recipient_name}${lg.recipient_phone ? ` (${lg.recipient_phone})` : ""}`;
            const tdSt = document.createElement("td");
            tdSt.textContent = lg.status;
            tr.append(tdEv, tdRef, tdRec, tdSt);
            logTbody.appendChild(tr);
          });
        }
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
        const codesEl = document.getElementById("admin-2fa-rotate-codes");
        if (box && img && codesEl) {
          img.src = res.totp_qr_data_uri;
          codesEl.textContent = `Códigos de recuperação (uso único): ${(res.recovery_codes || []).join(" · ")}`;
          box.hidden = false;
        }
        if (feed) {
          feed.style.color = "var(--ak-blue)";
          feed.textContent = "Escaneie o novo QR Code no autenticador e confirme o código abaixo.";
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

  async function refreshAll() {
    await Promise.all([
      loadDashboardAnalytics(),
      loadStatus(),
      loadDocuments(),
      loadHandoffs(),
      loadOperationsPanel(),
      loadIntegrationsPanel(),
    ]);
  }

  document.getElementById("admin-refresh-all")?.addEventListener("click", refreshAll);
  document.getElementById("ops-refresh-btn")?.addEventListener("click", loadOperationsPanel);
  document.addEventListener("DOMContentLoaded", () => {
    initAdminTabs();
    initDashboardControls();
    initIntegrationsControls();
    refreshAll();
  });
})();
