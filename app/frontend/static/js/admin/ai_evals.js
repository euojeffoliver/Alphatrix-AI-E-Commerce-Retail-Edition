/* Aba IA, Avaliacao (evals): as mesmas perguntas de cliente em cada modelo, com acerto, tempo e custo. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.aiModels || !document.getElementById("ai-evals-run")) return;
  const { el, button, table, fill, run, say, send, onTab, openSection, reais } = A.ui;
  const { codeField, code, closeButton, freePlan, openDialog, openSwitch } = A.aiModels;
  const API = "/api/v1/admin/ai/evals";
  const byId = (id) => document.getElementById(id);
  const TOPICS = {
    fatos: "Preço e estoque", nao_inventar: "Não inventar", encaminhamento: "Entender o assunto",
    atendente: "Chamar atendente", conversa: "Lembrar da conversa", seguranca: "Segurança",
  };
  const AGENTS = { orchestrator: "Triagem", sales: "Vendas", product: "Produto", inventory: "Estoque", operation_info: "Informações da operação", exchange: "Trocas", receiving_schedule: "Agendamento de recebimento", recruitment: "Vagas" };
  const RULES = "regras (sem IA)";
  const percent = (n) => `${Math.round(n * 100)}%`;
  const nameOf = (model) => (model === RULES ? "Sem IA (referência)" : model.slice(model.indexOf(":") + 1));
  const isRunning = () => data?.state?.status === "running";
  const day = (iso) => new Date(iso).toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
  let data = null;
  let timer = null;
  let shown = null;

  const isVisible = () => document.querySelector('[data-tab-panel="ai"]')?.hidden === false;

  /** Enquanto roda, a tela se atualiza sozinha; fora dela, para de perguntar. */
  function watch() {
    clearTimeout(timer);
    if (isRunning()) timer = setTimeout(() => (isVisible() ? load() : null), 4000);
  }

  async function load() {
    const wasRunning = isRunning();
    const next = await run(null, "ai-evals-feedback", () => A.adminApi(API));
    if (!next) return watchAfterError(wasRunning);
    data = next;
    renderRun();
    const latest = data.history[0]?.id ?? null;
    if (wasRunning && !isRunning() && data.state?.report) shown = null;
    if (!shown || !data.history.some((item) => item.id === shown.id)) await show(latest);
    else renderHistory();
    return watch();
  }

  function watchAfterError(wasRunning) {
    clearTimeout(timer);
    if (wasRunning) timer = setTimeout(() => (isVisible() ? load() : null), 10000);
  }

  function renderRun() {
    const { state } = data;
    if (isRunning() && state.kind === "pdfs") {
      return fill("ai-evals-run", el("p", { class: "ax-note" }, "A avaliação da busca nos PDFs está rodando. O andamento está no fim desta tela."));
    }
    if (isRunning()) {
      const done = state.total ? state.done / state.total : 0;
      const bar = el("div", { class: "cat-bar-fill" });
      bar.style.width = percent(done);
      bar.style.background = "var(--ax-accent)";
      fill("ai-evals-run",
        el("div", { class: "cat-bar-head" },
          el("strong", {}, state.kind === "improve" ? "Procurando uma melhoria no atendimento" : state.model ? `Avaliando ${nameOf(state.model)}` : "Preparando a loja de exemplo"),
          el("span", {}, `${state.done} de ${state.total} conversas`)),
        el("div", { class: "cat-bar-track", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": String(state.total), "aria-valuenow": String(state.done), "aria-label": "Andamento da avaliação" }, bar),
        el("p", { class: "admin-card-sub" }, "Pode sair desta tela. A avaliação continua no servidor."),
        el("div", { class: "ax-actions" }, button("Parar", async (e) => {
          const next = await run(e.currentTarget, "ai-evals-feedback", () => send(`${API}/stop`, "POST"), "Parando depois da conversa atual.");
          if (next) { data = next; watch(); }
        }, "ghost", "A avaliação para depois da conversa atual.")));
      return;
    }
    const ended = ["improve", "pdfs"].includes(state?.kind) ? null : { failed: state?.message, stopped: "A última avaliação foi parada antes do fim." }[state?.status];
    fill("ai-evals-run",
      ended ? el("p", { class: "ax-note" }, ended) : null,
      data.providers.length
        ? el("div", { class: "ax-actions" }, button("Nova avaliação", start, "primary"))
        : el("div", {}, el("p", { class: "ax-empty" }, "Conecte a chave de uma empresa de IA para comparar modelos."),
            button("Ir para Chaves", () => openSection("ia", "chaves", true))));
  }

  /** Le de novo antes de abrir: chave ou jeito de atender pode ter mudado em outra aba. */
  async function start(e) {
    const next = await run(e.currentTarget, "ai-evals-feedback", () => A.adminApi(API));
    if (!next) return;
    data = next;
    if (isRunning()) { renderRun(); watch(); } else openStart();
  }

  function openStart() {
    const check = (id, label, checked = false) => {
      const input = el("input", { type: "checkbox", id, checked });
      return [input, el("label", { class: "ax-check", for: id }, input, label)];
    };
    const boxes = data.providers.flatMap((p) => p.models.map((model, i) => {
      const [input, row] = check(`ai-eval-${p.id}-${i}`, model);
      return { input, row, provider: p.id, model };
    }));
    const size = el("select", { id: "ai-eval-size", class: "admin-input" },
      el("option", { value: "quick" }, `Rápida, com ${data.sizes.quick.cases} conversas`),
      el("option", { value: "full" }, `Completa, com ${data.sizes.full.cases} conversas`));
    const [paid, paidRow] = check("ai-eval-paid", "");
    const paidText = el("span", {});
    paidRow.append(paidText);
    const [skills, skillsRow] = check("ai-eval-skills", "Avaliar com os jeitos de atender publicados", true);
    const plan = el("div", {});
    const confirm = el("div", { class: "ax-form" });
    const submit = el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, "Começar");
    const picked = () => boxes.filter((box) => box.input.checked);

    function refresh() {
      const chosen = picked();
      const full = chosen.length >= data.max_models;
      boxes.forEach((box) => { box.input.disabled = full && !box.input.checked; });
      const limited = data.limited.filter((id) => chosen.some((box) => box.provider === id));
      paidRow.hidden = !limited.length;
      paidText.textContent = freePlan.question(limited);
      submit.disabled = !chosen.length;
      const kind = paid.checked ? "paid" : "free";
      const rows = chosen.map((box) => data.sizes[size.value].forecast[kind][`${box.provider}:${box.model}`]);
      const over = limited.filter((id) => freePlan.isOver(id, rows, paid.checked));
      plan.replaceChildren(...(rows.length ? [
        table(["Previsão", "Chamadas", "Tempo", "Custo no plano pago"], rows.map((row) =>
          [nameOf(row.model), String(row.calls), `cerca de ${row.minutes} min`, reais(row.cost_brl)]), ""),
        over.length ? el("p", { class: "ax-note" }, `${freePlan.over(over)} Prefira a rápida, com menos modelos.`) : null,
        over.length || !limited.length || paid.checked ? null : el("p", { class: "ax-note" }, freePlan.share(limited)),
      ].filter(Boolean) : []));
      if (chosen.length && !confirm.childElementCount) confirm.append(codeField());
      if (!chosen.length) confirm.replaceChildren();
    }

    const form = el("form", { class: "ax-form", "data-confirm": "A avaliação começa agora e usa a sua chave de IA, que pode cobrar." },
      el("p", {}, "As conversas acontecem em uma loja de exemplo. Nada é enviado aos seus clientes."),
      el("fieldset", { class: "ax-fieldset" }, el("legend", {}, `Modelos, até ${data.max_models}`),
        data.providers.map((p) => el("div", {}, el("strong", {}, p.label), boxes.filter((box) => box.provider === p.id).map((box) => box.row)))),
      el("label", { for: "ai-eval-size" }, "Tamanho", size), paidRow, data.published_skills ? skillsRow : null, plan, confirm,
      el("div", { class: "ax-actions" }, closeButton(), submit));
    form.addEventListener("change", refresh);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const next = await run(submit, "ai-dialog-feedback", () => send(API, "POST", {
        models: picked().map(({ provider, model }) => ({ provider, model })), quick: size.value === "quick",
        paid_plan: paid.checked, with_skills: skills.checked, code: code(),
      }));
      if (!next) return;
      byId("ai-dialog").close();
      data = next;
      say("ai-evals-feedback", "");
      renderRun();
      watch();
    });
    openDialog("Nova avaliação", form);
    refresh();
  }

  async function show(id) {
    if (!id) {
      shown = null;
      fill("ai-evals-report", el("p", { class: "ax-empty" }, "Nenhuma avaliação feita ainda."));
      return;
    }
    const report = await run(null, "ai-evals-feedback", () => A.adminApi(`${API}/${id}`));
    if (!report) return;
    shown = report;
    renderReport();
  }

  function renderHistory() {
    if (data.history.length < 2) return fill("ai-evals-history");
    const select = el("select", { id: "ai-evals-pick", class: "admin-input", onchange: (e) => show(e.target.value) },
      data.history.map((item) => el("option", { value: item.id }, `${day(item.created_at)}: ${item.runs.filter((r) => r.model !== RULES).map((r) => nameOf(r.model)).join(", ") || "sem IA"}`)));
    select.value = shown?.id;
    return fill("ai-evals-history", el("label", { class: "ax-form", for: "ai-evals-pick" }, "Resultado de", select));
  }

  function hits(item) {
    const { summary, planned } = item;
    const bar = el("div", { class: "cat-bar-fill" });
    bar.style.width = percent(summary.score ?? 0);
    bar.style.background = item.model === RULES ? "var(--ax-text-muted, #556070)" : "var(--ax-accent)";
    const missing = planned - summary.graded;
    return el("div", { class: "ax-hits" },
      el("strong", {}, summary.graded ? `${summary.passed} de ${summary.graded} (${percent(summary.score)})` : "Não respondeu"),
      el("div", { class: "cat-bar-track" }, bar),
      missing > 0 ? el("p", { class: "admin-card-sub" }, `${missing} de ${planned} sem resposta`) : null);
  }

  function failure(model, item) {
    const why = item.error ? [item.error] : Object.values(item.checks).filter(Boolean);
    return el("section", { class: "ax-notice" },
      el("h3", {}, `${nameOf(model)}, ${(TOPICS[item.category] || item.category).toLowerCase()}`),
      item.turns.flatMap((turn, i) => [
        el("p", {}, el("strong", {}, "Cliente: "), turn),
        item.replies[i] ? el("p", { class: "ax-reply" }, el("strong", {}, "IA: "), item.replies[i]) : null,
      ]),
      el("p", {}, el("strong", {}, item.error ? "Falha da empresa: " : "Por que errou: "), why.join("; ")));
  }

  /** Uma linha por grupo e uma coluna por modelo. Relatorio antigo nao tem a nota por agente. */
  function groupTable(title, first, names, runs, key) {
    const present = Object.keys(names).filter((name) => runs.some((item) => item.summary[key]?.[name]));
    if (!present.length) return null;
    return el("details", { class: "ax-details", open: true }, el("summary", {}, title),
      table([first, ...runs.map((item) => nameOf(item.model))], present.map((name) => [names[name], ...runs.map((item) => {
        const found = item.summary[key]?.[name];
        return found ? `${found[0]} de ${found[1]}` : "—";
      })]), ""));
  }

  function renderReport() {
    renderHistory();
    // A referencia fica sempre no fim: ela nao disputa com os modelos
    const place = (item) => (item.model === RULES ? -2 : item.summary.score ?? -1);
    const runs = [...shown.runs].sort((a, b) => place(b) - place(a));
    const failed = runs.filter((item) => item.model !== RULES).flatMap((item) => item.results.filter((r) => !r.passed).map((r) => failure(item.model, r)));
    fill("ai-evals-report",
      table(["Modelo", "Acertos", "Tempo por mensagem", "Custo da avaliação", ""], runs.map((item) => {
        const { summary: s, model } = item;
        const [provider] = model.split(":");
        return [
          el("strong", {}, nameOf(model)), hits(item),
          model === RULES || s.seconds_per_message === null ? "—" : `${s.seconds_per_message.toLocaleString("pt-BR")} s`,
          model === RULES ? "Sem custo" : reais(s.cost_brl),
          model === RULES || !s.graded ? "" : button("Usar este modelo", () => openSwitch("chat", "Conversa com clientes", { provider, model: nameOf(model) })),
        ];
      }), "Nenhum modelo foi avaliado."),
      el("p", { class: "admin-card-sub" }, `Um ou dois acertos a mais podem ser só variação. Sem IA é o chat que só entende palavras-chave.${shown.skills?.length ? ` Com os jeitos de atender: ${shown.skills.join(", ")}.` : ""}`),
      groupTable("Acertos por assunto", "Assunto", TOPICS, runs, "by_category"),
      groupTable("Acertos por agente", "Agente", AGENTS, runs, "by_agent"),
      el("details", { class: "ax-details" }, el("summary", {}, `Respostas erradas (${failed.length})`),
        failed.length ? el("div", { class: "ax-test" }, failed) : el("p", { class: "ax-empty" }, "Nenhuma.")));
  }

  A.modules.aiEvals = onTab("ai", load);
})();
