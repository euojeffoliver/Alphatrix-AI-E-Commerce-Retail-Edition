/* Calendario, reposicao, avaliacoes, cupons, frete por CEP, lembretes e saude do sistema. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.ui || !document.getElementById("calendar-grid")) return;
  const { el, button, table, fill, run, send, onTab, isoDate } = A.ui;
  const API = "/api/v1/admin/store";
  const money = A.formatBRL;
  const byId = (id) => document.getElementById(id);
  const value = (id) => byId(id).value.trim();

  // Calendario
  let weekDay = new Date();
  let moving = null;

  async function loadCalendar() {
    await run(null, "calendar-feedback", async () => {
      const week = await A.adminApi(`${API}/calendar?day=${isoDate(weekDay)}`);
      const now = new Date();
      const label = (iso, options) => new Date(`${iso}T12:00:00`).toLocaleDateString("pt-BR", options);
      byId("calendar-title").textContent =
        `${label(week.days[0].date, { day: "2-digit", month: "long" })} a ${label(week.days[6].date, { day: "2-digit", month: "long", year: "numeric" })}`;
      fill(
        "calendar-grid",
        week.days.map((day) =>
          el(
            "section",
            { class: `ax-day${day.date === isoDate(now) ? " is-today" : ""}` },
            el("h3", {}, label(day.date, { weekday: "short", day: "2-digit" })),
            week.hours.map((hour) => {
              // Um horario ocupa 2 horas e pode ter sido marcado fora da grade, como 09:00 as 11:00
              const slotEnd = `${String(Number(hour.slice(0, 2)) + 2).padStart(2, "0")}:00`;
              const event = day.events.find((ev) => ev.start < slotEnd && ev.end > hour);
              const start = `${day.date}T${hour}:00`;
              if (event) return calendarEvent(event);
              if (new Date(start) < now) return el("div", { class: "ax-slot is-past" }, hour);
              return el(
                "button",
                { type: "button", class: "ax-slot", onclick: () => pickSlot(start) },
                hour, el("small", {}, moving ? "Mover para cá" : "Livre")
              );
            })
          )
        )
      );
    });
  }

  function calendarEvent(event) {
    const blocked = event.kind === "block";
    return el(
      "button",
      {
        type: "button",
        class: `ax-slot ${blocked ? "is-block" : "is-booked"}`,
        onclick: () => showEvent(event),
      },
      `${event.start} às ${event.end}`,
      el("small", {}, blocked ? event.notes || "Bloqueado" : event.notes || "Recebimento")
    );
  }

  async function pickSlot(start) {
    if (moving) {
      const id = moving;
      moving = null;
      await run(null, "calendar-feedback", () => send(`${API}/calendar/${id}`, "PATCH", { start }), "Recebimento reagendado.");
      return loadCalendar();
    }
    byId("calendar-start").value = start;
    byId("calendar-form-title").textContent = `Novo em ${new Date(start).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" })}`;
    byId("calendar-dialog").showModal();
    return undefined;
  }

  function showEvent(event) {
    const blocked = event.kind === "block";
    const remove = async (e) => {
      const path = blocked ? `/calendar/blocks/${event.id}` : `/calendar/${event.id}`;
      const btn = e.currentTarget;
      await run(btn, "calendar-feedback", () => send(`${API}${path}`, "DELETE"), blocked ? "Horário liberado." : "Recebimento cancelado.");
      fill("calendar-detail");
      loadCalendar();
    };
    fill(
      "calendar-detail",
      el("strong", {}, `${event.start} às ${event.end}`),
      el("p", {}, event.notes || (blocked ? "Horário bloqueado." : "Recebimento agendado.")),
      event.status === "delivered"
        ? el("p", { class: "ax-sub" }, "Já recebido.")
        : el(
            "div",
            { class: "ax-actions" },
            blocked ? null : button("Reagendar", () => {
              moving = event.id;
              A.ui.say("calendar-feedback", "Escolha o novo horário livre no calendário.");
              loadCalendar().then(() => A.ui.say("calendar-feedback", "Escolha o novo horário livre no calendário."));
            }),
            button(blocked ? "Liberar horário" : "Cancelar recebimento", remove, "danger",
              blocked ? "Este horário volta a ficar livre." : "Este recebimento é cancelado e o horário fica livre.")
          )
    );
    byId("calendar-detail").scrollIntoView({ block: "nearest" });
  }

  async function saveCalendar(e) {
    e.preventDefault();
    const start = byId("calendar-start").value;
    const block = value("calendar-kind") === "block";
    const done = await run(e.submitter, "calendar-form-feedback", () =>
      block
        ? send(`${API}/calendar/blocks`, "POST", { start, reason: value("calendar-notes") || null })
        : send(`${API}/calendar`, "POST", {
            start,
            company_name: value("calendar-company"),
            driver_name: value("calendar-driver") || null,
            item_quantity: value("calendar-quantity") || null,
            notes: value("calendar-notes") || null,
          })
    );
    if (!done) return;
    byId("calendar-dialog").close();
    byId("calendar-form").reset();
    syncCalendarKind();
    loadCalendar();
  }

  function syncCalendarKind() {
    const block = value("calendar-kind") === "block";
    byId("calendar-booking-fields").hidden = block;
    byId("calendar-company").required = !block;
  }

  const moveWeek = (days) => {
    weekDay = days ? new Date(weekDay.getFullYear(), weekDay.getMonth(), weekDay.getDate() + days) : new Date();
    loadCalendar();
  };

  // Reposicao e avaliacoes
  async function loadRestock() {
    await run(null, "restock-feedback", async () => {
      const data = await A.adminApi(`${API}/restock`);
      fill(
        "restock-list",
        table(
          ["Produto", "Disponível", `Vendido em ${data.window_days} dias`, "Dura", "Comprar", "Cliente repõe a cada"],
          data.items.map((i) => [
            el("div", {}, i.name, el("small", { class: "ax-sub" }, i.sku)),
            el("span", { class: i.is_low ? "status-pill ax-order-cancelled" : "" }, `${i.available} (mínimo ${i.minimum})`),
            String(i.sold),
            i.days_left === null ? "Sem venda" : `${i.days_left} dias`,
            i.suggested ? el("strong", {}, String(i.suggested)) : "Não precisa",
            el(
              "label",
              { class: "ax-inline" },
              el("input", {
                class: "admin-input", type: "number", min: "3", max: "365", value: i.repurchase_days ? String(i.repurchase_days) : "",
                "aria-label": `Dias até o cliente repor ${i.name}`,
                onchange: (e) =>
                  run(e.currentTarget, "restock-feedback", () =>
                    send(`${API}/restock/${i.product_id}/repurchase`, "PUT", { days: e.target.value ? Number(e.target.value) : null }), "Prazo salvo."),
              }),
              " dias"
            ),
          ]),
          "Nenhum produto ativo."
        )
      );
    });
    await loadReviews();
  }

  async function loadReviews() {
    await run(null, "reviews-feedback", async () => {
      const status = value("reviews-filter");
      const items = await A.adminApi(`${API}/reviews?status=${status}`);
      const decide = (id, next) => async (e) => {
        await run(e.currentTarget, "reviews-feedback", () => send(`${API}/reviews/${id}`, "PATCH", { status: next }));
        loadReviews();
      };
      fill(
        "reviews-list",
        table(
          ["Produto", "Cliente", "Nota", "Comentário", ""],
          items.map((r) => [
            r.product, r.customer, `${r.rating} de 5`, r.comment || "Sem comentário",
            el(
              "div",
              { class: "ax-actions" },
              status === "approved" ? null : button("Publicar", decide(r.id, "approved"), "primary"),
              status === "rejected" ? null : button("Não publicar", decide(r.id, "rejected"))
            ),
          ]),
          "Nenhuma avaliação aqui."
        )
      );
    });
  }

  // Cupons, frete e lembretes
  const decimal = (id) => value(id).replace(",", ".");

  async function loadCoupons() {
    const items = await A.adminApi(`${API}/coupons`);
    fill(
      "coupons-list",
      table(
        ["Código", "Desconto", "Compra mínima", "Usos", "Por cliente", "Validade", ""],
        items.map((c) => [
          c.code,
          c.kind === "percent" ? `${c.value}%` : money(c.value),
          c.min_subtotal ? money(c.min_subtotal) : "Sem mínimo",
          `${c.uses}${c.max_uses ? ` de ${c.max_uses}` : ""}`,
          c.max_uses_per_customer || "Sem limite",
          c.expires_at ? new Date(c.expires_at).toLocaleDateString("pt-BR") : "Sem prazo",
          button(c.is_active ? "Desligar" : "Ligar", async (e) => {
            await run(e.currentTarget, "coupon-feedback", () => send(`${API}/coupons/${c.id}`, "PATCH", { is_active: !c.is_active }));
            loadCoupons();
          }, c.is_active ? "ghost" : "primary", c.is_active ? `O cupom ${c.code} deixa de valer para os clientes.` : `O cupom ${c.code} volta a valer para os clientes.`),
        ]),
        "Nenhum cupom criado."
      )
    );
  }

  async function loadZones() {
    const items = await A.adminApi(`${API}/shipping-zones`);
    fill(
      "zones-list",
      table(
        ["Região", "CEP", "Frete", "Grátis a partir de", ""],
        items.map((z) => [
          z.name, `${z.cep_start} a ${z.cep_end}`, money(z.fee), z.free_above ? money(z.free_above) : "Nunca",
          button("Excluir", async (e) => {
            await run(e.currentTarget, "zone-feedback", () => send(`${API}/shipping-zones/${z.id}`, "DELETE"));
            loadZones();
          }, "danger", `A faixa ${z.name} é excluída.${items.length === 1 ? " Sem nenhuma faixa, volta o frete único da loja." : ""}`),
        ]),
        "Nenhuma faixa. A loja usa o frete único."
      )
    );
  }

  const ORDER_NOTICES = ["shipped", "delivered"];
  const REMINDER_FIELDS = ["payment_reminder", "abandoned_cart", "repurchase", "low_stock_alert"];

  async function loadSalesRules() {
    await run(null, "coupon-feedback", loadCoupons);
    await run(null, "zone-feedback", loadZones);
    await run(null, "pickup-deadline-feedback", async () => {
      const data = await A.adminApi(`${API}/pickup-deadline`);
      byId("pickup-deadline-days").value = data.days;
      byId("pickup-max-open").value = data.max_open;
    });
    await run(null, "human-pause-feedback", async () => {
      byId("human-pause-hours").value = (await A.adminApi(`${API}/human-pause`)).hours;
    });
    await run(null, "order-notices-feedback", async () => {
      const data = await A.adminApi(`${API}/order-notices`);
      ORDER_NOTICES.forEach((name) => { byId(`order-notice-${name}`).checked = data[name]; });
    });
    await run(null, "reminders-feedback", async () => {
      const data = await A.adminApi(`${API}/reminders`);
      REMINDER_FIELDS.forEach((name) => { byId(`reminder-${name}`).checked = data[name]; });
      byId("reminder-hours").value = data.abandoned_cart_hours;
    });
  }

  async function saveCoupon(e) {
    e.preventDefault();
    const form = e.currentTarget;
    const done = await run(e.submitter, "coupon-feedback", () =>
      send(`${API}/coupons`, "POST", {
        code: value("coupon-code"),
        kind: value("coupon-kind"),
        value: decimal("coupon-value"),
        min_subtotal: decimal("coupon-min") || "0",
        max_uses: value("coupon-uses") ? Number(value("coupon-uses")) : null,
        max_uses_per_customer: value("coupon-per-customer") ? Number(value("coupon-per-customer")) : null,
        expires_on: value("coupon-expires") || null,
      }), "Cupom criado.");
    if (done) {
      form.reset();
      loadCoupons();
    }
  }

  async function saveZone(e) {
    e.preventDefault();
    const form = e.currentTarget;
    const done = await run(e.submitter, "zone-feedback", () =>
      send(`${API}/shipping-zones`, "POST", {
        name: value("zone-name"), cep_start: value("zone-start"), cep_end: value("zone-end"),
        fee: decimal("zone-fee"), free_above: decimal("zone-free") || null,
      }), "Faixa criada.");
    if (done) {
      form.reset();
      loadZones();
    }
  }

  const savePickupDeadline = (e) => {
    e.preventDefault();
    return run(e.submitter, "pickup-deadline-feedback", () =>
      send(`${API}/pickup-deadline`, "PUT", {
        days: Number(value("pickup-deadline-days")),
        max_open: Number(value("pickup-max-open")),
      }),
      "Prazo e limite salvos. Valem para os próximos pedidos.");
  };

  const saveHumanPause = (e) => {
    e.preventDefault();
    return run(e.submitter, "human-pause-feedback", () =>
      send(`${API}/human-pause`, "PUT", { hours: Number(value("human-pause-hours")) }),
      "Tempo salvo.");
  };

  const saveOrderNotices = (e) => {
    e.preventDefault();
    return run(e.submitter, "order-notices-feedback", () =>
      send(`${API}/order-notices`, "PUT",
        Object.fromEntries(ORDER_NOTICES.map((name) => [name, byId(`order-notice-${name}`).checked]))
      ), "Mensagens salvas.");
  };

  const saveReminders = (e) => {
    e.preventDefault();
    return run(e.submitter, "reminders-feedback", () =>
      send(`${API}/reminders`, "PUT", {
        ...Object.fromEntries(REMINDER_FIELDS.map((name) => [name, byId(`reminder-${name}`).checked])),
        abandoned_cart_hours: Number(value("reminder-hours")),
      }), "Lembretes salvos.");
  };

  // Saude do sistema
  const messageState = (m) => {
    if (m.in_doubt) return "Pode ter saído. Confira com a pessoa antes de enviar de novo.";
    if (m.status === "logged_only") return "Não saiu: faltava WhatsApp conectado ou número cadastrado.";
    return m.status === "failed" ? "Não saiu" : "Vai tentar de novo";
  };

  async function loadHealth() {
    await run(null, "system-health-feedback", async () => {
      const h = await A.adminApi(`${API}/system-health`);
      const offsite = h.offsite;
      const line = h.message_line;
      const when = (iso) => new Date(iso).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" });
      fill(
        "system-health",
        el(
          "div",
          { class: "ax-stats" },
          el("div", {}, el("span", {}, "Último backup"), el("strong", {}, h.last_backup ? when(h.last_backup.created_at) : "Nenhum ainda")),
          el("div", {}, el("span", {}, "Backups guardados"), el("strong", {}, String(h.backups))),
          el("div", {}, el("span", {}, "Última cópia fora do servidor"), el("strong", {}, offsite.sent_at ? when(offsite.sent_at) : "Nenhuma ainda")),
          el("div", {}, el("span", {}, "Avisos na fila"), el("strong", {}, String(line.waiting))),
          el("div", {}, el("span", {}, "Esperando a loja abrir"), el("strong", {}, String(line.until_opening))),
          el("div", {}, el("span", {}, "Estornos sem resposta"), el("strong", {}, String(h.refunds_without_answer)))
        ),
        offsite.message ? el("p", { class: "ax-note" }, offsite.message) : null,
        line.waiting ? el("p", { class: "ax-note" }, `Os avisos do WhatsApp saem um por vez, com intervalo. O último da fila deve sair em cerca de ${line.minutes} min.`) : null,
        el("h3", {}, "Mensagens que não saíram"),
        table(
          ["Quando", "Tipo", "Referência", "Situação"],
          h.failed_messages.map((m) => [when(m.created_at), m.event_type, m.reference, messageState(m)]),
          "Nenhuma mensagem parada."
        )
      );
    });
  }

  A.modules.calendar = {
    init() {
      byId("calendar-prev").addEventListener("click", () => moveWeek(-7));
      byId("calendar-next").addEventListener("click", () => moveWeek(7));
      byId("calendar-today").addEventListener("click", () => moveWeek(0));
      byId("calendar-kind").addEventListener("change", syncCalendarKind);
      byId("calendar-form").addEventListener("submit", saveCalendar);
      byId("calendar-cancel").addEventListener("click", () => byId("calendar-dialog").close());
    },
    ...onTab("calendar", loadCalendar),
  };
  A.modules.restock = {
    init: () => byId("reviews-filter").addEventListener("change", loadReviews),
    ...onTab("restock", loadRestock),
  };
  A.modules.salesRules = {
    init() {
      byId("coupon-form").addEventListener("submit", saveCoupon);
      byId("zone-form").addEventListener("submit", saveZone);
      byId("pickup-deadline-form").addEventListener("submit", savePickupDeadline);
      byId("human-pause-form").addEventListener("submit", saveHumanPause);
      byId("order-notices-form").addEventListener("submit", saveOrderNotices);
      byId("reminders-form").addEventListener("submit", saveReminders);
    },
    ...onTab("sales-rules", loadSalesRules),
  };
  // So abre depois do 2FA de Seguranca e sistema
  document.addEventListener("admin:security-open", loadHealth);
})();
