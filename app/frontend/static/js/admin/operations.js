/* Central de Solicitacoes: atendimentos, trocas, reservas, fornecedores e vagas, um assunto por aba. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.ui || !document.getElementById("handoffs-list")) return;
  const { el, button, fill, run, send } = A.ui;
  const FEEDBACK = "ops-feedback";
  const waiting = { handoffs: 0, exchanges: 0 };

  const PRIORITY = { low: "Pode esperar", normal: "Normal", medium: "Normal", high: "Prioridade alta", urgent: "Urgente" };
  // situacao: [texto, cor da etiqueta, ainda espera a equipe?]
  const EXCHANGE = {
    open: ["Nova", "pending", true], in_review: ["Em análise", "packing", true], approved: ["Aprovada", "approved", false],
    rejected: ["Recusada", "pickup", false], completed: ["Concluída", "approved", false], cancelled: ["Cancelada", "pickup", false],
  };
  const RESERVATION = {
    active: ["Esperando pagamento pelo site", "pending", true], converted: ["Pagamento em andamento", "packing", true],
    completed: ["Paga", "approved", false], expired: ["Venceu e voltou ao estoque", "pickup", false], cancelled: ["Cancelada", "pickup", false],
  };
  const DELIVERY = {
    scheduled: ["Agendada", "packing", true], rescheduled: ["Remarcada", "packing", true], in_transit: ["A caminho", "packing", true],
    delivered: ["Recebida", "approved", false], cancelled: ["Cancelada", "pickup", false],
  };
  const CANDIDATE = {
    talent_bank: ["Banco de talentos", "packing", true], forwarded_to_hr: ["Enviado ao RH", "packing", true],
    interviewing: ["Em entrevista", "packing", true], hired: ["Contratado", "approved", false], rejected: ["Não selecionado", "pickup", false],
  };
  const known = (map, status) => map[status] || [status || "Sem situação", "pickup", false];

  // Os pedidos guardam tudo em um texto so: "Pedido: 12 | Cliente: Ana | Obs: rasgou"
  const LABELS = new Set([
    "Pedido", "Cliente", "Telefone", "Pagamento", "Perícia presencial", "Horário combinado", "Prazo",
    "Empresa", "Entregador", "Quantidade", "Nota Fiscal", "Reagendamento", "Cancelado",
  ]);
  const TOLD = new Set(["Obs", "Última mensagem"]);
  const INTERNAL = new Set(["Sessão", "Rota", "Intenção"]);
  const PHOTO = /^Foto do produto (anexada.*)$/;

  /** Separa o texto guardado em linhas com nome e no que a pessoa escreveu. */
  function readNotes(text) {
    const lines = [];
    const message = [];
    for (const part of (text || "").split(" | ").map((x) => x.trim()).filter(Boolean)) {
      const photo = part.match(PHOTO);
      if (photo) {
        lines.push(["Foto do produto", photo[1]]);
        continue;
      }
      const [, label, value] = part.match(/^([^:]{2,30}):\s+([\s\S]+)$/) || [];
      // Dali em diante e a conversa crua, que ja abre no botao
      if (label === "Histórico recente") break;
      if (INTERNAL.has(label)) continue;
      if (TOLD.has(label)) message.push(value);
      else if (LABELS.has(label)) lines.push([label, value]);
      else message.push(part);
    }
    return { lines, message: message.join("\n") };
  }

  /** Um pedido: titulo, uma informacao por linha, a mensagem separada, a situacao e o que da para fazer. */
  const row = ({ title, lines = [], message, state: [label, color], actions = [] }) =>
    el("article", { class: "ax-request" },
      el("div", { class: "ax-request-main" }, el("h3", {}, title),
        lines.filter(([, value]) => value).map(([name, value]) => el("p", { class: "ax-request-line" }, el("strong", {}, `${name}: `), value)),
        message ? el("p", { class: "ax-request-message" }, message) : null),
      el("div", { class: "ax-request-side" }, el("span", { class: `status-pill ${color}` }, label), actions.filter(Boolean)));

  /** O que espera a equipe fica a vista; o resto vai para uma lista fechada. */
  function renderList(id, items, emptyText, doneLabel) {
    const open = items.filter((x) => x.state[2]);
    const done = items.filter((x) => !x.state[2]);
    fill(id,
      open.length ? open.map(row) : el("p", { class: "ax-empty" }, emptyText),
      done.length ? el("details", { class: "ax-details ax-row" }, el("summary", {}, `${doneLabel} (${done.length})`), done.map(row)) : null);
    return open.length;
  }

  function setCount(name, total) {
    const badge = document.getElementById(`ops-count-${name}`);
    badge.textContent = String(total);
    badge.hidden = !total;
    if (name in waiting) {
      waiting[name] = total;
      document.getElementById("tab-operations-count").textContent = String(waiting.handoffs + waiting.exchanges);
    }
  }

  async function loadHandoffs() {
    try {
      const { items } = await A.adminApi("/api/v1/admin/handoffs");
      setCount("handoffs", renderList("handoffs-list", (items || []).map((h) => {
        const pending = h.status !== "resolved";
        return {
          title: h.reason,
          lines: [["Atendimento", String(h.id)], ["Cliente", h.customer_name], ["Telefone", h.customer_phone], [pending ? "Com" : "Atendido por", h.assigned_to]],
          message: h.summary ? h.summary.split(" / ").join("\n") : readNotes(h.context_summary).message,
          state: pending ? [PRIORITY[h.priority] || "Pendente", ["high", "urgent"].includes(h.priority) ? "pending" : "packing", true] : ["Resolvido", "approved", false],
          actions: [button("Abrir conversa", (e) => A.openHandoff(e.currentTarget, h.id), pending ? "primary" : "ghost")],
        };
      }), "Ninguém esperando atendimento.", "Resolvidos"));
    } catch (err) {
      fill("handoffs-list", el("p", { class: "ax-empty" }, err.message));
    }
  }

  function deliveryActions(d) {
    const url = `/api/v1/admin/integrations/deliveries/${d.id}`;
    const act = (call, okText) => async (e) => {
      const ok = await run(e.currentTarget, FEEDBACK, call, okText);
      if (ok === undefined) return;
      await loadOperationsPanel();
      A.modules.integrations?.load();
    };
    const open = known(DELIVERY, d.status)[2];
    return [
      d.google_event_link
        ? el("a", { href: d.google_event_link, target: "_blank", rel: "noopener noreferrer", class: "admin-btn admin-btn-ghost" }, "Abrir no Google")
        : open && d.google_sync_status !== "synced"
          ? button("Enviar ao Google", act(() => send(`${url}/sync-google`, "POST"), "Enviada ao Google Agenda."))
          : null,
      open
        ? button("Cancelar", act(() => send(`${url}/cancel`, "POST", { reason: "Cancelado pelo painel administrativo" }), "Entrega cancelada."),
          "danger", "Esta entrega de fornecedor é cancelada.")
        : null,
    ];
  }

  async function loadOperationsPanel() {
    try {
      const data = await A.adminApi("/api/v1/admin/operations");
      setCount("exchanges", renderList("ops-exchanges-list", (data.exchanges || []).map((x) => {
        const notes = readNotes(x.notes);
        return {
          title: x.product_description, lines: [["Protocolo", x.protocol], ...notes.lines],
          message: notes.message || x.reason, state: known(EXCHANGE, x.status),
        };
      }), "Nenhuma troca esperando.", "Encerradas"));

      setCount("reservations", renderList("ops-reservations-list", (data.reservations || []).map((r) => ({
        title: `${r.quantity} × ${r.product_name}`,
        lines: [
          ["Reserva", r.reservation_code], ["Cliente", r.customer_name], ["Telefone", r.customer_phone],
          ["Pagamento", r.payment_method], ["Vale até", r.status === "active" && r.until],
        ],
        message: readNotes(r.notes).message,
        ...(r.status === "active" && r.fulfillment === "pickup"
          ? {
              state: ["Esperando retirada", "packing", true],
              actions: [button("Dar baixa", () => A.modules.orders.openPickup(r.reservation_code), "primary")],
            }
          : { state: known(RESERVATION, r.status) }),
      })), "Nenhuma reserva em aberto.", "Encerradas"));

      setCount("deliveries", renderList("ops-deliveries-list", (data.deliveries || []).map((d) => {
        const notes = readNotes(d.notes);
        return {
          title: `${d.date}, ${d.window}`, lines: [["Entrega", String(d.id)], ...notes.lines],
          message: notes.message, state: known(DELIVERY, d.status), actions: deliveryActions(d),
        };
      }), "Nenhuma entrega de fornecedor marcada.", "Recebidas e canceladas"));

      renderList("ops-candidates-list", (data.candidates || []).map((c) => ({
        title: c.full_name,
        lines: [["Vaga", c.position_applied], ["Telefone", c.phone], ["E-mail", c.email?.endsWith("@alphatrix.local") ? "" : c.email]],
        message: c.experience.split(" | ").join("\n"),
        state: known(CANDIDATE, c.status),
      })), "Nenhuma candidatura ainda.", "Encerradas");

      if (data.reservation_ttl_minutes) document.getElementById("ops-resv-ttl-badge").textContent = `${data.reservation_ttl_minutes} min`;
    } catch (err) {
      A.ui.say(FEEDBACK, err.message, false);
    }
  }

  const load = () => Promise.all([loadHandoffs(), loadOperationsPanel()]);

  A.modules.operations = {
    init: () => document.getElementById("ops-refresh-btn").addEventListener("click", (e) => run(e.currentTarget, FEEDBACK, load)),
    load,
    loadHandoffs,
    loadOperationsPanel,
  };
})();
