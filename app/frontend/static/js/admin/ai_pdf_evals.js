/* Aba IA, Avaliacao: a busca nos PDFs acha o trecho certo, e a resposta e fiel a ele? */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.aiModels || !document.getElementById("ai-pdf-evals-run")) return;
  const { el, button, table, fill, run, say, send, onTab, openSection, reais } = A.ui;
  const { codeField, code, closeButton, freePlan, openDialog } = A.aiModels;
  const API = "/api/v1/admin/ai/evals";
  const FEEDBACK = "ai-pdf-evals-feedback";
  const byId = (id) => document.getElementById(id);
  const SEARCHES = { atual: "Busca da loja hoje", palavras: "Só palavras iguais", significado: "Só significado", equilibrada: "As duas em partes iguais (teste)" };
  const KINDS = { palavras: "Com as palavras do documento", outro_jeito: "Do jeito do cliente", codigo: "Código ou linha de tabela" };
  const isRunning = () => data?.state?.status === "running";
  const isVisible = () => document.querySelector('[data-tab-panel="ai"]')?.hidden === false;
  const of = ([part, total]) => `${part} de ${total}`;
  let data = null;
  let timer = null;

  function watch(wait = 4000) {
    clearTimeout(timer);
    if (isRunning()) timer = setTimeout(() => (isVisible() ? load() : null), wait);
  }

  async function load() {
    const next = await run(null, FEEDBACK, () => A.adminApi(`${API}/documents`));
    if (!next) return watch(10000);
    data = next;
    renderRun();
    renderReport();
    return watch();
  }

  function renderRun() {
    const { state } = data;
    if (isRunning() && state.kind !== "pdfs") {
      return fill("ai-pdf-evals-run", el("p", { class: "ax-note" }, "Outra avaliação está rodando. Espere terminar para começar esta."));
    }
    if (isRunning()) {
      const bar = el("div", { class: "cat-bar-fill" });
      bar.style.width = `${Math.round((state.total ? state.done / state.total : 0) * 100)}%`;
      bar.style.background = "var(--ax-accent)";
      return fill("ai-pdf-evals-run",
        el("div", { class: "cat-bar-head" }, el("strong", {}, state.model ? "Conferindo as respostas" : "Procurando nos PDFs"), el("span", {}, `${state.done} de ${state.total} perguntas`)),
        el("div", { class: "cat-bar-track", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": String(state.total), "aria-valuenow": String(state.done), "aria-label": "Andamento da avaliação dos PDFs" }, bar),
        el("p", { class: "admin-card-sub" }, "Pode sair desta tela. A avaliação continua no servidor."),
        el("div", { class: "ax-actions" }, button("Parar", async (e) => {
          const stopped = await run(e.currentTarget, FEEDBACK, () => send(`${API}/stop`, "POST"), "Parando depois da pergunta atual.");
          if (stopped) load();
        }, "ghost", "A avaliação para depois da pergunta atual.")));
    }
    const ended = state?.kind === "pdfs" ? { failed: state.message, stopped: "A última avaliação foi parada antes do fim." }[state.status] : null;
    const missing = data.sizes.search.missing_keys;
    return fill("ai-pdf-evals-run",
      ended ? el("p", { class: "ax-note" }, ended) : null,
      missing.length
        ? el("div", {}, el("p", { class: "ax-empty" }, `Conecte a chave de ${missing.join(" e ")}, que lê os PDFs.`), button("Ir para Chaves", () => openSection("ia", "chaves", true)))
        : el("div", { class: "ax-actions" }, button("Avaliar a busca", start, "primary")));
  }

  /** Le de novo antes de abrir: chave ou modelo pode ter mudado em outra aba. */
  async function start(e) {
    const next = await run(e.currentTarget, FEEDBACK, () => A.adminApi(`${API}/documents`));
    if (!next) return;
    data = next;
    if (isRunning()) { renderRun(); watch(); } else openStart();
  }

  function openStart() {
    const { questions, sizes } = data;
    const size = el("select", { id: "ai-pdf-eval-size", class: "admin-input" },
      el("option", { value: "search" }, `Só a busca (${questions.search})`),
      el("option", { value: "full" }, `Busca e ${questions.answers} respostas`));
    const paid = el("input", { type: "checkbox", id: "ai-pdf-eval-paid" });
    const paidRow = el("label", { class: "ax-check", for: "ai-pdf-eval-paid" }, paid, freePlan.question(sizes.full.limited));
    const plan = el("div", {});
    const submit = el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, "Começar");

    function refresh() {
      const chosen = sizes[size.value];
      const { search_cost_brl: searchCost, answers } = chosen.forecast[paid.checked ? "paid" : "free"];
      paidRow.hidden = !chosen.limited.length;
      submit.disabled = chosen.missing_keys.length > 0;
      plan.replaceChildren(...[
        table(["Previsão", "Tempo", "Custo no plano pago"], [
          ["Ler os PDFs e as perguntas", "cerca de 1 min", searchCost !== null && searchCost < 0.01 ? "menos de R$ 0,01" : reais(searchCost)],
          ...(answers ? [[`Respostas com ${answers.model.slice(answers.model.indexOf(":") + 1)}`, `cerca de ${answers.minutes} min`, reais(answers.cost_brl)]] : []),
        ], ""),
        chosen.missing_keys.length ? el("p", { class: "ax-note" }, `Conecte antes a chave de ${chosen.missing_keys.join(" e ")}, na aba Chaves.`) : null,
        answers?.over_free_day ? el("p", { class: "ax-note" }, freePlan.over(chosen.limited)) : null,
        chosen.limited.length && !paid.checked && !answers?.over_free_day ? el("p", { class: "ax-note" }, freePlan.share(chosen.limited)) : null,
      ].filter(Boolean));
    }

    const form = el("form", { class: "ax-form", "data-confirm": "A avaliação começa agora e usa a sua chave de IA, que pode cobrar." },
      el("p", {}, "Os documentos são fictícios. Os seus PDFs não são usados, e nada é enviado aos seus clientes."),
      el("label", { for: "ai-pdf-eval-size" }, "Tamanho", size), paidRow, plan, codeField(),
      el("div", { class: "ax-actions" }, closeButton(), submit));
    form.addEventListener("change", refresh);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const next = await run(submit, "ai-dialog-feedback", () => send(`${API}/documents`, "POST", { answers: size.value === "full", paid_plan: paid.checked, code: code() }));
      if (!next) return;
      byId("ai-dialog").close();
      data = next;
      say(FEEDBACK, "");
      renderRun();
      watch();
    });
    openDialog("Avaliar a busca nos PDFs", form);
    refresh();
  }

  function wrongAnswer(item) {
    const why = item.error ? [item.error] : Object.values(item.checks).filter(Boolean);
    const cause = item.error ? "Falha da empresa: " : item.fault === "busca" ? "A busca não trouxe o trecho certo: " : "O erro foi na resposta: ";
    return el("section", { class: "ax-notice" },
      el("p", {}, el("strong", {}, "Cliente: "), item.turns[0]),
      item.replies[0] ? el("p", { class: "ax-reply" }, el("strong", {}, "IA: "), item.replies[0]) : null,
      el("p", {}, el("strong", {}, cause), why.join("; ")));
  }

  function answersPart({ summary: s, results }) {
    const wrong = results.filter((item) => !item.passed);
    return [
      el("h3", {}, `Respostas de ${data.result.model.slice(data.result.model.indexOf(":") + 1)}`),
      table(["O que foi conferido", "Resultado"], [
        ["Respondeu certo", of(s.right)],
        ["Recebeu o trecho certo do PDF", of(s.found)],
        ["Avisou quando a loja não informa", of(s.admitted)],
        ["Não inventou número, link nem e-mail", of(s.faithful)],
        ["Tempo por mensagem", s.seconds_per_message === null ? "—" : `${s.seconds_per_message.toLocaleString("pt-BR")} s`],
        ["Custo", reais(s.cost_brl)],
      ], ""),
      s.graded < s.planned ? el("p", { class: "ax-note" }, `${s.planned - s.graded} de ${s.planned} perguntas ficaram sem resposta.`) : null,
      el("details", { class: "ax-details" }, el("summary", {}, `Respostas erradas (${wrong.length})`),
        wrong.length ? el("div", { class: "ax-test" }, wrong.map(wrongAnswer)) : el("p", { class: "ax-empty" }, "Nenhuma.")),
    ];
  }

  function renderReport() {
    const { result } = data;
    if (!result) return fill("ai-pdf-evals-report", el("p", { class: "ax-empty" }, "Nenhuma avaliação feita ainda."));
    const { searches, crowded, misses, planned } = result.search;
    const names = Object.keys(SEARCHES).filter((name) => searches[name]?.total);
    const when = new Date(result.created_at).toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
    if (!names.length) return fill("ai-pdf-evals-report", el("p", { class: "ax-empty" }, "A última avaliação parou antes da primeira pergunta."));
    const { total } = searches[names[0]];
    return fill("ai-pdf-evals-report",
      el("p", { class: "admin-card-sub" }, `Resultado de ${when}.${total < planned ? ` Parou em ${total} de ${planned} perguntas.` : ""}`),
      table(["Jeito de buscar", "Trecho certo em 1º", "Entre os 3 primeiros", "Entre os 6 que a IA lê"], names.map((name) => {
        const s = searches[name];
        return [el("strong", {}, SEARCHES[name]), of([s.top1, s.total]), of([s.top3, s.total]), of([s.top6, s.total])];
      }), ""),
      el("details", { class: "ax-details" }, el("summary", {}, "Entre os 3 primeiros, por tipo de pergunta"),
        table(["Jeito de buscar", ...Object.values(KINDS)], names.map((name) => [SEARCHES[name], ...Object.keys(KINDS).map((kind) => (searches[name].by_kind[kind] ? of(searches[name].by_kind[kind]) : "—"))]), "")),
      crowded ? el("p", { class: "admin-card-sub" }, `Em ${of([crowded, total])} perguntas, os trechos com palavras iguais ocuparam todas as vagas da busca da loja.`) : null,
      el("details", { class: "ax-details" }, el("summary", {}, `Trecho certo fora dos 3 primeiros (${misses.length})`),
        misses.length ? table(["Pergunta", "Posição do trecho certo", "Documento que veio em 1º"], misses.map((m) => [m.question, m.place ? `${m.place}º` : "Não achou", m.first || "Nenhum"]), "") : el("p", { class: "ax-empty" }, "Nenhum.")),
      ...(result.answers ? answersPart(result.answers) : []));
  }

  A.modules.aiPdfEvals = onTab("ai", load);
})();
