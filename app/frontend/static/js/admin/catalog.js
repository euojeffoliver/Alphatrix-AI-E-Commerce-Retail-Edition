/* Produtos e estoque: cadastro, saldo rapido, proximo SKU e previa com IA. */
(function () {
  "use strict";

  const A = window.AlphatrixAdmin;
  if (!A) return;

  const { adminApi, formatBRL, note: say, renderTableMessage, trackStock, saveProduct } = A;

  const PRODUCTS = "/api/v1/admin/website/products";
  const RED = "var(--danger)";
  const BLUE = "var(--ax-blue)";
  const ORANGE = "#b45309";

  const byId = (id) => document.getElementById(id);
  const valueOf = (id) => byId(id)?.value?.trim() || null;

  let activeReviewState = { productId: null, versionId: null };
  let formStock = null;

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
        const stock = trackStock(qtyInput, p.inventory?.sellable_quantity ?? 0);
        stock.show(stock.seen);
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
            const { product, note } = await saveProduct(p.id, {}, stock);
            if (feed) {
              feed.style.color = "var(--success)";
              feed.textContent = `Estoque de ${p.sku} salvo.${note || ` Agora há ${product.inventory.sellable_quantity} unidade(s).`}`;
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
        imgWarnEl.textContent =
          review.image_warning ||
          "Nano Banana sem cota neste momento — foto original preservada junto ao título e descrição gerados por IA.";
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
      const highlights =
        Array.isArray(review.highlights) && review.highlights.length
          ? `Destaques: ${review.highlights.join(" · ")}`
          : "";
      if (highlights) metaParts.push(highlights);
      metaEl.textContent = metaParts.filter(Boolean).join(" | ");
    }
    const revFeed = document.getElementById("wm-rev-feedback");
    if (revFeed) revFeed.textContent = "";
    panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  /** O prazo so aparece com a encomenda ligada. */
  function showOnRequest(on, days = "") {
    document.getElementById("wm-prod-on-request").checked = on;
    document.getElementById("wm-prod-on-request-days").value = days;
    document.getElementById("wm-prod-on-request-box").hidden = !on;
  }
  document.getElementById("wm-prod-on-request")?.addEventListener("change", (e) => {
    document.getElementById("wm-prod-on-request-box").hidden = !e.target.checked;
  });

  function resetProductForm() {
    const form = document.getElementById("wm-product-form");
    if (form) form.reset();
    const editId = document.getElementById("wm-edit-product-id");
    const skuInput = document.getElementById("wm-prod-sku");
    const skuRandomBtn = document.getElementById("wm-prod-sku-random-btn");
    const titleEl = document.getElementById("wm-product-form-title");
    const cancelBtn = document.getElementById("wm-cancel-edit-btn");
    if (editId) editId.value = "";
    showOnRequest(false);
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
      on_request: document.getElementById("wm-prod-on-request").checked,
      on_request_days: document.getElementById("wm-prod-on-request-days").value.trim(),
    };

    const { product, note } = editId
      ? await saveProduct(
          editId,
          {
            name: payload.name,
            category_id: payload.category_id,
            price: payload.price,
            description: payload.description,
            publish_immediately: publishImmediately,
            on_request: payload.on_request,
            on_request_days: payload.on_request_days,
          },
          formStock
        )
      : {
          product: await adminApi("/api/v1/admin/website/products", {
            method: "POST",
            body: JSON.stringify(payload),
          }),
          note: "",
        };
    if (!editId) {
      formStock = trackStock(document.getElementById("wm-prod-stock"), product.inventory.sellable_quantity);
    }

    const imgInput = document.getElementById("wm-prod-image");
    if (imgInput?.files?.[0]) {
      const fd = new FormData();
      fd.append("file", await A.shrinkPhoto(imgInput.files[0]));
      fd.append("role", "original");
      fd.append("is_primary", publishImmediately ? "true" : "false");
      await adminApi(`/api/v1/admin/website/products/${product.id}/images`, {
        method: "POST",
        body: fd,
      });
    }
    return { product, note };
  }

  async function runAIReviewOnProduct(
    productId,
    { styleHint, instructions, customPrompt = null, generateImage = null, requireImage = false }
  ) {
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

  const WORKFLOW = {
    PUBLISHED: "Publicado",
    DRAFT: "Rascunho",
    PENDING_AI: "Aguardando IA",
    PROCESSING: "Processando",
    AI_READY: "Prévia pronta",
    PENDING_APPROVAL: "Aguardando aprovação",
    APPROVED: "Aprovado",
    REJECTED: "Rejeitado",
    FAILED: "Falhou",
  };

  /** Estilo e pedidos escritos no formulario, usados em toda previa com IA. */
  const aiOptions = () => ({
    styleHint: byId("wm-prod-ai-style")?.value || "clean_studio",
    instructions: valueOf("wm-prod-ai-instructions"),
  });
  const wantsImage = () => Boolean(byId("wm-prod-generate-image-opt")?.checked);

  function lockSku() {
    if (byId("wm-prod-sku")) byId("wm-prod-sku").readOnly = true;
    if (byId("wm-prod-sku-random-btn")) byId("wm-prod-sku-random-btn").disabled = true;
    byId("wm-cancel-edit-btn").hidden = false;
  }

  const reloadStockSearch = () => loadStockSearchResults(valueOf("stock-search-query") || "");

  async function reviewFromTable(p, btn) {
    btn.disabled = true;
    say("wm-product-feedback", `Analisando ${p.sku} e otimizando título e descrição...`, BLUE);
    try {
      const review = await runAIReviewOnProduct(p.id, { ...aiOptions(), generateImage: wantsImage() });
      renderAIReviewPanel(review);
      if (review.image_generation_status === "quota_blocked") {
        say("wm-product-feedback", `Título e descrição v${review.version_number} gerados para ${p.sku} (foto original mantida). Aprove abaixo se desejar.`, ORANGE);
      } else {
        say("wm-product-feedback", `Prévia v${review.version_number} gerada para ${p.sku} com foto preservada. Compare e aprove abaixo.`);
      }
    } catch (err) {
      say("wm-product-feedback", err.message, RED);
    } finally {
      btn.disabled = false;
    }
  }

  function editProduct(p) {
    byId("wm-edit-product-id").value = String(p.id);
    byId("wm-prod-name").value = p.name;
    byId("wm-prod-sku").value = p.sku;
    lockSku();
    const category = byId("wm-prod-category");
    if (category && p.category_id) category.value = String(p.category_id);
    byId("wm-prod-price").value = String(p.price);
    formStock = trackStock(byId("wm-prod-stock"), p.inventory?.sellable_quantity ?? 0);
    formStock.show(formStock.seen);
    showOnRequest(Boolean(p.on_request), p.on_request_days || "");
    byId("wm-prod-desc").value = p.description || "";
    byId("wm-product-form-title").textContent = `Editando Produto ${p.sku}`;
    byId("wm-product-form").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  async function toggleShowcase(p) {
    try {
      await adminApi(`${PRODUCTS}/${p.id}/showcase`, {
        method: "POST",
        body: JSON.stringify({ is_featured: !p.is_featured }),
      });
      await loadProductsPanel();
    } catch (err) {
      say("wm-product-feedback", err.message, RED);
    }
  }

  async function showHistory(p) {
    const history = await adminApi(`${PRODUCTS}/${p.id}/history`);
    const box = byId("wm-history-box");
    if (!box) return;
    box.hidden = false;
    box.textContent = JSON.stringify(history.versions, null, 2);
  }

  async function deleteProduct(p) {
    await adminApi(`${PRODUCTS}/${p.id}`, { method: "DELETE" });
    await loadProductsPanel();
    await reloadStockSearch();
  }

  function rowButton(label, kind, action) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `admin-btn admin-btn-${kind}`;
    btn.style.padding = "4px 8px";
    btn.style.fontSize = "0.75rem";
    btn.textContent = label;
    btn.onclick = () => action(btn);
    return btn;
  }

  function productRow(p) {
    const featured = p.showcase_position ? `Destaque #${p.showcase_position}` : "Destaque";
    const tr = document.createElement("tr");
    [
      p.sku,
      p.name,
      formatBRL(p.price),
      String(p.inventory?.sellable_quantity ?? 0),
      WORKFLOW[p.workflow_status || "PUBLISHED"] || p.workflow_status,
      p.is_featured ? featured : "Catálogo",
    ].forEach((text) => {
      const td = document.createElement("td");
      td.textContent = text;
      tr.appendChild(td);
    });
    const remove = rowButton("Excluir", "danger", () => deleteProduct(p));
    remove.dataset.confirm = `"${p.name}" (${p.sku}) sai da vitrine e deixa de ser vendido.`;
    const actions = document.createElement("td");
    actions.className = "admin-cell-actions";
    actions.append(
      rowButton("Revisar IA", "primary", (btn) => reviewFromTable(p, btn)),
      rowButton("Editar", "ghost", () => editProduct(p)),
      rowButton(p.is_featured ? "Remover Vitrine" : "Vitrine", "ghost", () => toggleShowcase(p)),
      rowButton("Histórico", "ghost", () => showHistory(p)),
      remove
    );
    tr.appendChild(actions);
    return tr;
  }

  function fillCategories(categories) {
    const select = byId("wm-prod-category");
    if (!select) return;
    const chosen = select.value;
    select.replaceChildren(...categories.map((category) => {
      const option = document.createElement("option");
      option.value = String(category.id);
      option.textContent = category.name;
      return option;
    }));
    if (chosen) select.value = chosen;
  }

  async function loadProductsPanel() {
    const tbody = byId("wm-products-tbody");
    if (!tbody) return;
    try {
      const [categories, products] = await Promise.all([
        adminApi("/api/v1/admin/website/categories"),
        adminApi(PRODUCTS),
      ]);
      const pill = byId("wm-showcase-pill");
      const count = byId("tab-website-count");
      if (pill) pill.textContent = `Vitrine: ${products.showcase_count} / ${products.showcase_limit}`;
      if (count) count.textContent = String(products.total || 0);
      fillCategories(categories.items || []);
      const items = products.items || [];
      if (items.length) tbody.replaceChildren(...items.map(productRow));
      else renderTableMessage(tbody, "Nenhum produto cadastrado ainda.", "var(--muted)");
    } catch (err) {
      renderTableMessage(tbody, err.message, RED);
    }
  }

  async function fillNextSku() {
    const btn = byId("wm-prod-sku-random-btn");
    const input = byId("wm-prod-sku");
    if (!input || input.readOnly) return;
    if (btn) btn.disabled = true;
    try {
      const res = await adminApi(`${PRODUCTS}/next-sku`);
      if (res?.sku) {
        input.value = res.sku;
        input.focus();
        say("wm-product-feedback", res.based_on
          ? `Código ${res.sku} gerado em sequência após ${res.based_on}.`
          : `Código inicial ${res.sku} gerado automaticamente.`);
      }
    } catch (err) {
      say("wm-product-feedback", err.message || "Não foi possível gerar o próximo SKU.", RED);
    } finally {
      if (btn && !input.readOnly) btn.disabled = false;
    }
  }

  async function addCategory() {
    const name = valueOf("wm-new-category");
    if (!name) return;
    try {
      await adminApi("/api/v1/admin/website/categories", { method: "POST", body: JSON.stringify({ name }) });
      byId("wm-new-category").value = "";
      await loadProductsPanel();
    } catch (err) {
      say("wm-product-feedback", err.message, RED);
    }
  }

  /** Salva como rascunho e pede a previa. Nada vai para a loja antes da aprovacao. */
  async function previewWithAI() {
    const form = byId("wm-product-form");
    const btn = byId("wm-review-ai-btn");
    if (form && !form.reportValidity()) return;
    if (!valueOf("wm-edit-product-id") && !byId("wm-prod-image")?.files?.[0]) {
      say("wm-product-feedback", "Envie a foto do produto antes de gerar a prévia com IA.", RED);
      return;
    }
    btn.disabled = true;
    say("wm-product-feedback", "Salvando rascunho e otimizando título e descrição com Gemini...", BLUE);
    try {
      const { product: saved, note } = await saveOrUpdateProductForm({ publishImmediately: false });
      byId("wm-edit-product-id").value = String(saved.id);
      lockSku();
      const review = await runAIReviewOnProduct(saved.id, { ...aiOptions(), generateImage: wantsImage() });
      renderAIReviewPanel(review);
      if (review.image_generation_status === "quota_blocked") {
        say("wm-product-feedback", `Título e descrição gerados para ${saved.sku} (foto original mantida). Revise e publique abaixo.${note}`, ORANGE);
      } else {
        say("wm-product-feedback", `Prévia gerada para ${saved.sku}. Revise texto e foto e aprove para publicar.${note}`);
      }
      await loadProductsPanel();
    } catch (err) {
      say("wm-product-feedback", `Falha ao processar com IA: ${err.message} (dados originais preservados).`, RED);
    } finally {
      btn.disabled = false;
    }
  }

  async function publishProduct() {
    try {
      const { product: saved, note } = await saveOrUpdateProductForm({ publishImmediately: true });
      resetProductForm();
      say("wm-product-feedback", `Produto ${saved.sku} salvo e publicado no catálogo.${note}`);
      await loadProductsPanel();
      await reloadStockSearch();
    } catch (err) {
      say("wm-product-feedback", err.message, RED);
    }
  }

  async function regenerateImage() {
    if (!activeReviewState.productId) return;
    const btn = byId("wm-rev-regenerate-btn");
    btn.disabled = true;
    say("wm-rev-feedback", "Gerando nova apresentação visual com o Nano Banana...", BLUE);
    try {
      const review = await runAIReviewOnProduct(activeReviewState.productId, {
        ...aiOptions(),
        customPrompt: valueOf("wm-rev-custom-prompt"),
        generateImage: true,
        requireImage: true,
      });
      renderAIReviewPanel(review);
      say("wm-rev-feedback", `Nova imagem v${review.version_number} gerada! Compare e aprove quando estiver satisfeito.`);
    } catch (err) {
      say("wm-rev-feedback", `${err.message} (clique para tentar novamente; os dados originais permanecem intactos).`, RED);
    } finally {
      btn.disabled = false;
    }
  }

  const answerReview = (answer, body) =>
    adminApi(`${PRODUCTS}/${activeReviewState.productId}/ai-review/${answer}`, {
      method: "POST",
      body: JSON.stringify({ version_id: activeReviewState.versionId, ...body }),
    });

  function closeReview() {
    byId("wm-ai-review-panel").hidden = true;
    activeReviewState = { productId: null, versionId: null };
  }

  async function approveReview() {
    if (!activeReviewState.productId || !activeReviewState.versionId) return;
    const btn = byId("wm-rev-approve-btn");
    const accepts = (id) => byId(id)?.checked !== false;
    btn.disabled = true;
    try {
      const published = await answerReview("approve", {
        apply_title: accepts("wm-rev-apply-title"),
        apply_description: accepts("wm-rev-apply-desc"),
        apply_image: accepts("wm-rev-apply-image"),
        override_title: valueOf("wm-rev-ai-title"),
        override_description: valueOf("wm-rev-ai-desc"),
        publish: true,
      });
      closeReview();
      resetProductForm();
      say("wm-product-feedback", `Produto ${published.sku} aprovado e publicado com preço (R$ ${published.price}) e estoque preservados!`);
      await loadProductsPanel();
      await reloadStockSearch();
    } catch (err) {
      say("wm-rev-feedback", err.message, RED);
    } finally {
      btn.disabled = false;
    }
  }

  async function rejectReview() {
    if (!activeReviewState.productId || !activeReviewState.versionId) return;
    try {
      await answerReview("reject", { reason: "Rejeitado pelo administrador na prévia" });
      closeReview();
      say("wm-product-feedback", "Proposta rejeitada. Dados e imagem originais foram preservados.", "var(--muted)");
      await loadProductsPanel();
    } catch (err) {
      say("wm-rev-feedback", err.message, RED);
    }
  }

  function initCatalogControls() {
    const onClick = (id, action) => byId(id)?.addEventListener("click", action);
    const onSubmit = (id, action) => byId(id)?.addEventListener("submit", (e) => {
      e.preventDefault();
      return action();
    });
    onSubmit("stock-search-form", reloadStockSearch);
    onClick("wm-refresh-btn", loadProductsPanel);
    onClick("wm-cancel-edit-btn", resetProductForm);
    onClick("wm-prod-sku-random-btn", fillNextSku);
    onSubmit("wm-category-form", addCategory);
    byId("wm-prod-generate-image-opt")?.addEventListener("change", (e) => {
      e.currentTarget.dataset.userTouched = "1";
    });
    onClick("wm-review-ai-btn", previewWithAI);
    onSubmit("wm-product-form", publishProduct);
    onClick("wm-rev-regenerate-btn", regenerateImage);
    onClick("wm-rev-approve-btn", approveReview);
    onClick("wm-rev-reject-btn", rejectReview);
  }

  A.modules.catalog = {
    init: initCatalogControls,
    load: async () => Promise.all([loadProductsPanel(), loadStockSearchResults()]),
    loadProductsPanel,
    loadStockSearchResults,
  };
})();
