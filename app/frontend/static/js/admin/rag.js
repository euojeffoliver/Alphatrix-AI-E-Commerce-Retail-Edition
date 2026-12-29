/* Modulo RAG & Base PDF do painel /admin: upload, sincronizacao vetorial FAISS e console de busca. */
(function () {
  "use strict";

  const A = window.AlphatrixAdmin;
  if (!A) return;

  const { adminApi, note, renderTableMessage, renderConsoleBox } = A;

  const byId = (id) => document.getElementById(id);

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
      header.style.color = "var(--ax-blue)";
      header.textContent = `${src.original_filename || src.filename} · Página ${src.page || "?"} · ${categoryName(src.category)}`;
      const excerpt = document.createElement("div");
      excerpt.style.marginTop = "6px";
      excerpt.style.color = "var(--ink)";
      excerpt.textContent = src.excerpt;
      card.append(header, excerpt);
      container.appendChild(card);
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
          stateEl.textContent = st.vector_store_exists ? "Atualizada" : "Pronta para importar";
          stateEl.style.color = "";
        }
      }

      try {
        const tfaSt = await adminApi("/api/v1/auth/2fa/status");
        const tfaPill = document.getElementById("admin-2fa-status-pill");
        const tfaMeta = document.getElementById("admin-2fa-status-meta");
        if (tfaPill) {
          tfaPill.className = `status-pill ${tfaSt.totp_verified ? "approved" : "pending"}`;
          tfaPill.textContent = tfaSt.totp_verified ? "2FA Ativo" : "2FA Pendente";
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

  const categoryName = (value) => (value === "catalogo" ? "Estoque e Catálogo" : "Políticas e Regras");
  const STATUS_NAMES = { indexed: "Sincronizado", processing: "Lendo", uploaded: "Enviado", failed: "Falhou" };
  let stockLists = [];

  // Duas listas de estoque valem juntas na busca: o gestor diz se a nova substitui a antiga
  function renderReplaceChoice() {
    const select = document.getElementById("pdf-replaces");
    if (!select) return;
    const chosen = select.value;
    select.textContent = "";
    select.append(new Option("Já existe uma lista. O que fazer?", ""));
    stockLists.forEach((doc) => select.append(new Option(`Substituir "${doc.original_filename}"`, String(doc.id))));
    select.append(new Option("Manter as duas listas", "keep"));
    if ([...select.options].some((option) => option.value === chosen)) select.value = chosen;
    select.hidden = document.getElementById("pdf-category").value !== "catalogo" || stockLists.length === 0;
  }

  async function loadDocuments() {
    const tbody = document.getElementById("documents-tbody");
    if (!tbody) return;
    try {
      const data = await adminApi("/api/v1/admin/documents");
      tbody.textContent = "";
      stockLists = (data.items || []).filter((doc) => doc.category === "catalogo");
      renderReplaceChoice();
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
        tdCat.textContent = categoryName(doc.category);

        const tdStats = document.createElement("td");
        tdStats.textContent = `${doc.page_count} pág. · ${doc.chunk_count} trechos`;

        const tdStatus = document.createElement("td");
        const pill = document.createElement("span");
        pill.className = `status-pill status-${doc.status}`;
        pill.textContent = STATUS_NAMES[doc.status] || doc.status;
        tdStatus.appendChild(pill);

        const tdActions = document.createElement("td");
        tdActions.className = "admin-cell-actions";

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
            await A.refreshAll();
          } catch (err) {
            alert(err.message);
            await A.refreshAll();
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
        delBtn.dataset.confirm = `"${doc.original_filename}" sai da base, e a IA deixa de usar este documento.`;
        delBtn.addEventListener("click", async () => {
          try {
            await adminApi(`/api/v1/admin/documents/${doc.id}`, { method: "DELETE" });
            await A.refreshAll();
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

  function showChosenFile() {
    const badge = byId("pdf-selected-badge");
    const file = byId("pdf-file")?.files?.[0];
    if (!badge) return;
    badge.textContent = file ? `${file.name} (${Math.max(1, Math.round(file.size / 1024))} KB)` : "";
    badge.style.display = file ? "inline-flex" : "none";
  }

  /** Area de soltar o PDF: tambem abre a escolha de arquivo com clique ou teclado. */
  function initDropzone() {
    const input = byId("pdf-file");
    const zone = byId("pdf-dropzone");
    if (!zone || !input) return;
    input.addEventListener("change", showChosenFile);
    zone.addEventListener("click", () => input.click());
    zone.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      e.preventDefault();
      input.click();
    });
    const highlight = (on) => (e) => {
      e.preventDefault();
      zone.classList.toggle("dragover", on);
    };
    ["dragenter", "dragover"].forEach((name) => zone.addEventListener(name, highlight(true)));
    ["dragleave", "drop"].forEach((name) => zone.addEventListener(name, highlight(false)));
    zone.addEventListener("drop", (e) => {
      const files = e.dataTransfer?.files;
      if (!files?.length) return;
      input.files = files;
      showChosenFile();
    });
  }

  async function uploadPdf(e) {
    e.preventDefault();
    const FEEDBACK = "pdf-upload-feedback";
    const input = byId("pdf-file");
    const file = input?.files?.[0];
    if (!file) {
      note(FEEDBACK, "Selecione um arquivo PDF antes de enviar.", "var(--danger)");
      return;
    }
    const replaces = byId("pdf-replaces");
    if (!replaces.hidden && !replaces.value) {
      note(FEEDBACK, "Escolha se a lista nova substitui a anterior ou se as duas valem juntas.", "var(--danger)");
      replaces.focus();
      return;
    }
    const body = new FormData();
    body.append("file", file);
    body.append("category", byId("pdf-category").value);
    if (!replaces.hidden && replaces.value !== "keep") body.append("replaces_document_id", replaces.value);

    const btn = byId("pdf-upload-btn");
    btn.disabled = true;
    note(FEEDBACK, "Importando arquivo e sincronizando base de informações...", "var(--ax-blue)");
    try {
      const doc = await adminApi("/api/v1/admin/documents/upload", { method: "POST", body });
      note(FEEDBACK, `"${doc.original_filename}" importado e sincronizado (${doc.page_count} pág., ${doc.chunk_count} trechos)!`);
      input.value = "";
      showChosenFile();
      await A.refreshAll();
    } catch (err) {
      note(FEEDBACK, `Erro: ${err.message}`, "var(--danger)");
      await A.refreshAll();
    } finally {
      btn.disabled = false;
    }
  }

  function renderAnswer(output, res) {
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
    output.appendChild(box);
    renderSources(output, res.sources);
  }

  /** Manda a pergunta escrita no teste. `body` recebe o texto; `render` desenha a resposta. */
  async function testBase(path, waiting, body, render) {
    const output = byId("rag-console-output");
    const text = byId("rag-question").value.trim();
    if (!text) return;
    renderConsoleBox(output, waiting);
    try {
      const res = await adminApi(`/api/v1/admin/rag/${path}`, {
        method: "POST",
        body: JSON.stringify({ ...body(text), category: byId("rag-category-filter").value || null }),
      });
      output.textContent = "";
      render(output, res);
    } catch (err) {
      renderConsoleBox(output, err.message, "var(--danger)");
    }
  }

  function initRagControls() {
    initDropzone();
    byId("pdf-category")?.addEventListener("change", renderReplaceChoice);
    byId("pdf-upload-form")?.addEventListener("submit", uploadPdf);
    byId("rag-test-form")?.addEventListener("submit", (e) => {
      e.preventDefault();
      return testBase(
        "query",
        "Consultando base de informações...",
        (question) => ({ question, structured: byId("rag-structured").checked }),
        renderAnswer
      );
    });
    byId("rag-search-only-btn")?.addEventListener("click", () =>
      testBase(
        "search",
        "Buscando trechos relevantes...",
        (query) => ({ query }),
        (output, res) => renderSources(output, res.results)
      ));
  }

  A.modules.rag = {
    init: initRagControls,
    load: async () => Promise.all([loadStatus(), loadDocuments()]),
    loadStatus,
    loadDocuments,
  };
})();
