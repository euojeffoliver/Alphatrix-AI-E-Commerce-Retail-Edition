/* Aba IA: uso e gasto. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.ui || !document.getElementById("ai-usage")) return;
  const { el, table, fill, run, send, onTab } = A.ui;
  const API = "/api/v1/admin/ai";
  const byId = (id) => document.getElementById(id);
  const number = (n) => Number(n || 0).toLocaleString("pt-BR");
  const cost = A.ui.reais;
  const seconds = (ms) => (ms > 0 && ms < 50) ? "menos de 0,1 s" : `${(ms / 1000).toLocaleString("pt-BR", { maximumFractionDigits: 1 })} s`;
  const AGENTS = {
    orchestrator: "Triagem", sales: "Vendas", product: "Produto", inventory: "Estoque", receiving_schedule: "Agendamento de recebimento",
    exchange: "Trocas", recruitment: "Vagas", communication: "Campanhas (antigo)", operation_info: "Informações da operação",
    catalog_manager: "Gestão de catálogo", pesquisa_web: "Pesquisa na internet", admin_assistant: "Assistente do painel", visao: "Leitura de fotos",
    texto_de_produto: "Texto de produto", imagens: "Imagens", audio: "Áudios", busca_documentos: "Leitura de PDFs", conferente: "Conferência das respostas", teste_conexao: "Teste de modelo", avaliacao: "Avaliação e melhorias", teste_de_ficha: "Teste de jeito de atender", teste_ao_vivo: "Conversa de teste", tom_de_voz: "Texto do tom de voz", outros: "Outros", human_handoff: "Chamada de atendente",
  };
  let prices = {};

  const priceInput = (model, kind, current) =>
    el("input", {
      class: "admin-input", type: "number", min: "0", max: "1000", step: "0.001", value: String(current ?? ""), required: true,
      "aria-label": `Preço de ${kind === "input" ? "entrada" : "saída"} de ${model}`,
      oninput: (e) => { prices[model] = { ...prices[model], [kind]: Number(e.target.value) }; },
    });

  const kpi = (label, big, note, share = null) =>
    el("article", { class: "sales-kpi-card" },
      el("span", { class: "sales-kpi-label" }, label), el("div", { class: "sales-kpi-value" }, big),
      share === null ? null : meter(share),
      el("div", { class: "sales-kpi-footer" }, el("span", { class: "delta-badge neutral" }, note)));

  function meter(share) {
    const bar = el("div", { class: "cat-bar-fill" });
    bar.style.width = `${Math.min(100, share * 100).toFixed(1)}%`;
    bar.style.background = "var(--ax-accent)";
    return el("div", { class: "cat-bar-track" }, bar);
  }

  /** Barras deitadas, da maior para a menor. */
  function ranking(rows, nameOf, emptyText) {
    const sorted = rows.filter((r) => r.calls).sort((a, b) => (b.cost_brl || 0) - (a.cost_brl || 0) || b.calls - a.calls);
    if (!sorted.length) return el("p", { class: "ax-empty" }, emptyText);
    const top = Math.max(...sorted.map((r) => r.cost_brl || 0)) || 1;
    return el("div", { class: "category-bars-list" }, sorted.map((r) =>
      el("div", { class: "cat-bar-row" },
        el("div", { class: "cat-bar-head" }, el("span", {}, nameOf(r)), el("span", {}, `${cost(r.cost_brl)}, ${number(r.calls)} ${r.calls === 1 ? "chamada" : "chamadas"}`)),
        meter((r.cost_brl || 0) / top))));
  }

  /** Uma coluna por dia. O valor aparece ao passar o mouse ou com o teclado. */
  function dailyChart(daily) {
    const box = el("div", {});
    const modes = { cost_brl: { label: "Gasto", show: cost }, calls: { label: "Chamadas", show: number } };
    const toggle = el("div", { class: "segmented-control compact" });
    const day = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString("pt-BR", { day: "2-digit", month: "2-digit" });
    const draw = (mode) => {
      const { show } = modes[mode];
      const top = Math.max(...daily.map((d) => d[mode]));
      toggle.replaceChildren(...Object.entries(modes).map(([key, m]) =>
        el("button", { type: "button", class: `seg-btn${key === mode ? " active" : ""}`, "aria-pressed": String(key === mode), onclick: () => draw(key) }, m.label)));
      box.replaceChildren(
        top ? el("p", { class: "ax-chart-top" }, `Maior dia: ${show(top)}`) : el("p", { class: "ax-empty" }, "Nenhum uso nos últimos 14 dias."),
        el("div", { class: "ax-uses", role: "list" }, daily.map((d) => {
          const bar = el("span", { class: "ax-use-bar" });
          bar.style.height = d[mode] ? `${Math.max(2, (d[mode] / top) * 100)}%` : "0";
          return el("div", { class: "ax-use", role: "listitem", tabindex: "0", "aria-label": `${day(d.date)}: ${show(d[mode])}` },
            el("span", { class: "ax-use-tip" }, el("strong", {}, show(d[mode])), day(d.date)),
            el("span", { class: "ax-use-plot" }, bar), el("span", { class: "ax-use-label" }, day(d.date)));
        })));
    };
    draw("cost_brl");
    return el("section", { class: "admin-card chart-card" },
      el("div", { class: "card-head-row" }, el("div", {}, el("h2", { class: "admin-card-title" }, "Uso por dia"), el("p", { class: "admin-card-sub" }, "Últimos 14 dias.")), toggle),
      box);
  }

  // Usados tambem na aba Acompanhamento
  A.aiUi = { AGENTS, kpi, seconds };

  function renderUsage(u) {
    const row = (r, name) => [name, number(r.calls), `${number(r.input_tokens)} / ${number(r.output_tokens)}`, seconds(r.latency_ms), cost(r.cost_brl)];
    const headers = ["Chamadas", "Tokens de entrada e saída", "Tempo médio", "Gasto estimado"];
    const limit = u.settings.monthly_limit_brl;
    const agentName = (r) => AGENTS[r.name] || r.name;
    fill(
      "ai-usage",
      el("section", { class: "sales-kpi-grid", "aria-label": "Resumo da IA" },
        kpi("Gasto neste mês", cost(u.month_brl), limit ? `Limite de aviso: ${cost(limit)}` : "Sem limite de aviso", limit ? u.month_brl / limit : null),
        kpi("Gasto hoje", cost(u.today_brl), `${number(u.calls)} chamadas no mês`),
        kpi("Custo por conversa", cost(u.average_conversation_brl), `${number(u.conversations)} conversas no mês`),
        kpi("Tempo de resposta", seconds(u.average_latency_ms), u.errors ? `${number(u.errors)} erros no mês` : "Nenhum erro no mês")),
      u.calls_without_price
        ? el("p", { class: "ax-note" }, `Chamadas fora da conta, por usarem um modelo sem preço cadastrado: ${number(u.calls_without_price)}. Cadastre em Preços e limite.`)
        : null,
      dailyChart(u.daily),
      el("div", { class: "ax-two" },
        el("section", { class: "admin-card" }, el("h2", { class: "admin-card-title" }, "Gasto por função"), el("p", { class: "admin-card-sub" }, "Neste mês."), ranking(u.by_agent, agentName, "Nenhum uso neste mês.")),
        el("section", { class: "admin-card" }, el("h2", { class: "admin-card-title" }, "Gasto por empresa"), el("p", { class: "admin-card-sub" }, "Neste mês."), ranking(u.by_provider, (r) => r.name, "Nenhum uso neste mês."))),
      el("details", { class: "ax-details ax-row admin-card" }, el("summary", {}, "Ver os números em tabela"),
        el("h3", {}, "Por função"), table(["Função", ...headers], u.by_agent.map((r) => row(r, agentName(r))), "Nenhum uso neste mês."),
        el("h3", {}, "Por modelo"), table(["Modelo", ...headers], u.by_model.map((r) => row(r, r.name)), "Nenhum uso neste mês."))
    );
    prices = structuredClone(u.settings.prices);
    u.by_model.forEach((m) => { prices[m.name] ??= { input: 0, output: 0 }; });
    fill(
      "ai-prices",
      table(
        ["Modelo", "Entrada (US$ por 1 milhão)", "Saída (US$ por 1 milhão)"],
        Object.entries(prices).map(([model, p]) => [model, priceInput(model, "input", p.input), priceInput(model, "output", p.output)]),
        ""
      )
    );
    byId("ai-usd-brl").value = u.settings.usd_brl;
    byId("ai-monthly-limit").value = limit;
  }

  async function saveSettings(e) {
    e.preventDefault();
    const next = await run(e.submitter, "ai-usage-feedback", () =>
      send(`${API}/usage-settings`, "PUT", {
        prices, usd_brl: Number(byId("ai-usd-brl").value), monthly_limit_brl: Number(byId("ai-monthly-limit").value),
      }), "Preços e limite salvos. Valem para as próximas chamadas.");
    if (next) renderUsage(next);
  }

  A.modules.ai = {
    init() {
      byId("ai-usage-form").addEventListener("submit", saveSettings);
    },
    ...onTab("ai", () =>
      run(null, "ai-usage-feedback", async () => {
        const data = await A.adminApi(API);
        renderUsage(data.usage);
        A.aiModels.render(data.models);
      })
    ),
  };
})();
