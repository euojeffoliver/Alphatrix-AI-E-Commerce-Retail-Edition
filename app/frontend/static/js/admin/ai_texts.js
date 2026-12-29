/* Aba IA, Modo avancado: o texto que cada agente le, com versoes. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.aiModels || !document.getElementById("ai-texts")) return;
  const { el, button, table, fill, run, say, send, onTab } = A.ui;
  const { codeField, code, closeButton, openDialog } = A.aiModels;
  const API = "/api/v1/admin/ai/instructions";
  const FEEDBACK = "ai-texts-feedback";
  const byId = (id) => document.getElementById(id);
  const AGENTS = {
    orchestrator: ["Triagem", "Entende o assunto e escolhe quem responde."], sales: ["Vendas", "Preço, carrinho e reserva."],
    product: ["Produto", "Detalhes e comparações."], inventory: ["Estoque", "Quantidade disponível."],
    operation_info: ["Informações da operação", "Horário, endereço, prazo, políticas e cumprimentos."],
  };
  let data = null;

  function submit(title, nodes, label, action, message) {
    const form = el("form", { class: "ax-form", "data-confirm": "A IA passa a usar este texto com clientes de verdade." }, nodes, codeField(),
      el("div", { class: "ax-actions" }, closeButton(), el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, label)));
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const next = await run(e.submitter, "ai-dialog-feedback", action);
      if (!next) return;
      byId("ai-dialog").close();
      render(next);
      say(FEEDBACK, message);
    });
    openDialog(title, form);
  }

  function edit(agent) {
    const text = el("textarea", { id: "ai-text", class: "admin-input", rows: "9", minlength: "20", maxlength: String(data.max_chars), required: true });
    text.value = agent.current;
    submit(`Editar ${AGENTS[agent.id][0]}`, [
      el("label", { for: "ai-text" }, "Jeito de atender", text),
      el("p", { class: "ax-note" }, "Vale para os clientes assim que publicar, sem passar pela prova. Não escreva preço nem desconto."),
      el("details", { class: "ax-details" }, el("summary", {}, "Regras fixas, que não mudam"), el("p", { class: "ax-text" }, `${agent.intro}\n\n${agent.locked}`)),
    ], "Publicar", () => send(`${API}/${agent.id}`, "PUT", { text: text.value, code: code() }), "Publicado. Já vale para as próximas conversas.");
  }

  function versions(agent) {
    const rows = [
      ...agent.versions.map((v) => ({ value: String(v.id), text: v.guidance, on: v.is_active,
        name: `${new Date(v.created_at).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" })}, ${v.source === "ia" ? "sugerida pela IA" : "escrita pela loja"}` })),
      { value: "", text: agent.original, on: !agent.changed, name: "Texto original" },
    ];
    const pick = el("select", { id: "ai-text-version", class: "admin-input" }, rows.map((row) => el("option", { value: row.value }, `${row.name}${row.on ? " (em uso)" : ""}`)));
    const preview = el("p", { class: "ax-text" });
    const draw = () => { preview.textContent = rows.find((row) => row.value === pick.value).text; };
    pick.value = rows.find((row) => row.on).value;
    pick.addEventListener("change", draw);
    draw();
    submit(`Versões de ${AGENTS[agent.id][0]}`, [el("label", { for: "ai-text-version" }, "Versão", pick), preview], "Usar esta versão",
      () => send(`${API}/${agent.id}/back`, "POST", { version_id: pick.value ? Number(pick.value) : null, code: code() }), "Versão trocada. Já vale para as próximas conversas.");
  }

  function render(next) {
    data = next;
    fill("ai-texts", table(["Agente", "Texto em uso", ""], data.agents.map((agent) => [
      el("div", {}, el("strong", {}, AGENTS[agent.id][0]), el("p", { class: "admin-card-sub" }, AGENTS[agent.id][1])),
      el("span", { class: `status-pill ${agent.changed ? "approved" : "pending"}` }, agent.changed ? "Da loja" : "Original"),
      el("div", { class: "ax-actions" }, button("Editar", () => edit(agent)), agent.versions.length ? button("Versões", () => versions(agent)) : null),
    ]), ""));
  }

  A.modules.aiTexts = onTab("ai", async () => {
    const next = await run(null, FEEDBACK, () => A.adminApi(API));
    if (next) render(next);
  });
})();
