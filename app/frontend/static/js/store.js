/* Base da loja: avisos, chamadas ao servidor, carrinho e visualizacao rapida */
(function () {
  "use strict";

  function formatBRL(value) {
    const num = Number(value || 0);
    return num.toLocaleString("pt-BR", { style: "currency", currency: "BRL" });
  }

  function showToast(message) {
    const toast = document.getElementById("app-toast");
    if (!toast) return;
    toast.textContent = message;
    toast.classList.add("show");
    clearTimeout(window.__alphatrixToastTimer);
    window.__alphatrixToastTimer = setTimeout(() => toast.classList.remove("show"), 3200);
  }
  window.alphatrixShowToast = showToast;

  function extractApiErrorMessage(data, fallback) {
    const baseMsg = data?.error?.message || data?.detail || fallback || "Erro ao processar solicitação";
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

  async function apiJson(url, options = {}) {
    const { headers: optHeaders, ...restOptions } = options;
    const baseHeaders = restOptions.body instanceof FormData ? {} : { "Content-Type": "application/json" };
    const resp = await fetch(url, {
      credentials: "same-origin",
      ...restOptions,
      headers: { ...baseHeaders, ...(optHeaders || {}) },
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const message = extractApiErrorMessage(data, "Erro ao processar solicitação");
      throw Object.assign(new Error(message), { details: data?.error?.details || {} });
    }
    return data;
  }

  function bumpCartBadge(count) {
    const badge = document.getElementById("header-cart-count");
    if (!badge) return;
    badge.textContent = String(count || 0);
    badge.classList.remove("bump");
    void badge.offsetWidth;
    badge.classList.add("bump");
  }

  async function refreshCartBadge() {
    try {
      const cart = await apiJson("/api/v1/cart", { method: "GET" });
      bumpCartBadge(cart.total_items || 0);
      renderCartDrawer(cart);
      return cart;
    } catch {
      return null;
    }
  }
  window.alphatrixRefreshCart = refreshCartBadge;

  // Ao voltar do Mercado Pago o navegador pode mostrar a pagina congelada, com botao travado e total antigo
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    if (document.getElementById("checkout-root") || document.getElementById("cart-items-container")) {
      window.location.reload();
    } else {
      refreshCartBadge();
    }
  });

  // Gaveta lateral do carrinho
  const cartDrawer = document.getElementById("cart-drawer");
  const cartBackdrop = document.getElementById("cart-drawer-backdrop");
  const openCartDrawerBtn = document.getElementById("open-cart-drawer-btn");
  const closeCartDrawerBtn = document.getElementById("close-cart-drawer-btn");

  function openCartDrawer() {
    if (!cartDrawer || !cartBackdrop) return;
    cartDrawer.classList.add("open");
    cartBackdrop.classList.add("open");
    refreshCartBadge();
  }

  function closeCartDrawer() {
    cartDrawer?.classList.remove("open");
    cartBackdrop?.classList.remove("open");
  }

  openCartDrawerBtn?.addEventListener("click", openCartDrawer);
  closeCartDrawerBtn?.addEventListener("click", closeCartDrawer);
  cartBackdrop?.addEventListener("click", closeCartDrawer);

  /** Desconto da campanha: o cupom pronto, ou o que falta para usar. */
  function writeCouponMessage(node, coupon) {
    node.textContent = coupon.message;
    const [href, label] = {
      login: [`/login?next=${encodeURIComponent(window.location.pathname === "/checkout" ? "/checkout" : "/carrinho")}`, "Entrar"],
      confirm_phone: ["/pedidos#account-phone", "Confirmar agora"],
    }[coupon.status] || [];
    if (!href) return;
    const link = document.createElement("a");
    link.href = href;
    link.textContent = label;
    node.append(" ", link);
  }

  function renderCampaignCoupon(prefix, cart) {
    const note = document.getElementById(`${prefix}-coupon`);
    const line = document.getElementById(`${prefix}-discount-line`);
    if (!note || !line) return;
    const coupon = cart.campaign_coupon;
    note.hidden = !coupon;
    if (coupon) writeCouponMessage(note, coupon);
    line.hidden = !(Number(coupon?.discount) > 0);
    document.getElementById(`${prefix}-discount`).textContent = `- ${formatBRL(coupon?.discount || 0)}`;
  }

  function styled(tag, style = {}, text = "") {
    const node = document.createElement(tag);
    Object.assign(node.style, style);
    node.textContent = text;
    return node;
  }

  function button(className, text, onClick) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = className;
    btn.textContent = text;
    btn.addEventListener("click", onClick);
    return btn;
  }

  function shippingText(cart) {
    if (cart.shipping_by_cep) return "Pelo CEP";
    return Number(cart.shipping_fee) === 0 && cart.total_items > 0 ? "Grátis" : formatBRL(cart.shipping_fee);
  }

  function cartPhoto(item, size) {
    const img = styled("img", {
      width: size, height: size, objectFit: "contain", background: "#f8fafc", padding: "4px", borderRadius: "10px",
    });
    img.src = item.image_url || "/static/images/products/placeholder.svg";
    img.alt = item.name;
    return img;
  }

  function quantityControl(item) {
    const step = (sign, label, change) => {
      const btn = button("", sign, () => updateCartQty(item.product_id, item.quantity + change));
      btn.setAttribute("aria-label", `${label} quantidade de ${item.name}`);
      return btn;
    };
    const box = document.createElement("div");
    box.className = "qty-control";
    box.append(step("-", "Diminuir", -1), styled("span", {}, String(item.quantity)), step("+", "Aumentar", 1));
    return box;
  }

  function cartLineTotal(item, { totalSize = "", removeSize }) {
    const remove = button("", "Remover", () => updateCartQty(item.product_id, 0));
    Object.assign(remove.style, {
      background: "none", border: "none", color: "var(--danger)", fontSize: removeSize, fontWeight: "700", cursor: "pointer",
    });
    const box = styled("div", { textAlign: "right" });
    const total = { fontWeight: "900", color: "var(--ax-blue)", fontSize: totalSize };
    box.append(styled("div", total, formatBRL(item.line_total)), remove);
    return box;
  }

  function renderFreeShippingBar(cart) {
    const threshold = Number(cart.free_shipping_threshold || 299.9);
    const subtotal = Number(cart.subtotal || 0);
    const remaining = Math.max(0, threshold - subtotal);
    const bar = document.getElementById("drawer-shipping-bar");
    if (bar) {
      bar.style.width = `${Math.min(100, Math.round((subtotal / threshold) * 100))}%`;
      bar.parentElement.hidden = Boolean(cart.shipping_by_cep);
    }
    const text = document.getElementById("drawer-shipping-text");
    if (!text) return;
    if (cart.shipping_by_cep) text.textContent = "O frete é calculado pelo CEP ao finalizar.";
    else if (cart.total_items === 0) text.textContent = `Frete grátis em compras acima de ${formatBRL(threshold)}`;
    else if (remaining > 0) text.textContent = `Faltam ${formatBRL(remaining)} para FRETE GRÁTIS!`;
    else text.textContent = "Parabéns! Você desbloqueou FRETE GRÁTIS!";
  }

  /** Prazo da encomenda e o detalhe que o cliente escreveu. */
  function requestNotes(item) {
    return [
      item.on_request ? `Sob encomenda. Prazo estimado: ${item.on_request_days || "a loja combina com você"}` : "",
      item.request_note ? `Detalhe: ${item.request_note}` : "",
    ].filter(Boolean).map((text) => styled("div", { fontSize: "0.78rem", color: "var(--ink-muted)" }, text));
  }

  function drawerRow(item) {
    const controls = quantityControl(item);
    controls.style.marginTop = "6px";
    const info = document.createElement("div");
    info.append(
      styled("div", { fontWeight: "800", fontSize: "0.86rem" }, item.name),
      styled("div", { fontSize: "0.78rem", color: "var(--ink-muted)" }, `${formatBRL(item.unit_price)} cada`),
      ...requestNotes(item),
      controls
    );
    const row = styled("div", {
      display: "grid",
      gridTemplateColumns: "58px 1fr auto",
      gap: "12px",
      alignItems: "center",
      padding: "12px 0",
      borderBottom: "1px solid var(--border)",
    });
    row.append(cartPhoto(item, "58px"), info, cartLineTotal(item, { totalSize: "0.9rem", removeSize: "0.74rem" }));
    return row;
  }

  function renderCartDrawer(cart) {
    const body = document.getElementById("drawer-cart-items");
    if (!body || !cart) return;
    renderCampaignCoupon("drawer", cart);
    renderFreeShippingBar(cart);
    document.getElementById("drawer-subtotal").textContent = formatBRL(cart.subtotal);
    document.getElementById("drawer-shipping").textContent = shippingText(cart);
    document.getElementById("drawer-total").textContent = formatBRL(cart.total_amount);
    if (cart.items?.length) {
      body.replaceChildren(...cart.items.map(drawerRow));
      return;
    }
    const empty = { textAlign: "center", padding: "32px 10px", color: "var(--ink-muted)" };
    body.replaceChildren(styled("div", empty, "Sua sacola está vazia. Explore os produtos em destaque!"));
  }

  // Modal de visualizacao rapida do produto
  const qvModal = document.getElementById("quickview-modal");
  const qvBody = document.getElementById("qv-body");
  const qvCategory = document.getElementById("qv-category");
  const qvClose = document.getElementById("qv-close");

  function closeQuickView() {
    qvModal?.classList.remove("open");
  }
  qvClose?.addEventListener("click", closeQuickView);
  qvModal?.addEventListener("click", (e) => {
    if (e.target === qvModal) closeQuickView();
  });

  function quickViewPhoto(p) {
    const img = styled("img", {
      width: "100%",
      maxWidth: "260px",
      aspectRatio: "1",
      objectFit: "contain",
      filter: "drop-shadow(0 12px 18px rgba(11, 61, 145, 0.16))",
    });
    img.src = p.image_url || "/static/images/products/placeholder.svg";
    img.alt = p.name;
    const box = styled("div", {
      background: "radial-gradient(circle at 50% 45%, #ffffff, #f1f5f9)",
      borderRadius: "14px",
      padding: "18px",
      display: "grid",
      placeItems: "center",
    });
    box.appendChild(img);
    return box;
  }

  function quickViewActions(p) {
    const askInChat = (label, prompt) => button("btn btn-yellow needs-chat", label, () => {
      closeQuickView();
      window.alphatrixOpenChatWithPrompt?.(prompt);
    });
    const actions = styled("div", { display: "flex", flexWrap: "wrap", gap: "10px" });
    if (p.inventory.is_in_stock) {
      actions.append(
        button("btn btn-primary", "Adicionar ao Carrinho", async () => {
          await addProductToCart(p.id, p.name, 1, true);
          closeQuickView();
        }),
        askInChat("Reservar pelo WhatsApp", `Quero reservar 1 unidade de ${p.name} (${p.sku})`)
      );
    } else if (p.available_on_request) {
      actions.append(button("btn btn-primary", "Encomendar", () => {
        closeQuickView();
        openOnRequest(p.id);
      }));
    } else {
      actions.append(
        askInChat("Ver produtos parecidos", `Quero comprar o produto ${p.sku}, quais alternativas vocês têm?`)
      );
    }
    const link = document.createElement("a");
    link.href = `/produto/${p.slug}`;
    link.className = "btn btn-outline";
    link.textContent = "Página Completa";
    actions.append(link);
    return actions;
  }

  function quickViewInfo(p) {
    const price = styled("div", { fontSize: "1.6rem", marginBottom: "10px" }, formatBRL(p.price));
    price.className = "price";
    const stock = p.inventory.is_in_stock
      ? `${p.inventory.sellable_quantity} unidade(s) disponíveis para pronta entrega`
      : p.available_on_request ? `Sob encomenda${p.on_request_days ? `, prazo estimado: ${p.on_request_days}` : ""}` : "Temporariamente esgotado";
    const info = document.createElement("div");
    info.append(
      styled("h2", { margin: "0 0 8px", color: "var(--ax-blue)" }, p.name),
      price,
      styled("p", { color: "var(--ink-muted)", fontSize: "0.9rem" }, p.description),
      styled("div", { marginBottom: "14px", fontWeight: "800", fontSize: "0.84rem" }, stock),
      quickViewActions(p)
    );
    return info;
  }

  async function openQuickView(productId) {
    if (!qvModal || !qvBody) return;
    qvBody.textContent = "Carregando oferta...";
    qvModal.classList.add("open");
    try {
      const p = await apiJson(`/api/v1/products/${productId}`, { method: "GET" });
      if (qvCategory) qvCategory.textContent = `${p.category_name} · ${p.sku}`;
      const grid = styled("div", { margin: "0" });
      grid.className = "detail-grid";
      grid.append(quickViewPhoto(p), quickViewInfo(p));
      qvBody.replaceChildren(grid);
    } catch (err) {
      qvBody.textContent = err.message;
    }
  }

  async function addProductToCart(productId, productName, qty, shouldOpenDrawer = false) {
    const cart = await apiJson("/api/v1/cart/items", {
      method: "POST",
      body: JSON.stringify({ product_id: productId, quantity: qty }),
    });
    bumpCartBadge(cart.total_items || 0);
    renderCartDrawer(cart);
    showToast(`${qty}x ${productName} adicionado ao carrinho!`);
    if (shouldOpenDrawer) openCartDrawer();
  }

  /** Encomenda: vai para o carrinho e segue para o pagamento. */
  async function orderOnRequest(productId, quantity = 1, note = null) {
    await apiJson("/api/v1/cart/on-request", {
      method: "POST",
      body: JSON.stringify({ product_id: productId, quantity, note }),
    });
    window.location.href = "/checkout";
  }

  /** O chat explica o prazo e recebe o detalhe. Com o chat desligado, vai direto para o pagamento. */
  function openOnRequest(productId) {
    if (window.alphatrixOpenOnRequest) window.alphatrixOpenOnRequest(productId);
    else orderOnRequest(productId).catch((err) => showToast(err.message));
  }

  // Cliques da vitrine
  document.addEventListener("click", async (event) => {
    const addBtn = event.target.closest(".js-add-to-cart");
    if (addBtn) {
      const productId = Number(addBtn.dataset.productId);
      const productName = addBtn.dataset.productName || "Produto";
      const qtyInputId = addBtn.dataset.qtyInput;
      const qty = qtyInputId ? Math.max(1, Number(document.getElementById(qtyInputId)?.value || 1)) : 1;

      addBtn.disabled = true;
      try {
        await addProductToCart(productId, productName, qty, true);
      } catch (err) {
        showToast(err.message);
      } finally {
        addBtn.disabled = false;
      }
      return;
    }

    const qvBtn = event.target.closest(".js-quickview");
    if (qvBtn) {
      openQuickView(Number(qvBtn.dataset.productId));
      return;
    }

    const onRequestBtn = event.target.closest(".js-on-request");
    if (onRequestBtn) {
      openOnRequest(Number(onRequestBtn.dataset.productId));
      return;
    }

    const downsellBtn = event.target.closest(".js-ask-downsell");
    if (downsellBtn && typeof window.alphatrixOpenChatWithPrompt === "function") {
      const sku = downsellBtn.dataset.sku;
      window.alphatrixOpenChatWithPrompt(`Quero comprar o produto ${sku}, quais alternativas disponíveis vocês recomendam?`);
      return;
    }

    const reserveBtn = event.target.closest(".js-reserve-via-ai");
    if (reserveBtn && typeof window.alphatrixOpenChatWithPrompt === "function") {
      const sku = reserveBtn.dataset.sku;
      const name = reserveBtn.dataset.name;
      window.alphatrixOpenChatWithPrompt(`Quero reservar 1 unidade de ${name} (${sku})`);
      return;
    }

    const openAiBtn = event.target.closest(".js-open-assistant");
    if (openAiBtn && typeof window.alphatrixOpenChatWithPrompt === "function") {
      window.alphatrixOpenChatWithPrompt(openAiBtn.dataset.prompt || "Olá! Quero ver os destaques de hoje.");
    }
  });

  // Sair da conta
  const logoutBtn = document.getElementById("logout-btn");
  if (logoutBtn) {
    logoutBtn.addEventListener("click", async () => {
      await apiJson("/api/v1/auth/logout", { method: "POST" }).catch(() => {});
      window.location.href = "/";
    });
  }

  // Pagina completa do carrinho
  function freeShippingNote(cart) {
    const remaining = Number(cart.free_shipping_threshold) - Number(cart.subtotal);
    if (cart.total_items === 0) return "Adicione produtos para calcular o frete.";
    if (cart.shipping_by_cep) return "O frete é calculado pelo CEP ao finalizar.";
    if (remaining > 0) return `Faltam ${formatBRL(remaining)} para ganhar frete grátis!`;
    return "Parabéns! Seu pedido ganhou frete grátis.";
  }

  function emptyCart() {
    const link = document.createElement("a");
    link.href = "/";
    link.className = "btn btn-primary";
    link.textContent = "Explorar Super Ofertas";
    const box = styled("div", { textAlign: "center", padding: "24px 0" });
    box.append(styled("p", { color: "var(--ink-muted)" }, "Seu carrinho está vazio."), link);
    return box;
  }

  function cartRow(item) {
    const title = styled("a", { fontWeight: "800" }, item.name);
    title.href = `/produto/${item.slug}`;
    const info = document.createElement("div");
    info.append(title, styled(
      "div",
      { fontSize: "0.82rem", color: "var(--ink-muted)" },
      `SKU ${item.sku} · Unitário: ${formatBRL(item.unit_price)}${item.on_request ? "" : ` · Estoque: ${item.available_stock}`}`
    ), ...requestNotes(item));
    const row = document.createElement("div");
    row.className = "cart-row";
    row.append(cartPhoto(item, "64px"), info, quantityControl(item), cartLineTotal(item, { removeSize: "0.8rem" }));
    return row;
  }

  async function renderCartPage() {
    const container = document.getElementById("cart-items-container");
    if (!container) return;
    try {
      const cart = await refreshCartBadge();
      if (!cart) return;
      document.getElementById("cart-subtotal").textContent = formatBRL(cart.subtotal);
      document.getElementById("cart-shipping").textContent = shippingText(cart);
      document.getElementById("cart-total").textContent = formatBRL(cart.total_amount);
      renderCampaignCoupon("cart", cart);
      document.getElementById("free-shipping-note").textContent = freeShippingNote(cart);
      const checkoutBtn = document.getElementById("go-checkout-btn");
      if (checkoutBtn) checkoutBtn.style.pointerEvents = cart.total_items > 0 ? "auto" : "none";
      container.replaceChildren(...(cart.items?.length ? cart.items.map(cartRow) : [emptyCart()]));
    } catch (err) {
      container.textContent = err.message;
    }
  }

  async function updateCartQty(productId, quantity) {
    try {
      await apiJson(`/api/v1/cart/items/${productId}`, {
        method: "PATCH",
        body: JSON.stringify({ quantity }),
      });
      await refreshCartBadge();
      await renderCartPage();
    } catch (err) {
      showToast(err.message);
    }
  }

  const clearCartBtn = document.getElementById("clear-cart-btn");
  if (clearCartBtn) {
    clearCartBtn.addEventListener("click", async () => {
      await apiJson("/api/v1/cart", { method: "DELETE" });
      await refreshCartBadge();
      await renderCartPage();
      showToast("Carrinho limpo.");
    });
  }

  // Usado por store_orders.js
  window.AlphatrixStore = { apiJson, formatBRL, refreshCartBadge, showToast, writeCouponMessage, requestNotes, orderOnRequest };

  document.addEventListener("DOMContentLoaded", () => {
    refreshCartBadge();
    renderCartPage();
    // Link "Encomendar" que a loja mandou no WhatsApp
    const asked = document.querySelector(".ax-detail-panel .js-on-request");
    if (asked && new URLSearchParams(window.location.search).has("encomendar")) openOnRequest(Number(asked.dataset.productId));
  });
})();
