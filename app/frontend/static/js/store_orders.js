/* Finalizar compra, Meus Pedidos, telefone da conta e pagina da reserva */
(function () {
  "use strict";

  const { apiJson, formatBRL, refreshCartBadge, showToast, writeCouponMessage, requestNotes } = window.AlphatrixStore;

  // Meus Pedidos: confirmar ou trocar o WhatsApp da conta
  function initAccountPhone() {
    const form = document.getElementById("account-phone-form");
    if (!form) return;
    if (location.hash === "#account-phone") document.getElementById("account-phone").open = true;
    const codeForm = document.getElementById("account-phone-code-form");
    const feedback = document.getElementById("account-phone-feedback");
    const value = (id) => document.getElementById(id)?.value.trim() || undefined;
    const bind = (target, action) => target.addEventListener("submit", async (e) => {
      e.preventDefault();
      e.submitter.disabled = true;
      feedback.textContent = "";
      try {
        await action();
      } catch (err) {
        feedback.textContent = err.message;
      } finally {
        e.submitter.disabled = false;
      }
    });
    const post = (path, body) => apiJson(`/api/v1/account/phone${path}`, { method: "POST", body: JSON.stringify(body) });

    bind(form, async () => {
      const res = await post("", {
        phone: value("account-phone-new"),
        password: document.getElementById("account-phone-password")?.value,
        code: value("account-phone-2fa"),
      });
      if (!res.sent) throw new Error("Não conseguimos enviar o código agora. Tente mais tarde. O número de antes continua valendo.");
      form.hidden = true;
      codeForm.hidden = false;
      feedback.textContent = `Enviamos um código para o número de ${res.phone}. Ele vale por 10 minutos.`;
      document.getElementById("account-phone-code").focus();
    });
    bind(codeForm, async () => {
      await post("/confirm", { code: value("account-phone-code") });
      window.location.reload();
    });
  }

  // Meus Pedidos: aceite de lembretes e avaliacao de produto recebido
  function initOrdersPage() {
    const consent = document.getElementById("marketing-consent");
    consent?.addEventListener("change", async () => {
      try {
        const res = await apiJson("/api/v1/account/marketing-consent", {
          method: "PUT",
          body: JSON.stringify({ accept: consent.checked }),
        });
        showToast(res.accept ? "Você vai receber lembretes." : "Você não vai mais receber lembretes.");
      } catch (err) {
        consent.checked = !consent.checked;
        showToast(err.message);
      }
    });
    const form = document.getElementById("review-form");
    form?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const product = document.getElementById("review-product");
      const btn = form.querySelector('button[type="submit"]');
      btn.disabled = true;
      try {
        await apiJson("/api/v1/account/reviews", {
          method: "POST",
          body: JSON.stringify({
            product_id: Number(product.value),
            rating: Number(document.getElementById("review-rating").value),
            comment: document.getElementById("review-comment").value.trim() || null,
          }),
        });
        showToast("Obrigado. Sua avaliação aparece depois que a loja conferir.");
        product.selectedOptions[0].remove();
        document.getElementById("review-comment").value = "";
        if (!product.options.length) form.closest("section").remove();
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });
  }

  // Formulario de checkout (Retirada na loja + Mercado Pago Sandbox quando liberado)
  const byId = (id) => document.getElementById(id);
  const setText = (id, text) => { if (byId(id)) byId(id).textContent = text; };
  const fieldText = (id) => byId(id)?.value?.trim() || "";
  const digitsOf = (text) => (text || "").replace(/\D/g, "");

  /** O que as partes da pagina dividem: carrinho, cupom em uso e campos dos dois formularios. */
  function checkoutPage(cart, form, mpForm) {
    const payBtn = byId("mp-checkout-submit-btn");
    const campaign = cart?.campaign_coupon;
    return {
      cart,
      form,
      mpForm,
      payBtn,
      paySuffix: payBtn?.dataset.suffix || "",
      mode: byId("mp_fulfillment_mode"),
      cep: byId("mp_shipping_cep"),
      couponInput: byId("coupon-input"),
      quoteBox: byId("quote-feedback"),
      campaign,
      campaignEnded: false,
      couponCode: campaign?.code || null,
      quoteSeq: 0,
    };
  }

  function renderCheckoutItems(cart) {
    const summary = byId("checkout-items-summary");
    if (!cart || !summary) return;
    if (cart.items.length === 0) {
      summary.textContent = "Seu carrinho está vazio.";
      ["checkout-submit-btn", "mp-checkout-submit-btn"].forEach((id) => { if (byId(id)) byId(id).disabled = true; });
      return;
    }
    summary.replaceChildren(...cart.items.map((item) => {
      const line = document.createElement("div");
      line.style.marginBottom = "6px";
      line.append(`${item.quantity}x ${item.name} — ${formatBRL(item.line_total)}`, ...requestNotes(item));
      return line;
    }));
  }

  const isUsingPickup = (page) =>
    !page.mpForm || document.querySelector('input[name="checkout_option"]:checked')?.value === "pickup";

  function sayQuote(page, text, isError = false) {
    if (!page.quoteBox) return;
    page.quoteBox.textContent = text;
    page.quoteBox.classList.toggle("is-error", isError);
  }

  function sayCoupon(page) {
    const { campaign, couponCode } = page;
    sayQuote(page, couponCode ? "Cupom aplicado." : "");
    // Sem cupom em uso, lembra o que falta para o desconto da campanha
    if (page.quoteBox && campaign && (couponCode === campaign.code || !couponCode) && !page.campaignEnded) {
      writeCouponMessage(page.quoteBox, campaign);
    }
  }

  /** O cupom deixou de valer com a pagina aberta: mostra o total sem ele, e o cliente decide. */
  async function dropCoupon(page, err) {
    if (!page.couponCode || !err.details?.remove_coupon) return false;
    page.campaignEnded = page.couponCode === page.campaign?.code;
    page.couponCode = null;
    if (page.couponInput) page.couponInput.value = "";
    await refreshQuote(page);
    sayQuote(page, `${err.message} O total foi atualizado sem o desconto.`, true);
    return true;
  }

  function renderQuote(page, quote, { isDelivery, waitingCep }) {
    const discountLine = byId("checkout-discount-line");
    if (discountLine) discountLine.hidden = Number(quote.discount) === 0;
    setText("checkout-discount", `- ${formatBRL(quote.discount)}`);
    const fee = isDelivery && Number(quote.shipping_fee) > 0 ? formatBRL(quote.shipping_fee) : "Grátis";
    setText("checkout-shipping", waitingCep ? "Informe o CEP" : fee);
    setText("checkout-total", formatBRL(quote.total));
    if (page.payBtn && !isUsingPickup(page)) {
      page.payBtn.textContent = `Pagar${waitingCep ? "" : ` ${formatBRL(quote.total)}`}${page.paySuffix}`;
    }
  }

  /** Frete por CEP e cupom sao sempre calculados no servidor. `typed`: o cliente acabou de digitar o cupom. */
  async function refreshQuote(page, typed = false) {
    const { cart } = page;
    if (!cart || cart.items.length === 0) return false;
    const isDelivery = !isUsingPickup(page) && page.mode?.value === "delivery";
    const cep = page.cep?.value.trim() || null;
    const waitingCep = isDelivery && cart.shipping_by_cep && digitsOf(cep).length !== 8;
    page.quoteSeq += 1;
    const seq = page.quoteSeq;
    try {
      const quote = await apiJson("/api/v1/cart/quote", {
        method: "POST",
        body: JSON.stringify({
          fulfillment_mode: isDelivery && !waitingCep ? "delivery" : "store_pickup",
          cep,
          coupon_code: page.couponCode,
        }),
      });
      if (seq !== page.quoteSeq) return false;
      renderQuote(page, quote, { isDelivery, waitingCep });
      if (waitingCep) sayQuote(page, "Informe o CEP para ver o frete.");
      else sayCoupon(page);
      return true;
    } catch (err) {
      if (seq !== page.quoteSeq) return false;
      if (!typed && (await dropCoupon(page, err))) return false;
      sayQuote(page, err.message, true);
      if (err.details?.confirm_phone && page.quoteBox) {
        const link = document.createElement("a");
        link.href = "/pedidos#account-phone";
        link.textContent = "Confirmar agora";
        page.quoteBox.append(" ", link);
      }
      return false;
    }
  }

  /** O resumo segue o formulario em uso: so a entrega paga online tem frete. */
  function renderCheckoutTotals(page, usingPickup) {
    const { cart } = page;
    if (!cart) return;
    const mpDelivery = page.mode?.value === "delivery";
    const isDelivery = mpDelivery && !usingPickup;
    // Total sem cupom; com cupom, quem escreve o valor e a previa do servidor
    const fullTotal = Number(cart.total_amount) + Number(page.campaign?.discount || 0);
    setText("checkout-subtotal", formatBRL(cart.subtotal));
    setText("checkout-shipping-label", isDelivery ? "Frete" : "Retirada na loja");
    setText(
      "checkout-shipping",
      isDelivery && Number(cart.shipping_fee) > 0 ? formatBRL(cart.shipping_fee) : "Grátis"
    );
    setText("checkout-total-label", usingPickup || !page.mpForm ? "Total na retirada" : "Total a pagar agora");
    setText("checkout-total", formatBRL(isDelivery ? fullTotal : cart.subtotal));
    if (page.payBtn && cart.items.length > 0) {
      page.payBtn.textContent = `Pagar ${formatBRL(mpDelivery ? fullTotal : cart.subtotal)}${page.paySuffix}`;
    }
    if (page.couponCode || cart.shipping_by_cep) refreshQuote(page);
    else sayCoupon(page);
  }

  function initCheckoutQuote(page) {
    if (page.couponInput && page.couponCode) page.couponInput.value = page.couponCode;
    byId("coupon-apply-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const previous = page.couponCode;
      page.couponCode = page.couponInput.value.trim().toUpperCase() || null;
      if (!(await refreshQuote(page, true))) page.couponCode = previous;
    });
    page.cep?.addEventListener("input", () => {
      if (digitsOf(page.cep.value).length === 8) refreshQuote(page);
    });
  }

  /** A encomenda so segue com o pagamento garantido: some a opcao de pagar na loja. */
  function requireOnlinePayment(page) {
    if (!page.cart?.items.some((item) => item.on_request)) return;
    if (page.mpForm) {
      document.querySelector('input[name="checkout_option"][value="pickup"]')?.closest("label").remove();
      return;
    }
    page.form.querySelector("#checkout-submit-btn").disabled = true;
    showCheckoutResult("error", "A encomenda é paga pelo site, e o pagamento pelo site está desligado agora. Fale com a loja ou tire o item do carrinho.");
  }

  /** Uma opcao por vez: pagar pelo Mercado Pago ou reservar para retirar. */
  function initCheckoutOptions(page) {
    const syncOption = () => {
      const usingPickup = isUsingPickup(page);
      if (page.mpForm) page.mpForm.hidden = usingPickup;
      if (page.form) page.form.hidden = !usingPickup;
      renderCheckoutTotals(page, usingPickup);
    };
    document.querySelectorAll('input[name="checkout_option"]')
      .forEach((input) => input.addEventListener("change", syncOption));

    const address = byId("mp-shipping-address-group");
    if (page.mode && address) {
      const syncAddress = () => {
        address.hidden = page.mode.value !== "delivery";
        renderCheckoutTotals(page, false);
      };
      syncAddress();
      page.mode.addEventListener("change", syncAddress);
    }
    syncOption();

    const receiver = byId("mp_delivery_receiver");
    const syncNeighbor = () => {
      const group = byId("mp-neighbor-group");
      if (group) group.hidden = receiver?.value !== "neighbor";
    };
    receiver?.addEventListener("change", syncNeighbor);
    syncNeighbor();
  }

  /** So recados prontos: o entregador nunca recebe texto escrito pelo cliente. */
  function deliveryNote() {
    const receiver = byId("mp_delivery_receiver")?.value || null;
    const number = fieldText("mp_neighbor_number");
    if (receiver === "neighbor" && !/^[0-9]{1,6}$/.test(number)) {
      throw new Error("Informe só o número da casa ou do apartamento do vizinho.");
    }
    return {
      delivery_receiver: receiver,
      neighbor_number: receiver === "neighbor" ? number : null,
      delivery_tip: byId("mp_delivery_tip")?.value || null,
    };
  }

  const isPhone = (text) => digitsOf(text).length >= 8 && digitsOf(text).length <= 15;

  /** Confere os campos e monta o pedido pago online. */
  function onlineOrder(page) {
    const mode = byId("mp_fulfillment_mode")?.value || "delivery";
    const name = fieldText("mp_customer_name");
    const phone = fieldText("mp_customer_phone");
    const address = fieldText("mp_shipping_address");
    const isDelivery = mode === "delivery";
    if (name.length < 2) throw new Error("Informe seu nome completo (mínimo 2 caracteres).");
    if (!isPhone(phone)) throw new Error("Informe um Telefone / WhatsApp válido com DDD (8 a 15 dígitos).");
    if (isDelivery && address.length < 8) {
      throw new Error("Informe o endereço completo de entrega (mínimo 8 caracteres).");
    }
    return {
      fulfillment_mode: mode,
      customer_name: name,
      customer_phone: phone,
      shipping_address: isDelivery ? address : null,
      shipping_cep: isDelivery ? page.cep?.value.trim() || null : null,
      ...(isDelivery ? deliveryNote() : {}),
      coupon_code: page.couponCode,
      payment_method: page.mpForm.dataset.mpPaymentMethod || "mercadopago_sandbox",
    };
  }

  /** Confere os campos e monta a reserva para retirar na loja. */
  function pickupOrder(page) {
    const nameInput = byId("customer_name");
    const phoneInput = byId("customer_phone");
    if (!nameInput || !phoneInput) {
      throw new Error("Formulário desatualizado no navegador. Recarregue a página (F5) e tente novamente.");
    }
    const name = nameInput.value.trim();
    const phone = phoneInput.value.trim();
    if (name.length < 2) {
      nameInput.focus();
      throw new Error("Informe seu nome completo (mínimo de 2 caracteres) para enviar a reserva.");
    }
    if (!isPhone(phone)) {
      phoneInput.focus();
      throw new Error("Informe um Telefone / WhatsApp válido com DDD (ex.: 11999998888, mínimo 8 dígitos).");
    }
    return {
      fulfillment_mode: "store_pickup",
      customer_name: name,
      customer_phone: phone,
      coupon_code: page.couponCode,
      payment_method: byId("payment_method").value,
      notes: fieldText("notes") || null,
    };
  }

  // A mesma chave em toda a visita: clicar duas vezes nao cria dois pedidos
  function newIdempotencyKey() {
    return typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? `chk-${crypto.randomUUID()}`
      : `chk-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  }

  const placeOrder = (key, body) =>
    apiJson("/api/v1/checkout", {
      method: "POST",
      headers: { "Idempotency-Key": key },
      body: JSON.stringify(body),
    });

  function showCheckoutResult(kind, text) {
    const box = document.createElement("div");
    box.className = `alert alert-${kind}`;
    box.textContent = text;
    byId("checkout-feedback")?.replaceChildren(box);
  }

  function showReservation(order) {
    const notified = Number(order.staff_notification?.wuzapi_sent_count || 0) > 0
      ? "Setor de Vendas notificado no WhatsApp."
      : "Pedido encaminhado ao setor de Vendas.";
    showCheckoutResult(
      "success",
      `Reserva ${order.order_number} confirmada para retirada! Total na loja: ${formatBRL(order.total_amount)}. ${notified}`
    );
    byId("checkout-root").style.display = "none";
    const link = document.createElement("a");
    link.href = "/pedidos";
    link.className = "btn btn-primary";
    link.textContent = "Ver Meus Pedidos";
    byId("checkout-feedback").appendChild(link);
  }

  /** Envia o formulario com o botao travado. Ele so destrava quando da erro, para nao repetir o pedido. */
  function bindCheckoutSubmit(page, form, buttonId, submit) {
    form?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = byId(buttonId);
      if (btn) btn.disabled = true;
      try {
        await submit();
      } catch (err) {
        await dropCoupon(page, err);
        showCheckoutResult("error", err.message);
        if (btn) btn.disabled = false;
      }
    });
  }

  async function initCheckoutPage() {
    const form = byId("checkout-form");
    const mpForm = byId("mp-checkout-form");
    if (!form && !mpForm) return;
    const cart = await refreshCartBadge();
    renderCheckoutItems(cart);
    const page = checkoutPage(cart, form, mpForm);
    requireOnlinePayment(page);
    initCheckoutQuote(page);
    initCheckoutOptions(page);

    const key = newIdempotencyKey();
    bindCheckoutSubmit(page, mpForm, "mp-checkout-submit-btn", async () => {
      const order = await placeOrder(`mp-${key}`, onlineOrder(page));
      await refreshCartBadge();
      window.location.href = order.checkout_url
        || `/pedidos?mp_order=${encodeURIComponent(order.order_number)}&mp_result=pending`;
    });
    bindCheckoutSubmit(page, form, "checkout-submit-btn", async () => {
      const order = await placeOrder(key, pickupOrder(page));
      await refreshCartBadge();
      showReservation(order);
    });
  }

  /** Frete e total antes de pagar, calculados no servidor. */
  function initReservationQuote(payForm) {
    const cep = document.getElementById("resv_shipping_cep");
    const box = document.getElementById("resv-quote");
    let last = 0;
    const refresh = async () => {
      if (cep && digitsOf(cep.value).length !== 8) {
        box.textContent = "Informe o CEP para ver o frete.";
        return;
      }
      last += 1;
      const mine = last;
      try {
        const quote = await apiJson(`/api/v1/reservations/${encodeURIComponent(payForm.dataset.reservationCode)}/quote`, {
          method: "POST",
          body: JSON.stringify({ cep: cep?.value.trim() || null }),
        });
        if (mine !== last) return;
        const fee = Number(quote.shipping_fee) > 0 ? formatBRL(quote.shipping_fee) : "Grátis";
        const total = document.createElement("strong");
        total.textContent = `Total: ${formatBRL(quote.total)}`;
        box.replaceChildren(`Frete: ${fee} · `, total);
      } catch (err) {
        if (mine === last) box.textContent = err.message;
      }
    };
    cep?.addEventListener("input", refresh);
    refresh();
  }

  function initReservationPage() {
    const countdownEl = document.getElementById("resv-countdown-label");
    if (countdownEl) {
      let remaining = Number(countdownEl.dataset.resvRemaining || 0);
      const renderClock = () => {
        if (remaining <= 0) {
          countdownEl.textContent = "Expirado";
          return false;
        }
        const mins = Math.floor(remaining / 60);
        const secs = remaining % 60;
        countdownEl.textContent = `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
        return true;
      };
      if (renderClock()) {
        const timer = window.setInterval(() => {
          remaining -= 1;
          if (!renderClock()) {
            window.clearInterval(timer);
            window.location.reload();
          }
        }, 1000);
      }
    }

    const payForm = document.getElementById("resv-pay-form");
    if (payForm) initReservationQuote(payForm);
    payForm?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const resvCode = payForm.dataset.reservationCode;
      const btn = document.getElementById("resv-pay-mp-btn");
      const feedback = document.getElementById("resv-feedback");
      if (!resvCode) return;
      if (btn) btn.disabled = true;
      try {
        const customerName = document.getElementById("resv_customer_name")?.value?.trim() || null;
        const customerPhone = document.getElementById("resv_customer_phone")?.value?.trim() || null;
        const mpPaymentMethod = payForm.dataset.mpPaymentMethod || "mercadopago_sandbox";
        const result = await apiJson(`/api/v1/reservations/${encodeURIComponent(resvCode)}/pay`, {
          method: "POST",
          body: JSON.stringify({
            customer_name: customerName,
            customer_phone: customerPhone,
            shipping_address: document.getElementById("resv_shipping_address").value.trim(),
            shipping_cep: document.getElementById("resv_shipping_cep")?.value.trim() || null,
            payment_method: mpPaymentMethod,
          }),
        });
        if (result.checkout_url) {
          window.location.href = result.checkout_url;
          return;
        }
        window.location.reload();
      } catch (err) {
        if (feedback) {
          feedback.innerHTML = "";
          const box = document.createElement("div");
          box.className = "alert alert-error";
          box.textContent = err.message;
          feedback.appendChild(box);
        }
        if (btn) btn.disabled = false;
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initCheckoutPage();
    initOrdersPage();
    initAccountPhone();
    initReservationPage();
  });
})();
