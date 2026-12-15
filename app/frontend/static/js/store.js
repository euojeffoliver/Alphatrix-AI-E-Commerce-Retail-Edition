/* Interacoes da loja AKITEM (carrinho lateral, visualizacao rapida, ordenacao e login) */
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
    clearTimeout(window.__akitemToastTimer);
    window.__akitemToastTimer = setTimeout(() => toast.classList.remove("show"), 3200);
  }
  window.akitemShowToast = showToast;

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const msg = data?.error?.message || data?.detail || "Erro ao processar solicitação";
      throw new Error(msg);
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
  window.akitemRefreshCart = refreshCartBadge;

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

  function renderCartDrawer(cart) {
    const body = document.getElementById("drawer-cart-items");
    if (!body || !cart) return;

    const threshold = Number(cart.free_shipping_threshold || 299.9);
    const subtotal = Number(cart.subtotal || 0);
    const pct = Math.min(100, Math.round((subtotal / threshold) * 100));
    const remaining = Math.max(0, threshold - subtotal);

    const bar = document.getElementById("drawer-shipping-bar");
    const shipText = document.getElementById("drawer-shipping-text");
    if (bar) bar.style.width = `${pct}%`;
    if (shipText) {
      shipText.textContent =
        cart.total_items === 0
          ? `🚚 Frete grátis em compras acima de ${formatBRL(threshold)}`
          : remaining > 0
          ? `Faltam ${formatBRL(remaining)} para FRETE GRÁTIS!`
          : "🎉 Parabéns! Você desbloqueou FRETE GRÁTIS!";
    }

    document.getElementById("drawer-subtotal").textContent = formatBRL(cart.subtotal);
    document.getElementById("drawer-shipping").textContent =
      Number(cart.shipping_fee) === 0 && cart.total_items > 0 ? "Grátis" : formatBRL(cart.shipping_fee);
    document.getElementById("drawer-total").textContent = formatBRL(cart.total_amount);

    body.innerHTML = "";
    if (!cart.items || cart.items.length === 0) {
      const empty = document.createElement("div");
      empty.style.textAlign = "center";
      empty.style.padding = "32px 10px";
      empty.style.color = "var(--ink-muted)";
      empty.textContent = "Seu carrinho AKITEM está vazio. Explore as Super Ofertas!";
      body.appendChild(empty);
      return;
    }

    cart.items.forEach((item) => {
      const row = document.createElement("div");
      row.style.display = "grid";
      row.style.gridTemplateColumns = "58px 1fr auto";
      row.style.gap = "12px";
      row.style.alignItems = "center";
      row.style.padding = "12px 0";
      row.style.borderBottom = "1px solid var(--border)";

      const img = document.createElement("img");
      img.src = item.image_url || "/static/images/products/cafeteira-italiana-3-xicaras.png";
      img.alt = item.name;
      img.style.width = "58px";
      img.style.height = "58px";
      img.style.objectFit = "contain";
      img.style.background = "#f8fafc";
      img.style.padding = "4px";
      img.style.borderRadius = "10px";

      const info = document.createElement("div");
      const name = document.createElement("div");
      name.style.fontWeight = "800";
      name.style.fontSize = "0.86rem";
      name.textContent = item.name;
      const sub = document.createElement("div");
      sub.style.fontSize = "0.78rem";
      sub.style.color = "var(--ink-muted)";
      sub.textContent = `${formatBRL(item.unit_price)} cada`;

      const controls = document.createElement("div");
      controls.className = "qty-control";
      controls.style.marginTop = "6px";
      const minus = document.createElement("button");
      minus.type = "button";
      minus.textContent = "-";
      minus.addEventListener("click", () => updateCartQty(item.product_id, item.quantity - 1));
      const qtySpan = document.createElement("span");
      qtySpan.textContent = String(item.quantity);
      const plus = document.createElement("button");
      plus.type = "button";
      plus.textContent = "+";
      plus.addEventListener("click", () => updateCartQty(item.product_id, item.quantity + 1));
      controls.append(minus, qtySpan, plus);
      info.append(name, sub, controls);

      const right = document.createElement("div");
      right.style.textAlign = "right";
      const total = document.createElement("div");
      total.style.fontWeight = "900";
      total.style.color = "var(--ak-blue)";
      total.style.fontSize = "0.9rem";
      total.textContent = formatBRL(item.line_total);
      const del = document.createElement("button");
      del.type = "button";
      del.style.background = "none";
      del.style.border = "none";
      del.style.color = "var(--danger)";
      del.style.fontSize = "0.74rem";
      del.style.fontWeight = "700";
      del.style.cursor = "pointer";
      del.textContent = "Remover";
      del.addEventListener("click", () => updateCartQty(item.product_id, 0));
      right.append(total, del);

      row.append(img, info, right);
      body.appendChild(row);
    });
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

  async function openQuickView(productId) {
    if (!qvModal || !qvBody) return;
    qvBody.textContent = "Carregando oferta...";
    qvModal.classList.add("open");
    try {
      const p = await apiJson(`/api/v1/products/${productId}`, { method: "GET" });
      if (qvCategory) qvCategory.textContent = `${p.category_name} · ${p.sku}`;
      qvBody.innerHTML = "";

      const grid = document.createElement("div");
      grid.className = "detail-grid";
      grid.style.margin = "0";

      const imgWrap = document.createElement("div");
      imgWrap.style.background = "radial-gradient(circle at 50% 45%, #ffffff, #f1f5f9)";
      imgWrap.style.borderRadius = "14px";
      imgWrap.style.padding = "18px";
      imgWrap.style.display = "grid";
      imgWrap.style.placeItems = "center";
      const img = document.createElement("img");
      img.src = p.image_url || "/static/images/products/cafeteira-italiana-3-xicaras.png";
      img.alt = p.name;
      img.style.width = "100%";
      img.style.maxWidth = "260px";
      img.style.aspectRatio = "1";
      img.style.objectFit = "contain";
      img.style.filter = "drop-shadow(0 12px 18px rgba(11, 61, 145, 0.16))";
      imgWrap.appendChild(img);

      const info = document.createElement("div");
      const h2 = document.createElement("h2");
      h2.style.margin = "0 0 8px";
      h2.style.color = "var(--ak-blue)";
      h2.textContent = p.name;
      const price = document.createElement("div");
      price.className = "price";
      price.style.fontSize = "1.6rem";
      price.style.marginBottom = "10px";
      price.textContent = formatBRL(p.price);
      const desc = document.createElement("p");
      desc.style.color = "var(--ink-muted)";
      desc.style.fontSize = "0.9rem";
      desc.textContent = p.description;
      const stock = document.createElement("div");
      stock.style.marginBottom = "14px";
      stock.style.fontWeight = "800";
      stock.style.fontSize = "0.84rem";
      stock.textContent = p.inventory.is_in_stock
        ? `✅ ${p.inventory.sellable_quantity} unidade(s) disponíveis para pronta entrega`
        : "❌ Temporariamente esgotado";

      const actions = document.createElement("div");
      actions.style.display = "flex";
      actions.style.flexWrap = "wrap";
      actions.style.gap = "10px";

      if (p.inventory.is_in_stock) {
        const addBtn = document.createElement("button");
        addBtn.type = "button";
        addBtn.className = "btn btn-primary";
        addBtn.textContent = "🛒 Adicionar ao Carrinho";
        addBtn.addEventListener("click", async () => {
          await addProductToCart(p.id, p.name, 1, true);
          closeQuickView();
        });

        const resBtn = document.createElement("button");
        resBtn.type = "button";
        resBtn.className = "btn btn-yellow";
        resBtn.textContent = "🔒 Reservar pelo WhatsApp";
        resBtn.addEventListener("click", () => {
          closeQuickView();
          window.akitemOpenChatWithPrompt?.(`Quero reservar 1 unidade de ${p.name} (${p.sku})`);
        });
        actions.append(addBtn, resBtn);
      } else {
        const altBtn = document.createElement("button");
        altBtn.type = "button";
        altBtn.className = "btn btn-yellow";
        altBtn.textContent = "✨ Ver produtos parecidos";
        altBtn.addEventListener("click", () => {
          closeQuickView();
          window.akitemOpenChatWithPrompt?.(`Quero comprar o produto ${p.sku}, quais alternativas vocês têm?`);
        });
        actions.append(altBtn);
      }

      const fullLink = document.createElement("a");
      fullLink.href = `/produto/${p.slug}`;
      fullLink.className = "btn btn-outline";
      fullLink.textContent = "Página Completa";
      actions.append(fullLink);

      info.append(h2, price, desc, stock, actions);
      grid.append(imgWrap, info);
      qvBody.appendChild(grid);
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
    showToast(`🛒 ${qty}x ${productName} adicionado ao carrinho!`);
    if (shouldOpenDrawer) openCartDrawer();
  }

  // Delegacao global de cliques da vitrine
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

    const downsellBtn = event.target.closest(".js-ask-downsell");
    if (downsellBtn && typeof window.akitemOpenChatWithPrompt === "function") {
      const sku = downsellBtn.dataset.sku;
      window.akitemOpenChatWithPrompt(`Quero comprar o produto ${sku}, quais alternativas disponíveis vocês recomendam?`);
      return;
    }

    const reserveBtn = event.target.closest(".js-reserve-via-ai");
    if (reserveBtn && typeof window.akitemOpenChatWithPrompt === "function") {
      const sku = reserveBtn.dataset.sku;
      const name = reserveBtn.dataset.name;
      window.akitemOpenChatWithPrompt(`Quero reservar 1 unidade de ${name} (${sku})`);
      return;
    }

    const openAiBtn = event.target.closest(".js-open-assistant");
    if (openAiBtn && typeof window.akitemOpenChatWithPrompt === "function") {
      window.akitemOpenChatWithPrompt(openAiBtn.dataset.prompt || "Olá! Quero ver as ofertas de hoje.");
    }
  });

  // Logout button
  const logoutBtn = document.getElementById("logout-btn");
  if (logoutBtn) {
    logoutBtn.addEventListener("click", async () => {
      await apiJson("/api/v1/auth/logout", { method: "POST" }).catch(() => {});
      window.location.href = "/";
    });
  }

  // Pagina completa do carrinho
  async function renderCartPage() {
    const container = document.getElementById("cart-items-container");
    if (!container) return;

    try {
      const cart = await refreshCartBadge();
      if (!cart) return;

      document.getElementById("cart-subtotal").textContent = formatBRL(cart.subtotal);
      document.getElementById("cart-shipping").textContent =
        Number(cart.shipping_fee) === 0 && cart.total_items > 0 ? "Grátis" : formatBRL(cart.shipping_fee);
      document.getElementById("cart-total").textContent = formatBRL(cart.total_amount);

      const noteEl = document.getElementById("free-shipping-note");
      const remaining = Number(cart.free_shipping_threshold) - Number(cart.subtotal);
      if (cart.total_items === 0) {
        noteEl.textContent = "Adicione produtos para calcular o frete.";
      } else if (remaining > 0) {
        noteEl.textContent = `Faltam ${formatBRL(remaining)} para ganhar frete grátis!`;
      } else {
        noteEl.textContent = "🎉 Parabéns! Seu pedido ganhou frete grátis.";
      }

      const checkoutBtn = document.getElementById("go-checkout-btn");
      if (checkoutBtn) checkoutBtn.style.pointerEvents = cart.total_items > 0 ? "auto" : "none";

      container.innerHTML = "";
      if (!cart.items || cart.items.length === 0) {
        const empty = document.createElement("div");
        empty.style.textAlign = "center";
        empty.style.padding = "24px 0";
        empty.innerHTML = `<p style="color:var(--ink-muted);">Seu carrinho está vazio.</p><a href="/" class="btn btn-primary">Explorar Super Ofertas</a>`;
        container.appendChild(empty);
        return;
      }

      cart.items.forEach((item) => {
        const row = document.createElement("div");
        row.className = "cart-row";

        const img = document.createElement("img");
        img.src = item.image_url || "/static/images/products/cafeteira-italiana-3-xicaras.png";
        img.alt = item.name;
        img.style.width = "64px";
        img.style.height = "64px";
        img.style.objectFit = "contain";
        img.style.background = "#f8fafc";
        img.style.padding = "4px";
        img.style.borderRadius = "10px";

        const info = document.createElement("div");
        const title = document.createElement("a");
        title.href = `/produto/${item.slug}`;
        title.style.fontWeight = "800";
        title.textContent = item.name;
        const meta = document.createElement("div");
        meta.style.fontSize = "0.82rem";
        meta.style.color = "var(--ink-muted)";
        meta.textContent = `SKU ${item.sku} · Unitário: ${formatBRL(item.unit_price)} · Estoque: ${item.available_stock}`;
        info.append(title, meta);

        const qtyWrap = document.createElement("div");
        qtyWrap.className = "qty-control";
        const minus = document.createElement("button");
        minus.type = "button";
        minus.textContent = "-";
        minus.addEventListener("click", () => updateCartQty(item.product_id, item.quantity - 1));
        const count = document.createElement("span");
        count.textContent = String(item.quantity);
        const plus = document.createElement("button");
        plus.type = "button";
        plus.textContent = "+";
        plus.addEventListener("click", () => updateCartQty(item.product_id, item.quantity + 1));
        qtyWrap.append(minus, count, plus);

        const right = document.createElement("div");
        right.style.textAlign = "right";
        const total = document.createElement("div");
        total.style.fontWeight = "900";
        total.style.color = "var(--ak-blue)";
        total.textContent = formatBRL(item.line_total);
        const remove = document.createElement("button");
        remove.type = "button";
        remove.style.background = "none";
        remove.style.border = "none";
        remove.style.color = "var(--danger)";
        remove.style.fontSize = "0.8rem";
        remove.style.fontWeight = "700";
        remove.style.cursor = "pointer";
        remove.textContent = "Remover";
        remove.addEventListener("click", () => updateCartQty(item.product_id, 0));
        right.append(total, remove);

        row.append(img, info, qtyWrap, right);
        container.appendChild(row);
      });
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

  // Ordenacao instantanea por preco na vitrine
  const sortSelect = document.getElementById("catalog-sort");
  const productGrid = document.getElementById("product-grid");
  if (sortSelect && productGrid) {
    sortSelect.addEventListener("change", () => {
      const cards = Array.from(productGrid.querySelectorAll(".product-card"));
      const mode = sortSelect.value;
      cards.sort((a, b) => {
        const pa = Number(a.dataset.price || 0);
        const pb = Number(b.dataset.price || 0);
        if (mode === "price-asc") return pa - pb;
        if (mode === "price-desc") return pb - pa;
        return Number(a.dataset.index || 0) - Number(b.dataset.index || 0);
      });
      cards.forEach((c) => productGrid.appendChild(c));
    });
  }

  // Contador regressivo das ofertas do dia
  function initCountdown() {
    const el = document.getElementById("akitem-countdown");
    if (!el) return;
    let remainingSec = 4 * 3600 + 47 * 60 + 29;
    const tick = () => {
      const h = String(Math.floor(remainingSec / 3600)).padStart(2, "0");
      const m = String(Math.floor((remainingSec % 3600) / 60)).padStart(2, "0");
      const s = String(remainingSec % 60).padStart(2, "0");
      el.textContent = `${h}:${m}:${s}`;
      remainingSec = remainingSec > 0 ? remainingSec - 1 : 4 * 3600 + 59 * 60;
    };
    tick();
    setInterval(tick, 1000);
  }

  // Animacao de entrada dos cards ao rolar a pagina
  function initScrollReveal() {
    const els = document.querySelectorAll(".product-card.reveal");
    if (!els.length) return;
    if (!("IntersectionObserver" in window)) {
      els.forEach((el) => el.classList.add("visible"));
      return;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            const idx = Number(entry.target.dataset.index || 0);
            setTimeout(() => entry.target.classList.add("visible"), Math.min(idx * 45, 280));
            observer.unobserve(entry.target);
          }
        });
      },
      { threshold: 0.08 }
    );
    els.forEach((el) => observer.observe(el));
  }

  // Formulario de checkout
  async function initCheckoutPage() {
    const form = document.getElementById("checkout-form");
    if (!form) return;

    const cart = await refreshCartBadge();
    const summaryEl = document.getElementById("checkout-items-summary");
    if (cart && summaryEl) {
      if (cart.items.length === 0) {
        summaryEl.textContent = "Seu carrinho está vazio.";
        document.getElementById("checkout-submit-btn").disabled = true;
      } else {
        summaryEl.innerHTML = "";
        cart.items.forEach((it) => {
          const line = document.createElement("div");
          line.style.marginBottom = "6px";
          line.textContent = `${it.quantity}x ${it.name} — ${formatBRL(it.line_total)}`;
          summaryEl.appendChild(line);
        });
      }
      document.getElementById("checkout-subtotal").textContent = formatBRL(cart.subtotal);
      document.getElementById("checkout-shipping").textContent = formatBRL(cart.shipping_fee);
      document.getElementById("checkout-total").textContent = formatBRL(cart.total_amount);
    }

    const checkoutIdempotencyKey =
      typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
        ? `chk-${crypto.randomUUID()}`
        : `chk-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const feedback = document.getElementById("checkout-feedback");
      const btn = document.getElementById("checkout-submit-btn");
      btn.disabled = true;
      try {
        const order = await apiJson("/api/v1/checkout", {
          method: "POST",
          headers: { "Idempotency-Key": checkoutIdempotencyKey },
          body: JSON.stringify({
            shipping_address: document.getElementById("shipping_address").value,
            payment_method: document.getElementById("payment_method").value,
            notes: document.getElementById("notes").value || null,
          }),
        });
        await refreshCartBadge();
        feedback.innerHTML = "";
        const box = document.createElement("div");
        box.className = "alert alert-success";
        box.textContent = `Pedido ${order.order_number} confirmado com sucesso! Total: ${formatBRL(order.total_amount)}. Estoque operacional atualizado.`;
        feedback.appendChild(box);
        document.getElementById("checkout-root").style.display = "none";
        const link = document.createElement("a");
        link.href = "/pedidos";
        link.className = "btn btn-primary";
        link.textContent = "Ver Meus Pedidos";
        feedback.appendChild(link);
      } catch (err) {
        feedback.innerHTML = "";
        const box = document.createElement("div");
        box.className = "alert alert-error";
        box.textContent = err.message;
        feedback.appendChild(box);
        btn.disabled = false;
      }
    });
  }

  // Formularios de login e cadastro do cliente
  function initAuthForms() {
    const alertBox = document.getElementById("auth-alert");
    const loginView = document.getElementById("login-view");
    const registerView = document.getElementById("register-view");
    const heading = document.getElementById("auth-heading");
    const subtitle = document.getElementById("auth-subtitle");

    const showAuthError = (msg) => {
      if (!alertBox) return;
      alertBox.innerHTML = "";
      const div = document.createElement("div");
      div.className = "alert alert-error";
      div.textContent = msg;
      alertBox.appendChild(div);
    };

    const switchAuthView = (mode) => {
      if (!loginView || !registerView) return;
      if (alertBox) alertBox.innerHTML = "";
      const isRegister = mode === "register";
      loginView.hidden = isRegister;
      registerView.hidden = !isRegister;
      if (heading) {
        heading.textContent = isRegister ? "Criar conta de cliente" : "Entrar na sua conta";
      }
      if (subtitle) {
        subtitle.textContent = isRegister
          ? "Preencha seus dados para finalizar compras com rapidez."
          : "Acesse para finalizar compras e acompanhar seus pedidos.";
      }
      const focusTarget = document.getElementById(isRegister ? "reg-name" : "login-email");
      focusTarget?.focus();
    };

    document.getElementById("show-register-btn")?.addEventListener("click", () => switchAuthView("register"));
    document.getElementById("show-login-btn")?.addEventListener("click", () => switchAuthView("login"));

    const twoFaView = document.getElementById("auth-2fa-view");
    const twoFaForm = document.getElementById("customer-2fa-form");
    let pendingChallenge = null;

    const showCustomer2FA = (res, nextUrl) => {
      pendingChallenge = res.challenge_token;
      if (loginView) loginView.hidden = true;
      if (registerView) registerView.hidden = true;
      if (twoFaView) twoFaView.hidden = false;
      if (twoFaForm && nextUrl) twoFaForm.dataset.next = nextUrl;
      if (heading) {
        heading.textContent = res.enrollment_required
          ? "Ative a Autenticação de 2 Fatores"
          : "Verificação de Segurança (2FA)";
      }
      if (subtitle) {
        subtitle.textContent = res.message || "Informe o código do aplicativo autenticador.";
      }
      const enrollBox = document.getElementById("auth-2fa-enroll-box");
      if (enrollBox) enrollBox.hidden = !res.enrollment_required;
      if (res.enrollment_required) {
        const qrEl = document.getElementById("auth-2fa-qr");
        const secEl = document.getElementById("auth-2fa-secret");
        const recEl = document.getElementById("auth-2fa-recovery-list");
        if (qrEl && res.totp_qr_data_uri) qrEl.src = res.totp_qr_data_uri;
        if (secEl) secEl.textContent = res.totp_manual_secret || "";
        if (recEl) {
          recEl.textContent = "";
          (res.recovery_codes || []).forEach((code) => {
            const chip = document.createElement("code");
            chip.style.padding = "4px 6px";
            chip.style.background = "#fff";
            chip.style.border = "1px solid #dbe2ee";
            chip.style.borderRadius = "6px";
            chip.textContent = code;
            recEl.appendChild(chip);
          });
        }
        const copyBtn = document.getElementById("auth-2fa-copy-codes-btn");
        const dlBtn = document.getElementById("auth-2fa-download-codes-btn");
        const codes = res.recovery_codes || [];
        if (copyBtn) {
          copyBtn.onclick = async () => {
            try {
              await navigator.clipboard.writeText(codes.join("\n"));
              copyBtn.textContent = "Códigos copiados!";
              setTimeout(() => { copyBtn.textContent = "Copiar códigos"; }, 2200);
            } catch {
              copyBtn.textContent = "Copie os códigos acima";
            }
          };
        }
        if (dlBtn) {
          dlBtn.onclick = () => {
            const content = [
              "AKITEM AI Commerce - Códigos de recuperação 2FA (uso único)",
              "Guarde em local seguro:",
              ...codes,
            ].join("\n");
            const blob = new Blob([content + "\n"], { type: "text/plain;charset=utf-8" });
            const url = URL.createObjectURL(blob);
            const link = document.createElement("a");
            link.href = url;
            link.download = "akitem-recovery-codes.txt";
            document.body.appendChild(link);
            link.click();
            link.remove();
            URL.revokeObjectURL(url);
          };
        }
      }
      document.getElementById("customer-2fa-code")?.focus();
    };

    const loginForm = document.getElementById("customer-login-form");
    if (loginForm) {
      loginForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (alertBox) alertBox.innerHTML = "";
        try {
          const res = await apiJson("/api/v1/auth/login", {
            method: "POST",
            body: JSON.stringify({
              email: document.getElementById("login-email").value,
              password: document.getElementById("login-password").value,
            }),
          });
          if (res.requires_2fa) {
            showCustomer2FA(res, loginForm.dataset.next || "/");
            return;
          }
          window.location.href = loginForm.dataset.next || "/";
        } catch (err) {
          showAuthError(err.message);
        }
      });
    }

    const regForm = document.getElementById("customer-register-form");
    if (regForm) {
      regForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (alertBox) alertBox.innerHTML = "";
        try {
          const res = await apiJson("/api/v1/auth/register", {
            method: "POST",
            body: JSON.stringify({
              full_name: document.getElementById("reg-name").value,
              email: document.getElementById("reg-email").value,
              password: document.getElementById("reg-password").value,
            }),
          });
          if (res.requires_2fa) {
            showCustomer2FA(res, regForm.dataset.next || "/");
            return;
          }
          window.location.href = regForm.dataset.next || "/";
        } catch (err) {
          showAuthError(err.message);
        }
      });
    }

    if (twoFaForm) {
      twoFaForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (alertBox) alertBox.innerHTML = "";
        try {
          await apiJson("/api/v1/auth/2fa/verify", {
            method: "POST",
            body: JSON.stringify({
              challenge_token: pendingChallenge,
              code: document.getElementById("customer-2fa-code").value,
            }),
          });
          window.location.href = twoFaForm.dataset.next || "/";
        } catch (err) {
          showAuthError(err.message);
        }
      });
    }
  }

  // Hero Showcase: 4 cards de miniatura, indicadores, swipe e teclado
  function initHeroSlider() {
    const hero = document.getElementById("ak-hero");
    if (!hero || hero.dataset.bound === "1") return;
    hero.dataset.bound = "1";

    const stageItems = Array.from(hero.querySelectorAll(".fig-hero-stage-item"));
    const copySlides = Array.from(hero.querySelectorAll(".fig-hero-copy-item"));
    const thumbs = Array.from(hero.querySelectorAll(".fig-thumb-card"));
    const dots = Array.from(hero.querySelectorAll(".fig-dot"));
    const studioBtn = document.getElementById("ak-hero-studio-btn");
    const liveRegion = document.getElementById("ak-hero-live");
    const swipeZone = hero.querySelector(".fig-hero-right");

    const total = stageItems.length;
    if (total === 0) return;

    let activeIdx = Number(hero.dataset.initialIdx || 0);
    if (Number.isNaN(activeIdx) || activeIdx < 0 || activeIdx >= total) {
      activeIdx = 0;
    }
    const preloadedSrcs = new Set();

    const preloadNextSlide = (idx) => {
      if (total <= 1) return;
      const nextIdx = (idx + 1) % total;
      const src = stageItems[nextIdx]?.dataset.stageSrc;
      if (!src || preloadedSrcs.has(src)) return;
      preloadedSrcs.add(src);
      const loader = new Image();
      loader.src = src;
    };

    const goToSlide = (targetIdx) => {
      if (total <= 1) return;
      const idx = ((targetIdx % total) + total) % total;
      if (idx === activeIdx) return;
      activeIdx = idx;

      const curStage = stageItems[idx];

      stageItems.forEach((item, i) => {
        const active = i === idx;
        item.classList.toggle("is-active", active);
        item.setAttribute("aria-hidden", active ? "false" : "true");
        const link = item.querySelector("a");
        if (link) link.tabIndex = active ? 0 : -1;
      });

      copySlides.forEach((slide, i) => {
        const active = i === idx;
        slide.classList.toggle("is-active", active);
        slide.setAttribute("aria-hidden", active ? "false" : "true");
        slide.querySelectorAll("a, button").forEach((el) => {
          el.tabIndex = active ? 0 : -1;
        });
      });

      thumbs.forEach((thumb, i) => {
        const active = i === idx;
        thumb.classList.toggle("is-active", active);
        thumb.setAttribute("aria-selected", active ? "true" : "false");
      });

      dots.forEach((dot, i) => {
        const active = i === idx;
        dot.classList.toggle("is-active", active);
        dot.setAttribute("aria-current", active ? "true" : "false");
      });

      if (studioBtn && curStage) {
        studioBtn.dataset.title = curStage.dataset.name || "";
        studioBtn.dataset.sku = curStage.dataset.sku || "";
        studioBtn.dataset.accent = curStage.dataset.accent || "cozinha-cafe";
        studioBtn.dataset.img = curStage.dataset.stageSrc || "";
        studioBtn.setAttribute(
          "aria-label",
          "Ampliar " + (curStage.dataset.name || "") + " em tela cheia"
        );
      }

      if (liveRegion && curStage) {
        liveRegion.textContent =
          "Destaque " + (idx + 1) + " de " + total + ": " + (curStage.dataset.name || "");
      }

      preloadNextSlide(idx);
    };

    [...thumbs, ...dots].forEach((ctrl) => {
      ctrl.addEventListener("click", () => {
        const idx = Number(ctrl.dataset.slideTarget || 0);
        goToSlide(idx);
      });
    });

    hero.querySelectorAll(".js-hero-prev").forEach((btn) => {
      btn.addEventListener("click", () => goToSlide(activeIdx - 1));
    });

    hero.querySelectorAll(".js-hero-next").forEach((btn) => {
      btn.addEventListener("click", () => goToSlide(activeIdx + 1));
    });

    hero.addEventListener("keydown", (e) => {
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        goToSlide(activeIdx - 1);
      } else if (e.key === "ArrowRight") {
        e.preventDefault();
        goToSlide(activeIdx + 1);
      }
    });

    if (swipeZone) {
      let startX = 0;
      let startY = 0;
      let tracking = false;

      swipeZone.addEventListener("pointerdown", (e) => {
        if (e.button !== 0 && e.pointerType === "mouse") return;
        startX = e.clientX;
        startY = e.clientY;
        tracking = true;
      });

      swipeZone.addEventListener("pointerup", (e) => {
        if (!tracking) return;
        tracking = false;
        const dx = e.clientX - startX;
        const dy = e.clientY - startY;
        if (Math.abs(dx) > 48 && Math.abs(dx) > Math.abs(dy) * 1.25) {
          goToSlide(dx < 0 ? activeIdx + 1 : activeIdx - 1);
        }
      });

      swipeZone.addEventListener("pointercancel", () => {
        tracking = false;
      });
    }

    preloadNextSlide(activeIdx);
  }

  // Palco de detalhe: modo dia/noite, zoom, rotacao, favoritos e compartilhamento
  function initDetailStage() {
    const shell = document.getElementById("ak-detail-shell");
    if (!shell || shell.dataset.bound === "1") return;
    shell.dataset.bound = "1";

    const stage = document.getElementById("ak-detail-stage");
    const img = document.getElementById("ak-detail-image");
    const zoomBtn = document.getElementById("ak-stage-zoom-btn");
    const rotateBtn = document.getElementById("ak-stage-rotate-btn");
    const dayNightBtn = document.getElementById("ak-daynight-toggle");

    let isZoomed = false;
    const tiltAngles = ["0deg", "14deg", "-14deg"];
    let tiltIdx = 0;

    if (zoomBtn && img) {
      zoomBtn.addEventListener("click", () => {
        isZoomed = !isZoomed;
        zoomBtn.setAttribute("aria-pressed", isZoomed ? "true" : "false");
        img.style.setProperty("--img-scale", isZoomed ? "1.34" : "1");
      });
    }

    if (rotateBtn && img) {
      rotateBtn.addEventListener("click", () => {
        tiltIdx = (tiltIdx + 1) % tiltAngles.length;
        const active = tiltIdx !== 0;
        rotateBtn.setAttribute("aria-pressed", active ? "true" : "false");
        img.style.setProperty("--img-tilt", tiltAngles[tiltIdx]);
      });
    }

    if (dayNightBtn && stage && img) {
      dayNightBtn.addEventListener("click", () => {
        const nextMode = stage.dataset.dayNight === "night" ? "day" : "night";
        stage.dataset.dayNight = nextMode;
        shell.dataset.dayNight = nextMode;
        dayNightBtn.setAttribute("aria-pressed", nextMode === "night" ? "true" : "false");
        const nextSrc = nextMode === "night" ? img.dataset.nightSrc : img.dataset.daySrc;
        if (nextSrc && img.getAttribute("src") !== nextSrc) {
          img.setAttribute("src", nextSrc);
        }
      });
    }

    // Sincroniza estado de favorito salvo localmente
    const favStorageKey = "akitem_favorites";
    const readFavs = () => {
      try {
        const raw = window.localStorage.getItem(favStorageKey);
        const parsed = raw ? JSON.parse(raw) : [];
        return Array.isArray(parsed) ? parsed : [];
      } catch (_err) {
        return [];
      }
    };

    const notifyToast = (msg) => {
      const toastEl = document.getElementById("app-toast");
      if (!toastEl) return;
      toastEl.textContent = msg;
      toastEl.classList.add("show");
      window.setTimeout(() => toastEl.classList.remove("show"), 2500);
    };

    shell.querySelectorAll(".js-fav-product").forEach((btn) => {
      const sku = btn.dataset.sku || "";
      const labelEl = btn.querySelector(".js-fav-label");
      const updateFavBtn = (active) => {
        btn.classList.toggle("is-favorited", active);
        btn.setAttribute("aria-pressed", active ? "true" : "false");
        if (labelEl) labelEl.textContent = active ? "Favoritado" : "Favoritar";
      };

      updateFavBtn(readFavs().includes(sku));

      btn.addEventListener("click", () => {
        const current = readFavs();
        const exists = current.includes(sku);
        const updated = exists ? current.filter((item) => item !== sku) : [...current, sku];
        try {
          window.localStorage.setItem(favStorageKey, JSON.stringify(updated));
        } catch (_err) {
          // Ignora indisponibilidade de storage em navegacao privada restrita
        }
        updateFavBtn(!exists);
        notifyToast(
          !exists
            ? "Produto salvo nos seus favoritos."
            : "Produto removido dos favoritos."
        );
      });
    });

    shell.querySelectorAll(".js-share-product").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const relUrl = btn.dataset.url || window.location.pathname;
        const absUrl = new URL(relUrl, window.location.origin).toString();
        const title = btn.dataset.title || document.title;

        if (navigator.share) {
          try {
            await navigator.share({ title, url: absUrl });
            return;
          } catch (_err) {
            // Segue para copia na area de transferencia se compartilhamento for cancelado
          }
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
          try {
            await navigator.clipboard.writeText(absUrl);
            notifyToast("Link do produto copiado!");
            return;
          } catch (_err) {
            // Ignora falha de permissao
          }
        }
        notifyToast(absUrl);
      });
    });
  }

  // Modal de estudio em tela cheia com trap de foco e Esc
  function initStudioMediaModal() {
    if (window.__akStudioModalBound) return;
    window.__akStudioModalBound = true;

    const modal = document.getElementById("studio-media-modal");
    const closeBtn = document.getElementById("studio-media-close");
    const imgEl = document.getElementById("studio-media-img");
    const skuEl = document.getElementById("studio-media-sku");
    const titleEl = document.getElementById("studio-media-title");
    const zoomBtn = document.getElementById("studio-zoom-toggle");
    const rotateBtn = document.getElementById("studio-rotate-toggle");
    if (!modal || !closeBtn || !imgEl) return;

    let lastFocused = null;
    let studioZoomed = false;
    let studioTilt = 0;
    const tiltSteps = [0, 14, -14];

    const resetTransform = () => {
      studioZoomed = false;
      studioTilt = 0;
      imgEl.style.setProperty("--studio-scale", "1");
      imgEl.style.setProperty("--studio-tilt", "0deg");
      if (zoomBtn) zoomBtn.setAttribute("aria-pressed", "false");
      if (rotateBtn) rotateBtn.setAttribute("aria-pressed", "false");
    };

    const closeModal = () => {
      if (modal.hidden) return;
      modal.classList.remove("is-open", "is-loading");
      modal.hidden = true;
      document.body.style.overflow = "";
      resetTransform();
      if (lastFocused && typeof lastFocused.focus === "function") {
        lastFocused.focus();
      }
    };

    const openModal = (trigger) => {
      lastFocused = document.activeElement;
      const src = trigger.dataset.img || "/static/images/products/cafeteira-italiana-3-xicaras.png";
      const title = trigger.dataset.title || "Produto AKITEM";
      const sku = trigger.dataset.sku || "";
      const accent = trigger.dataset.accent || "cozinha-cafe";

      resetTransform();
      modal.dataset.accent = accent;
      if (skuEl) skuEl.textContent = sku ? "ESTÚDIO AKITEM · REF " + sku : "ESTÚDIO AKITEM";
      if (titleEl) titleEl.textContent = title;

      modal.classList.add("is-loading");
      imgEl.onload = () => modal.classList.remove("is-loading");
      imgEl.onerror = () => modal.classList.remove("is-loading");
      imgEl.setAttribute("src", src);
      imgEl.setAttribute("alt", title);
      if (imgEl.complete) {
        modal.classList.remove("is-loading");
      }

      modal.hidden = false;
      document.body.style.overflow = "hidden";
      window.requestAnimationFrame(() => modal.classList.add("is-open"));
      closeBtn.focus();
    };

    document.addEventListener("click", (e) => {
      const trigger = e.target.closest(".js-open-studio-media");
      if (!trigger) return;
      e.preventDefault();
      openModal(trigger);
    });

    closeBtn.addEventListener("click", closeModal);
    modal.querySelector(".ak-studio-backdrop")?.addEventListener("click", closeModal);

    if (zoomBtn) {
      zoomBtn.addEventListener("click", () => {
        studioZoomed = !studioZoomed;
        zoomBtn.setAttribute("aria-pressed", studioZoomed ? "true" : "false");
        imgEl.style.setProperty("--studio-scale", studioZoomed ? "1.36" : "1");
      });
    }

    if (rotateBtn) {
      rotateBtn.addEventListener("click", () => {
        studioTilt = (studioTilt + 1) % tiltSteps.length;
        const deg = tiltSteps[studioTilt];
        rotateBtn.setAttribute("aria-pressed", studioTilt !== 0 ? "true" : "false");
        imgEl.style.setProperty("--studio-tilt", deg + "deg");
      });
    }

    document.addEventListener("keydown", (e) => {
      if (modal.hidden) return;
      if (e.key === "Escape") {
        e.preventDefault();
        closeModal();
        return;
      }
      if (e.key === "Tab") {
        const focusables = [closeBtn, zoomBtn, rotateBtn].filter(
          (el) => el && !el.disabled && el.offsetParent !== null
        );
        if (focusables.length === 0) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    });
  }

  // Cursor customizado para mouse/trackpad (fallback nativo no touch)
  function initCustomCursor() {
    if (window.__akCursorBound) return;
    const finePointer = window.matchMedia("(hover: hover) and (pointer: fine)").matches;
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const cursor = document.getElementById("ak-cursor");
    if (!finePointer || reducedMotion || !cursor) return;
    window.__akCursorBound = true;

    const pill = cursor.querySelector(".ak-cursor-pill");
    let rafPending = false;
    let lastX = -100;
    let lastY = -100;

    const renderCursor = () => {
      rafPending = false;
      cursor.style.setProperty("--cx", lastX + "px");
      cursor.style.setProperty("--cy", lastY + "px");
    };

    document.addEventListener("pointermove", (e) => {
      if (e.pointerType && e.pointerType !== "mouse") return;
      lastX = e.clientX;
      lastY = e.clientY;
      cursor.classList.add("is-visible");

      const hintTarget = e.target.closest("[data-cursor]");
      const hintText = hintTarget ? hintTarget.getAttribute("data-cursor") : "";
      if (hintText && pill) {
        pill.textContent = hintText;
        cursor.classList.add("has-pill");
      } else {
        cursor.classList.remove("has-pill");
      }

      if (!rafPending) {
        rafPending = true;
        window.requestAnimationFrame(renderCursor);
      }
    });

    document.addEventListener("pointerdown", () => cursor.classList.add("is-clicking"));
    document.addEventListener("pointerup", () => {
      window.setTimeout(() => cursor.classList.remove("is-clicking"), 140);
    });
    document.addEventListener("mouseleave", () => cursor.classList.remove("is-visible"));
  }

  // Transicao suave sem recarregamento completo entre vitrine e detalhe
  function initSharedTransitions() {
    if (window.__akSharedNavBound) return;
    window.__akSharedNavBound = true;

    const veil = document.getElementById("ak-transition-veil");
    let isNavigating = false;

    const reinitCurrentMain = () => {
      initHeroSlider();
      initDetailStage();
      initScrollReveal();
    };

    const swapMainFromHtml = (htmlText, fallbackUrl) => {
      const parsed = new DOMParser().parseFromString(htmlText, "text/html");
      const nextMain = parsed.querySelector("main");
      const curMain = document.querySelector("main");
      if (!nextMain || !curMain) {
        window.location.href = fallbackUrl;
        return false;
      }
      document.title = parsed.title || document.title;
      curMain.replaceWith(nextMain);
      reinitCurrentMain();
      window.scrollTo(0, 0);
      return true;
    };

    const markTransitionSource = (originEl, isGoingToDetail) => {
      document.querySelectorAll("[data-vt-temp]").forEach((el) => {
        el.style.viewTransitionName = "";
        el.removeAttribute("data-vt-temp");
      });
      if (!originEl || !document.startViewTransition) return;

      if (isGoingToDetail) {
        const card = originEl.closest(".product-card");
        const heroItem = originEl.closest("#ak-hero")?.querySelector(".fig-hero-stage-item.is-active");
        const sourceImg = card ? card.querySelector("img") : heroItem?.querySelector("img");
        const sourceStage = card || originEl.closest("#ak-hero")?.querySelector(".fig-hero-right");
        if (sourceImg) {
          sourceImg.style.viewTransitionName = "ak-product-hero";
          sourceImg.setAttribute("data-vt-temp", "1");
        }
        if (sourceStage) {
          sourceStage.style.viewTransitionName = "ak-accent-stage";
          sourceStage.setAttribute("data-vt-temp", "1");
        }
      }
    };

    const navigateSmoothly = async (targetHref, accentSlug, pushHistory, originEl) => {
      if (isNavigating) return;
      isNavigating = true;

      const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      const waitMs = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));
      const goingDetail = targetHref.startsWith("/produto/");

      try {
        const fetchPromise = fetch(targetHref, {
          credentials: "same-origin",
          headers: { Accept: "text/html" },
        });

        if (!reduced && veil && !document.startViewTransition) {
          veil.dataset.accent = accentSlug || "cozinha-cafe";
          veil.classList.remove("is-revealing");
          veil.classList.add("is-covering");
          await waitMs(440);
        }

        const resp = await fetchPromise;
        if (!resp.ok) {
          window.location.href = targetHref;
          return;
        }
        const html = await resp.text();

        if (!reduced && typeof document.startViewTransition === "function") {
          markTransitionSource(originEl, goingDetail);
          const vt = document.startViewTransition(() => {
            swapMainFromHtml(html, targetHref);
          });
          if (pushHistory) {
            window.history.pushState({ akPath: targetHref }, "", targetHref);
          }
          await vt.finished;
        } else {
          swapMainFromHtml(html, targetHref);
          if (pushHistory) {
            window.history.pushState({ akPath: targetHref }, "", targetHref);
          }
        }

        if (veil) {
          veil.classList.remove("is-covering");
          veil.classList.add("is-revealing");
          window.setTimeout(() => veil.classList.remove("is-revealing"), 420);
        }
      } catch (_err) {
        window.location.href = targetHref;
      } finally {
        isNavigating = false;
      }
    };

    document.addEventListener("click", (e) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) {
        return;
      }
      const link = e.target.closest("a[href]");
      if (!link) return;
      const url = new URL(link.href, window.location.origin);
      if (url.origin !== window.location.origin) return;

      const isProductRoute = url.pathname.startsWith("/produto/");
      const isStoreHomeReturn = url.pathname === "/" && link.classList.contains("js-transition-back");
      if (!isProductRoute && !isStoreHomeReturn) return;

      e.preventDefault();
      const accentFromCard = link.closest("[data-accent]")?.getAttribute("data-accent");
      const accent = link.dataset.accent || accentFromCard || "cozinha-cafe";
      navigateSmoothly(url.pathname + url.search, accent, true, link);
    });

    window.addEventListener("popstate", () => {
      const path = window.location.pathname;
      if (path === "/" || path.startsWith("/produto/")) {
        navigateSmoothly(path + window.location.search, "cozinha-cafe", false, null);
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    refreshCartBadge();
    renderCartPage();
    initCheckoutPage();
    initAuthForms();
    initCountdown();
    initScrollReveal();
    initHeroSlider();
    initDetailStage();
    initStudioMediaModal();
    initSharedTransitions();
    initCustomCursor();
  });
})();
