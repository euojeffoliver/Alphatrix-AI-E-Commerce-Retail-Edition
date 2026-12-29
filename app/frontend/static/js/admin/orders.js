/* Aba Pedidos: lista, separacao, retirada no balcao, relatorio e estorno com 2FA. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.ui || !document.getElementById("orders-list")) return;
  const { el, button, table, fill, say, run, send, onTab, isoDate } = A.ui;
  const API = "/api/v1/admin";
  const money = A.formatBRL;
  let page = 1;

  const statusPill = (order) =>
    el("span", { class: `status-pill ax-order-${order.status}` }, order.status_label);

  // A regra de cada etiqueta fica no servidor (refund_state); aqui so entra a cor
  const REFUND_PILLS = { refund_due: "ax-order-cancelled", refund_processing: "packing", partly_refunded: "pickup", refunded: "pickup" };
  const refundPill = (order) =>
    order.refund_state ? el("span", { class: `status-pill ${REFUND_PILLS[order.refund_state]}` }, order.refund_label) : null;

  const deliveryLabel = (o) => {
    if (o.is_pickup) return "Retirada";
    if (o.needs_courier) return "Entrega · escolha o entregador";
    return o.courier_name ? `Entrega · ${o.courier_name}` : "Entrega";
  };

  const orderUrl = (number, suffix = "") => `${API}/orders/${encodeURIComponent(number)}${suffix}`;

  async function loadList() {
    const params = new URLSearchParams({ page });
    const status = document.getElementById("orders-status-filter").value;
    const search = document.getElementById("orders-search").value.trim();
    if (status) params.set("status", status);
    if (search) params.set("search", search);
    await run(null, "orders-feedback", async () => {
      const data = await A.adminApi(`${API}/orders?${params}`);
      fill(
        "orders-list",
        el("p", { class: "ax-sub" }, data.total === 1 ? "1 pedido" : `${data.total} pedidos`),
        table(
          ["Pedido", "Cliente", "Total", "Pagamento", "Situação", ""],
          data.items.map((o) => [
            el("div", {}, el("strong", {}, o.order_number), el("small", { class: "ax-sub" }, o.created_at)),
            el("div", {}, o.customer_name || "—", el("small", { class: "ax-sub" }, deliveryLabel(o))),
            money(o.total_amount),
            el("div", {}, o.payment_status_label, el("small", { class: "ax-sub" }, o.payment_method_label)),
            el("div", {}, statusPill(o), " ", refundPill(o)),
            button("Abrir", () => openOrder(o.order_number)),
          ]),
          "Nenhum pedido encontrado."
        ),
        el(
          "div",
          { class: "ax-actions" },
          page > 1 ? button("Anteriores", () => turnPage(-1)) : null,
          data.has_more ? button("Próximos", () => turnPage(1)) : null
        )
      );
    });
  }

  function turnPage(step) {
    page += step;
    return loadList();
  }

  const line = (label, value) =>
    value ? el("div", { class: "ax-line" }, el("span", {}, label), el("strong", {}, value)) : null;

  async function openOrder(number) {
    const dialog = document.getElementById("order-dialog");
    const order = await run(null, "orders-feedback", () => A.adminApi(orderUrl(number)));
    if (!order) return;
    fill("order-dialog-body", orderDetail(order));
    if (!dialog.open) dialog.showModal();
  }

  const group = (title, ...children) => el("section", { class: "ax-order-group" }, el("h3", {}, title), ...children);

  /** O que foi combinado na encomenda: prazo dito na compra e o detalhe escrito pelo cliente. */
  const requestNotes = (item) => [
    item.on_request ? `Sob encomenda${item.request_days ? `, prazo estimado: ${item.request_days}` : ""}` : "",
    item.request_note ? `Detalhe: ${item.request_note}` : "",
  ].filter(Boolean).map((text) => el("small", { class: "ax-sub" }, text));

  function orderDetail(o) {
    const steps = o.next_statuses.filter((next) => next.value !== "cancelled");
    const canCancel = steps.length !== o.next_statuses.length;
    return [
      el("h2", { class: "admin-card-title", id: "order-dialog-title" }, `Pedido ${o.order_number}`),
      el("p", { class: "ax-sub" }, `${o.created_at} · `, statusPill(o), " ", refundPill(o)),
      group(
        o.is_pickup ? "Cliente e retirada" : "Cliente e entrega",
        line("Cliente", [o.customer_name, o.customer_phone].filter(Boolean).join(" · ")),
        o.recipient_name && o.recipient_name !== o.customer_name ? line("Quem recebe", o.recipient_name) : null,
        line(o.is_pickup ? "Retirada" : "Endereço", o.shipping_address),
        line("Retirar até", o.payment_status === "pay_on_pickup" ? o.pickup_deadline : null),
        line("Observação", o.notes)
      ),
      group(
        "Itens e pagamento",
        table(
          ["Produto", "Quantidade", "Valor"],
          o.items.map((i) => [
            el("div", {}, `${i.name} (${i.sku})`, ...requestNotes(i)), String(i.quantity), money(i.line_total),
          ]),
          "Sem itens."
        ),
        o.discount_amount > 0 ? line(`Desconto ${o.coupon_code || ""}`, `- ${money(o.discount_amount)}`) : null,
        o.shipping_fee > 0 ? line("Frete", money(o.shipping_fee)) : null,
        line("Total", money(o.total_amount)),
        line("Pagamento", `${o.payment_method_label} (${o.payment_status_label})`),
        refundHistory(o)
      ),
      el("div", { id: "order-dialog-feedback", class: "ax-feedback" }),
      courierGroup(o),
      progressGroup(o, steps),
      o.history.length
        ? group(
            "Histórico",
            table(["Quando", "Situação", "Quem mudou"], o.history.map((h) => [h.at, h.status_label, h.by]), "")
          )
        : null,
      canCancel || o.refund.can_refund || o.refund.pending
        ? group(
            "Cancelamento e estorno",
            pendingRefundNote(o.refund.pending),
            el(
              "div",
              { class: "ax-actions" },
              canCancel ? button("Cancelar pedido", (e) => changeStatus(e.currentTarget, o, "cancelled"), "danger") : null,
              refundButtons(o)
            )
          )
        : null,
    ].filter(Boolean);
  }

  const COURIER_TOLD = {
    sent: (name) => `${name} foi avisado da entrega.`,
    queued: (name) => `${name} está com a entrega. O aviso sai na vez dele ou quando a loja abrir.`,
    skipped: (name) => `${name} já estava com a entrega.`,
  };
  const courierTold = (name, detail) =>
    COURIER_TOLD[detail]?.(name) || `${name} está com a entrega, mas o WhatsApp não saiu. Avise por telefone.`;

  const courierNotes = (c) => [
    c.declined.length ? line("Não pode ir", c.declined.join(", ")) : null,
    c.everyone_declined ? el("p", { class: "ax-note" }, "Todos avisaram que não podem ir. Combine com um deles antes de escolher.") : null,
  ];

  const courierSelect = (options, label) => {
    const select = el(
      "select",
      { class: "admin-input", id: "order-courier" },
      el("option", { value: "" }, "Escolha"),
      options.map((person) => el("option", { value: String(person.id) }, person.name))
    );
    return { select, field: el("div", { class: "ax-form" }, el("label", { for: "order-courier" }, label, select)) };
  };

  /** Quem esta com a entrega, com a troca liberada ate ele sair. */
  function courierGroup(o) {
    const c = o.courier;
    if (!c || (!c.can_change && !c.name)) return null;
    if (!c.can_change) return group("Entregador", line(o.status === "delivered" ? "Entregou" : "Com a entrega", c.name));
    const others = c.options.filter((person) => person.id !== c.id);
    const { select, field } = courierSelect(others, c.id ? "Trocar por" : "Quem leva a entrega");
    return group(
      "Entregador",
      c.id ? line("Com a entrega", c.name) : el("p", { class: "ax-note" }, others.length ? "Ninguém está com esta entrega. Escolha quem leva." : NO_COURIER),
      ...courierNotes(c),
      others.length ? field : null,
      others.length
        ? el("div", { class: "ax-actions" }, button(c.id ? "Trocar entregador" : "Escolher entregador", (e) => chooseCourier(e.currentTarget, o, select), c.id ? "ghost" : "primary"))
        : null
    );
  }

  const NO_COURIER = "Nenhum entregador ativo, então ninguém é avisado. Cadastre em Configurações, Integrações, WhatsApp, Avisos.";

  async function chooseCourier(btn, order, select) {
    const current = order.courier;
    if (!select.value) return say("order-dialog-feedback", "Escolha o entregador.", false);
    const name = select.selectedOptions[0].textContent;
    if (current.id && !(await A.ui.ask(`${name} passa a levar o pedido ${order.order_number}. ${current.name} é avisado de que não precisa ir.`))) return;
    const done = await run(btn, "order-dialog-feedback", () =>
      send(orderUrl(order.order_number, "/courier"), "PUT", { courier_id: Number(select.value), replaces: current.id })
    );
    if (!done) return;
    await openOrder(order.order_number);
    say("order-dialog-feedback", courierTold(done.courier_name, done.notify_detail));
    loadList();
  }

  /** Andamento. Na entrega, a preparacao so comeca com alguem escolhido para levar. */
  function progressGroup(o, steps) {
    if (!steps.length) return null;
    const c = o.courier;
    const choosing = c?.choose_with_step && !c.can_change;
    const choice = choosing && c.options.length ? courierSelect(c.options, "Quem leva a entrega") : null;
    if (choice && c.options.length === 1) choice.select.value = String(c.options[0].id);
    return group(
      "Andamento do pedido",
      choosing && !c.options.length ? el("p", { class: "ax-note" }, NO_COURIER) : null,
      choice ? el("p", { class: "ax-sub" }, "Escolha o entregador ao começar a preparar. Só ele recebe o aviso e já vem para a loja.") : null,
      choice?.field,
      el(
        "div",
        { class: "ax-actions" },
        // So o proximo passo em destaque: pular etapas continua possivel, mas nao chama atencao
        steps.map((next, i) =>
          button(`Marcar: ${next.label}`, (e) => changeStatus(e.currentTarget, o, next.value, choice?.select), i ? "ghost" : "primary")
        )
      )
    );
  }

  function showInDialog(content) {
    fill("order-dialog-body", content);
    document.getElementById("order-dialog").scrollTop = 0;
  }

  async function changeStatus(btn, order, status, courier) {
    const leaves = courier && !["cancelled", "delivered"].includes(status);
    if (leaves && !courier.value) {
      say("order-dialog-feedback", "Escolha o entregador antes de continuar.", false);
      return courier.focus();
    }
    if (
      status === "cancelled" &&
      !(await A.ui.ask(
        `O pedido ${order.order_number} é cancelado. Isso não pode ser desfeito.` +
          (order.payment_status === "paid" ? " O dinheiro só volta ao cliente quando você fizer o estorno." : "")
      ))
    ) {
      return;
    }
    const done = await run(btn, "order-dialog-feedback", () =>
      send(orderUrl(order.order_number, "/status"), "PATCH", { status, notify_customer: true, ...(leaves ? { courier_id: Number(courier.value) } : {}) })
    );
    if (!done) return;
    await openOrder(order.order_number);
    say("order-dialog-feedback", done.refund_required ? "Pedido cancelado. Falta estornar o dinheiro."
        : done.courier_notify ? `Situação atualizada. ${courierTold(done.courier_name, done.courier_notify)}` : "Situação atualizada.");
    loadList();
  }

  const REFUND_STATUS = { processing: "Sem resposta ainda", approved: "Estornado", failed: "Recusado" };

  function refundHistory(o) {
    const { history } = o.refund;
    if (!history.length) return null;
    return el(
      "div",
      { class: "ax-refund-history" },
      el("h4", {}, "Estornos deste pedido"),
      table(
        ["Valor", "Situação", "Motivo"],
        history.map((r) => [money(r.amount), REFUND_STATUS[r.status] || r.status, r.error || r.reason]),
        ""
      )
    );
  }

  function pendingRefundNote(pending) {
    if (!pending) return null;
    const value = money(pending.amount);
    return el("p", { class: "ax-note" }, pending.can_close
      ? `O estorno de ${value} ficou sem resposta, e o sistema não consegue terminar sozinho. Entre no Mercado Pago, veja se o dinheiro voltou para o cliente e informe aqui.`
      : `O estorno de ${value} ainda está sem resposta do Mercado Pago. O sistema confere sozinho a cada poucos minutos, sem devolver duas vezes.`);
  }

  function refundButtons(o) {
    const { pending, can_refund: canRefund } = o.refund;
    if (pending?.can_close) {
      return [
        button("O dinheiro já voltou para o cliente", () => showInDialog(closeRefundView(o, true))),
        button("O dinheiro não voltou", () => showInDialog(closeRefundView(o, false))),
      ];
    }
    return canRefund ? button(pending ? "Tentar o estorno de novo" : "Fazer estorno", () => showInDialog(refundView(o))) : null;
  }

  const codeInput = () => el("input", {
    class: "admin-input", id: "refund-code", required: true, autocomplete: "one-time-code", inputmode: "numeric", minlength: "6", maxlength: "32",
  });

  /** Encerra o estorno parado com o que a pessoa conferiu no Mercado Pago. */
  function closeRefundView(o, returned) {
    const value = money(o.refund.pending.amount);
    const code = codeInput();
    const outside = el("input", { type: "checkbox", id: "refund-outside" });
    const submit = el("button", { type: "submit", class: "admin-btn admin-btn-danger" }, returned ? "Registrar como estornado" : "Registrar que não voltou");
    const close = async (e) => {
      e.preventDefault();
      const question = returned
        ? `Você conferiu que ${value} já voltaram para o cliente? O estorno fica registrado como feito. Não é possível desfazer.`
        : `Você conferiu que ${value} não voltaram para o cliente? O pedido fica livre para um novo estorno. Se o dinheiro já voltou, o cliente recebe duas vezes.`;
      if (!(await A.ui.ask(question))) return;
      const done = await run(submit, "order-dialog-feedback", () =>
        send(`${API}/order-refunds/${encodeURIComponent(o.order_number)}/close`, "POST", { code: code.value.trim(), returned, outside: outside.checked })
      );
      if (!done) return;
      await openOrder(o.order_number);
      say("order-dialog-feedback",
        done.confirmed_by_mercadopago ? "O Mercado Pago confirmou que o dinheiro voltou. Estorno registrado."
          : done.returned ? "Estorno registrado." : "Registrado. Você já pode fazer um novo estorno.");
      loadList();
    };
    return [
      el("h2", { class: "admin-card-title", id: "order-dialog-title" }, returned ? "O dinheiro já voltou" : "O dinheiro não voltou"),
      el("p", { class: "admin-card-sub" }, "Confira no Mercado Pago antes de confirmar."),
      line("Pedido", o.order_number),
      line("Cliente", o.customer_name),
      line("Valor do estorno", value),
      el(
        "form",
        { class: "ax-form ax-order-group", onsubmit: close },
        returned ? el("label", { class: "ax-check", for: "refund-outside" }, outside, " O dinheiro voltou por outro meio, fora do Mercado Pago") : null,
        el("label", { for: "refund-code" }, "Código do autenticador (2FA)", code),
        el("div", { id: "order-dialog-feedback", class: "ax-feedback" }),
        el("div", { class: "ax-actions" }, submit, button("Voltar ao pedido", () => openOrder(o.order_number)))
      ),
    ];
  }

  /** Tela propria do estorno: valor, motivo e, por ultimo, o codigo 2FA. */
  function refundView(o) {
    const pending = o.refund.pending;
    const available = pending ? pending.amount : o.refund.available_amount;
    const amount = el("input", {
      class: "admin-input", id: "refund-amount", inputmode: "decimal", autocomplete: "off",
      placeholder: `Vazio estorna tudo: ${money(available)}`,
    });
    if (pending) {
      // Com um estorno sem resposta, so o mesmo valor pode ser repetido
      amount.value = pending.amount.toFixed(2).replace(".", ",");
      amount.readOnly = true;
    }
    const reason = el("input", { class: "admin-input", id: "refund-reason", required: true, minlength: "5", maxlength: "300" });
    const code = codeInput();
    const submit = el("button", { type: "submit", class: "admin-btn admin-btn-danger" }, "Estornar dinheiro");
    const refund = async (e) => {
      e.preventDefault();
      const typed = amount.value.trim();
      // "1.234,50" e "1234.50" valem o mesmo
      const value = typed.includes(",") ? typed.replace(/\./g, "").replace(",", ".") : typed;
      if (!(await A.ui.ask(`${value ? money(value) : money(available)} voltam para o cliente. Não é possível desfazer.`))) return;
      const done = await run(submit, "order-dialog-feedback", () =>
        send(`${API}/order-refunds/${encodeURIComponent(o.order_number)}`, "POST", {
          code: code.value.trim(), reason: reason.value.trim(), ...(value ? { amount: value } : {}),
          ...(pending ? { repeat_id: pending.id } : {}),
        })
      );
      if (!done) return;
      await openOrder(o.order_number);
      say("order-dialog-feedback", "Estorno feito.");
      loadList();
    };
    return [
      el("h2", { class: "admin-card-title", id: "order-dialog-title" }, `Estorno do pedido ${o.order_number}`),
      el("p", { class: "admin-card-sub" }, "O dinheiro volta ao cliente pelo Mercado Pago. O estorno total também cancela o pedido."),
      line("Cliente", o.customer_name),
      line(pending ? "Estorno sem resposta" : "Disponível para estornar", money(available)),
      el(
        "form",
        { class: "ax-form ax-order-group", onsubmit: refund },
        el("label", { for: "refund-amount" }, "Valor", amount),
        el("label", { for: "refund-reason" }, "Motivo", reason),
        el("label", { for: "refund-code" }, "Código do autenticador (2FA)", code),
        el("div", { id: "order-dialog-feedback", class: "ax-feedback" }),
        el("div", { class: "ax-actions" }, submit, button("Voltar ao pedido", () => openOrder(o.order_number)))
      ),
    ];
  }

  async function loadPicking() {
    await run(null, "orders-feedback", async () => {
      const data = await A.adminApi(`${API}/orders-picking-list`);
      fill(
        "picking-list",
        el("p", { class: "ax-sub" }, `Gerada em ${data.generated_at}`),
        el("h3", {}, "Total por produto"),
        table(
          ["Produto", "Código", "Quantidade"],
          data.products.map((p) => [p.name, p.sku, String(p.quantity)]),
          "Nada para separar agora."
        ),
        data.orders.map((o) =>
          el(
            "article",
            { class: "ax-pick" },
            el("strong", {}, `${o.order_number} · ${o.customer_name || "Cliente"} · ${o.is_pickup ? "Retirada" : "Entrega"}`),
            el("ul", {}, o.items.map((i) => el("li", {}, `${i.quantity}x ${i.name} (${i.sku})`)))
          )
        )
      );
    });
  }

  /** Quem falta buscar. O botao da linha abre a mesma conferencia do codigo digitado. */
  async function loadPickups() {
    await run(null, "orders-feedback", async () => {
      const { items } = await A.adminApi(`${API}/pickups`);
      fill(
        "pickup-list",
        table(
          ["Código", "Cliente", "Produtos", "Total", "Retirar até", ""],
          items.map((p) => [
            el("div", {}, el("strong", {}, p.code), el("small", { class: "ax-sub" }, p.kind)),
            p.customer_name || "—",
            p.items.join(", "),
            el("div", {}, money(p.total_amount), el("small", { class: "ax-sub" }, p.to_charge ? "Falta pagar" : "Já pago")),
            p.until || "—",
            button("Atender", (e) => showPickup(p.code, e.currentTarget)),
          ]),
          "Ninguém para retirar agora."
        )
      );
    });
  }

  function handOverForm(r) {
    const planned = (r.planned_payment || "").toLowerCase();
    const how = el(
      "select",
      { class: "admin-input", required: true },
      el("option", { value: "" }, "Escolha"),
      r.payments.map((p) => el("option", { value: p.value }, p.label))
    );
    how.value = r.payments.find((p) => p.label.toLowerCase() === planned)?.value || "";
    const form = el(
      "form",
      { class: "ax-form is-inline" },
      el("label", {}, "Como o cliente pagou?", how),
      el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, "Pago e retirado")
    );
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const done = await run(e.submitter, "orders-feedback", () =>
        send(`${API}/reservations/${encodeURIComponent(r.code)}/hand-over`, "POST", { payment_method: how.value })
      );
      if (!done) return;
      fill("pickup-result", el("div", { class: "ax-verdict is-ok" }, done.message));
      document.getElementById("pickup-form").reset();
      // A Central tambem mostra as reservas
      await Promise.all([loadPickups(), A.modules.operations?.loadOperationsPanel()]);
    });
    return form;
  }

  const checkPickup = (e) => {
    e.preventDefault();
    return showPickup(document.getElementById("pickup-number").value.trim().replace(/^#/, ""), e.submitter);
  };

  async function showPickup(number, btn = null) {
    await run(btn, "orders-feedback", async () => {
      const data = await A.adminApi(orderUrl(number, "/pickup-check"));
      const o = data.order;
      const r = data.reservation;
      fill(
        "pickup-result",
        el("div", { class: `ax-verdict is-${data.verdict}` }, data.message),
        line("Código", number.toUpperCase()),
        line("Cliente", o.customer_name),
        line("Total", money(o.total_amount)),
        r?.pickup_until ? line("Retirar até", r.pickup_until) : null,
        el("ul", {}, o.items.map((i) => el("li", {}, `${i.quantity}x ${i.name}`))),
        r?.can_hand_over ? handOverForm(r) : null,
        r ? null : button("Abrir pedido", () => openOrder(o.order_number), "primary")
      );
      document.getElementById("pickup-result").scrollIntoView({ block: "nearest" });
    });
  }

  async function loadReport(e) {
    e?.preventDefault();
    const start = document.getElementById("report-start");
    const end = document.getElementById("report-end");
    if (!end.value) {
      const today = new Date();
      end.value = isoDate(today);
      today.setDate(today.getDate() - 29);
      start.value = isoDate(today);
    }
    await run(null, "orders-feedback", async () => {
      const r = await A.adminApi(`${API}/orders-report?start=${start.value}&end=${end.value}`);
      const rows = (list) => list.map((i) => [i.label, String(i.quantity), money(i.total)]);
      fill(
        "report-result",
        el(
          "div",
          { class: "ax-stats" },
          [
            ["Vendido", money(r.revenue), "Tudo que foi pago nos pedidos feitos no período, antes dos estornos."],
            ["Estornado", money(r.refunded), "Quanto desses pedidos já voltou para o cliente."],
            ["Líquido", money(r.net_revenue), "O vendido menos o estornado."],
            ["Falta estornar", money(r.refund_due), "Pedidos cancelados com dinheiro ainda na loja. Continua no líquido até o estorno."],
            ["Pedidos", String(r.orders), "Pedidos do vendido, contando os estornados."],
            ["Valor médio", money(r.average_ticket), "O vendido dividido pelos pedidos."],
            ["A receber na retirada", money(r.to_receive_on_pickup), "O cliente paga ao buscar. Ainda não entra no vendido."],
          ].map(([label, value, hint]) =>
            el("div", {}, el("span", {}, label), el("strong", {}, value), el("small", { class: "ax-sub" }, hint))
          )
        ),
        el("p", { class: "ax-sub" }, "As listas abaixo mostram o vendido, antes dos estornos."),
        el("h3", {}, "Por dia"),
        table(["Dia", "Pedidos", "Total"], rows(r.by_day), "Nenhuma venda no período."),
        el("h3", {}, "Por produto"),
        table(["Produto", "Unidades", "Total"], rows(r.by_product), "Nenhuma venda no período."),
        el("h3", {}, "Por forma de pagamento"),
        table(["Forma", "Pedidos", "Total"], rows(r.by_payment_method), "Nenhuma venda no período.")
      );
    });
  }

  const ORIGINS = { real: ["approved", "Real"], sandbox: ["packing", "Sandbox"], simulacao: ["pickup", "Simulação"] };
  const PAYMENT_STATUS = {
    pending: ["packing", "Aguardando"],
    in_process: ["packing", "Em análise"],
    approved: ["approved", "Pago"],
    rejected: ["pickup", "Recusado"],
    cancelled: ["pickup", "Cancelado"],
    refunded: ["pickup", "Estornado"],
  };
  const PAYMENT_METHODS = { pix: "Pix", credit_card: "Cartão de crédito", debit_card: "Cartão de débito", master: "Mastercard", visa: "Visa", elo: "Elo", amex: "American Express", account_money: "Saldo Mercado Pago" };

  async function loadPayments() {
    await run(null, "orders-feedback", async () => {
      const { items } = await A.adminApi(`${API}/integrations/mercadopago/transactions?limit=100`);
      renderPayments(items);
    });
  }

  function renderPayments(items) {
    const pill = ([kind, label]) => el("span", { class: `status-pill ${kind}` }, label);
    fill("payments-list", table(
      ["Data", "Pedido", "Origem", "Valor", "Forma", "Situação"],
      items.map((tx) => [
        tx.created_at ? new Date(tx.created_at).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" }) : null,
        el(
          "span",
          { class: "ax-order-ref" },
          tx.external_reference,
          tx.provider_payment_id && tx.origin !== "simulacao"
            ? el("small", {}, `Mercado Pago: ${tx.provider_payment_id}`)
            : null
        ),
        pill(ORIGINS[tx.origin] || ORIGINS.sandbox),
        money(tx.amount),
        PAYMENT_METHODS[tx.payment_method] || "A escolher",
        pill(PAYMENT_STATUS[tx.status] || ["packing", tx.status]),
      ]),
      "Nenhum pagamento online ainda."
    ));
  }

  const loaders = { list: loadList, picking: loadPicking, pickup: loadPickups, report: loadReport, payments: loadPayments };
  let section = "list";

  function showSection(name) {
    section = name;
    document.querySelectorAll("[data-orders-section]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.ordersSection === name);
      btn.setAttribute("aria-pressed", String(btn.dataset.ordersSection === name));
    });
    document.querySelectorAll("[data-orders-panel]").forEach((panel) => {
      panel.hidden = panel.dataset.ordersPanel !== name;
    });
    return loaders[name]();
  }

  function openPickup(code) {
    section = "pickup";
    document.getElementById("tab-btn-orders").click();
    return showPickup(code);
  }

  A.modules.orders = {
    openPickup,
    init() {
      // Botao "Dar baixa" do WhatsApp da equipe
      const code = new URLSearchParams(window.location.search).get("retirada");
      if (code) {
        section = "pickup";
        showPickup(code);
      }
      // Atalho do Dashboard: escolhe a secao antes de a aba abrir
      document.getElementById("payments-open-btn")?.addEventListener("click", () => {
        section = "payments";
        document.getElementById("tab-btn-orders").click();
      });
      document.querySelectorAll("[data-orders-section]").forEach((btn) =>
        btn.addEventListener("click", () => showSection(btn.dataset.ordersSection))
      );
      document.getElementById("orders-filter-form").addEventListener("submit", (e) => {
        e.preventDefault();
        page = 1;
        loadList();
      });
      document.getElementById("orders-status-filter").addEventListener("change", () => {
        page = 1;
        loadList();
      });
      document.getElementById("pickup-form").addEventListener("submit", checkPickup);
      document.getElementById("report-form").addEventListener("submit", loadReport);
      document.getElementById("picking-print-btn").addEventListener("click", () => window.print());
      document.getElementById("order-dialog-close").addEventListener("click", () =>
        document.getElementById("order-dialog").close()
      );
    },
    ...onTab("orders", () => showSection(section)),
  };
})();
