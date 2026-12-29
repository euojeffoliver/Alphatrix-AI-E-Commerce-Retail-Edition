/* Aba IA, Acompanhamento: numeros de qualidade e o passo a passo de cada mensagem. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.aiUi || !A.aiModels || !document.getElementById("ai-quality")) return;
  const { el, button, table, fill, run, send, onTab, channelName } = A.ui;
  const { AGENTS, kpi, seconds } = A.aiUi;
  const API = "/api/v1/admin/ai/quality";
  const FEEDBACK = "ai-quality-feedback";
  const byId = (id) => document.getElementById(id);
  const count = (n, one, many) => `${Number(n).toLocaleString("pt-BR")} ${n === 1 ? one : many}`;
  const PERIODS = { 1: "24 horas", 7: "7 dias", 30: "30 dias" };
  const OUTCOMES = {
    answered: ["Respondida", "delivered"], human: ["Foi para uma pessoa", "ax-order-confirmed"],
    refused: ["Pedido suspeito, recusado", "pending"], error: ["Erro da IA", "ax-order-cancelled"],
  };
  const CHECKS = {
    approved: "Aprovou a resposta", kept: "Ficou em dúvida e manteve a resposta", fixed: "Tirou ou trocou uma informação sem origem",
    rewritten: "Refez a resposta, que ignorava o cliente", blocked: "Barrou a resposta: faltava a informação",
  };
  const TOOLS = {
    search_products: "Procurou produtos", get_product_details: "Abriu um produto", check_inventory: "Conferiu o estoque", get_cart: "Olhou o carrinho",
    add_to_cart: "Colocou no carrinho", create_reservation: "Fez uma reserva", change_reservation: "Trocou a forma de receber", check_reservation: "Consultou uma reserva", recommend_products: "Sugeriu produtos",
    search_knowledge_base: "Consultou os documentos", search_stock_list: "Consultou a lista de estoque", create_human_handoff: "Chamou um atendente", check_delivery_schedule: "Consultou a agenda de recebimento",
    schedule_delivery: "Agendou um recebimento", reschedule_delivery: "Remarcou um recebimento", verify_exchange_order: "Conferiu o pedido da troca",
    register_exchange_request: "Registrou uma troca", register_candidate: "Registrou um candidato", abrir_jeito_de_atender: "Abriu um jeito de atender",
    create_product: "Criou um produto", update_product: "Mudou um produto", update_price: "Mudou um preço", generate_product_image: "Criou uma imagem",
    generate_description: "Escreveu uma descrição", list_products: "Listou produtos", search_inventory: "Procurou no estoque", update_inventory: "Mudou o estoque",
    submit_for_approval: "Enviou para aprovação", publish_product: "Publicou um produto", remove_from_catalog: "Tirou do catálogo", update_banner: "Mudou um banner",
  };
  let days = "7";
  let onlyProblems = false;

  const agentName = (name) => AGENTS[name] || name;
  const pill = ([text, kind]) => el("span", { class: `status-pill ${kind}` }, text);

  function choices(options, current, choose, label) {
    return el("div", { class: "segmented-control compact", role: "group", "aria-label": label }, options.map(([value, text]) =>
      el("button", { type: "button", class: `seg-btn${value === current ? " active" : ""}`, "aria-pressed": String(value === current), onclick: () => { choose(value); load(); } }, text)));
  }

  /** O que cada etapa foi, em uma frase. Modelo e ferramenta aparecem recuados: aconteceram dentro da etapa de cima. */
  function stepLine(step) {
    const inside = step.kind === "model" || step.kind === "tool";
    const text = {
      agent: () => (step.name === "orchestrator" ? "Triagem: escolhe quem atende" : `Agente: ${agentName(step.name)}`),
      model: () => `Modelo de IA: ${step.name}`,
      tool: () => TOOLS[step.name] || step.name,
      review: () => "Conferente: leu a resposta",
      check: () => `Resultado do conferente: ${CHECKS[step.name] || step.name}`,
    }[step.kind]?.() || step.name;
    return el("li", { class: `ax-step${inside ? " is-inside" : ""}${step.error ? " is-error" : ""}` },
      el("span", {}, text, step.error ? el("span", { class: "ax-sub" }, `Não deu certo (${step.error})`) : null),
      step.kind === "check" ? null : el("span", { class: "ax-step-time" }, seconds(step.ms)));
  }

  function openSteps(m) {
    A.aiModels.openDialog("Passo a passo da mensagem", el("div", {},
      el("p", { class: "admin-card-sub" }, `${when(m)}, ${channelName(m.channel)}, conversa ${m.conversation}.`),
      el("p", {}, pill(OUTCOMES[m.outcome]), ` Tempo total: ${seconds(m.total_ms)}`),
      m.error_type ? el("p", { class: "ax-note" }, `Tipo do erro: ${m.error_type}.`) : null,
      m.steps.length ? el("ol", { class: "ax-steps" }, m.steps.map(stepLine)) : el("p", { class: "ax-empty" }, "A mensagem parou antes da primeira etapa."),
      el("p", { class: "ax-sub" }, "O tempo de um agente já inclui o modelo e as consultas que ele fez."),
      el("div", { class: "ax-actions" }, button("Fechar", () => byId("ai-dialog").close()))));
  }

  const when = (m) => new Date(m.created_at).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" });

  function render(q) {
    const { kept, fixed, rewritten, blocked } = q.checks;
    const changed = fixed + rewritten + blocked;
    fill("ai-quality",
      el("div", { class: "card-head-row" },
        el("p", { class: "ax-lead" }, "Como a IA está atendendo. O texto das conversas não é guardado aqui."),
        choices(Object.entries(PERIODS), days, (value) => { days = value; }, "Período")),
      el("section", { class: "sales-kpi-grid", "aria-label": "Qualidade do atendimento" },
        kpi("Mensagens", Number(q.messages).toLocaleString("pt-BR"), count(q.conversations, "conversa", "conversas")),
        kpi("Tempo de resposta", seconds(q.typical_ms), q.messages ? `As mais lentas: ${seconds(q.slowest_ms)}` : "Sem mensagens"),
        kpi("Foram para uma pessoa", count(q.to_human, "conversa", "conversas"), q.conversations ? `${Math.round((q.to_human / q.conversations) * 100)}% das conversas` : "Sem conversas"),
        kpi("Erros da IA", Number(q.errors).toLocaleString("pt-BR"), q.errors ? "Mensagens sem resposta da IA" : "Nenhum erro")),
      el("section", { class: "admin-card" },
        el("h2", { class: "admin-card-title" }, "O que o conferente fez"),
        el("p", { class: "admin-card-sub" }, changed ? `Mudou ${count(changed, "resposta", "respostas")} antes de chegar ao cliente.` : "Nenhuma resposta precisou mudar neste período."),
        [["Aprovadas", q.checks.approved], ["Com informação sem origem, retirada ou trocada", fixed], ["Refeitas por ignorar o cliente", rewritten],
          ["Barradas por falta de informação", blocked], ["Mantidas, com dúvida", kept], ["Pedidos suspeitos recusados", q.attacks]]
          .map(([label, value]) => el("div", { class: "ax-line" }, el("span", {}, label), el("strong", {}, Number(value).toLocaleString("pt-BR"))))),
      el("section", { class: "admin-card" },
        el("div", { class: "card-head-row" },
          el("div", {}, el("h2", { class: "admin-card-title" }, "Últimas mensagens"), el("p", { class: "admin-card-sub" }, "As 30 mais recentes do período.")),
          choices([[false, "Todas"], [true, "Com problema"]], onlyProblems, (value) => { onlyProblems = value; }, "Quais mensagens")),
        table(["Quando", "Canal", "Quem atendeu", "Como terminou", "Tempo", "Etapas"],
          q.recent.map((m) => [when(m), channelName(m.channel), agentName(m.agent), pill(OUTCOMES[m.outcome]), seconds(m.total_ms), button("Ver passos", () => openSteps(m))]),
          onlyProblems ? "Nenhuma mensagem com problema neste período." : "Nenhuma mensagem neste período.")));
  }

  function renderSettings(s) {
    byId("ai-quality-alerts").checked = s.alerts;
    byId("ai-quality-slow").value = s.slow_seconds;
    byId("ai-quality-keep").value = String(s.keep_days);
    byId("ai-quality-chats").value = String(s.keep_conversations_days);
  }

  const load = (settingsToo = false) => run(null, FEEDBACK, async () => {
    const data = await A.adminApi(`${API}?days=${days}&only_problems=${onlyProblems}`);
    render(data);
    if (settingsToo) renderSettings(data.settings);
  });

  async function save(e) {
    e.preventDefault();
    const saved = await run(e.submitter, FEEDBACK, () => send(`${API}/settings`, "PUT", {
      alerts: byId("ai-quality-alerts").checked, slow_seconds: Number(byId("ai-quality-slow").value), keep_days: Number(byId("ai-quality-keep").value),
      keep_conversations_days: Number(byId("ai-quality-chats").value),
    }), "Avisos e limpeza salvos.");
    if (saved) renderSettings(saved);
  }

  A.modules.aiQuality = {
    init() {
      byId("ai-quality-form").addEventListener("submit", save);
      byId("axt-ia-acompanhamento").addEventListener("click", () => load());
    },
    ...onTab("ai", () => load(true)),
  };
})();
