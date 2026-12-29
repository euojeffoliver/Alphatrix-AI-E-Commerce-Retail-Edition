/* Personalizacao, Atendimento: um botao procura uma melhoria, testa e mostra o antes e depois para o gestor decidir. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.aiModels || !document.getElementById("ai-improve")) return;
  const { el, button, table, fill, run, say, send, onTab, openSection, reais, channelName } = A.ui;
  const { codeField, code, closeButton, freePlan, openConfirm, openDialog, openSwitch } = A.aiModels;
  const API = "/api/v1/admin/ai/improve";
  const FEEDBACK = "ai-improve-feedback";
  const byId = (id) => document.getElementById(id);
  const PHASES = { prova: "Conferindo como a IA atende hoje", sugestao: "Escrevendo uma melhoria", comparacao: "Testando a melhoria" };
  const isRunning = () => data?.state?.status === "running";
  const isVisible = () => document.querySelector('[data-tab-panel="website"]')?.hidden === false;
  let data = null;
  let timer = null;
  let hasPaidPlan = false;
  let conversations = [];
  let showAll = false;

  /** Enquanto roda, a tela se atualiza sozinha; fora dela, para de perguntar. */
  function watch(wait = 4000) {
    clearTimeout(timer);
    if (isRunning()) timer = setTimeout(() => (isVisible() ? load() : null), wait);
  }

  async function load() {
    const next = await run(null, FEEDBACK, () => A.adminApi(API));
    if (!next) return watch(10000);
    data = next;
    render();
    loadConversations();
    return watch();
  }

  async function loadConversations() {
    if (isRunning()) return;
    const next = await run(null, "ai-talks-feedback", () => A.adminApi(`${API}/conversations`));
    if (next) { conversations = next; renderConversations(); }
  }

  async function finish(btn, action, message) {
    const next = await run(btn, "ai-dialog-feedback", action);
    if (!next) return;
    byId("ai-dialog").close();
    data = next;
    render();
    say(FEEDBACK, message);
    watch();
  }

  /** Um texto, campos, o codigo e um botao. Enviar passa pelo aviso padrao. */
  function ask(title, text, label, extra, action, message) {
    const form = el("form", { class: "ax-form", "data-confirm": "O teste começa agora e usa a sua chave de IA. O atendimento aos clientes não muda." },
      el("p", {}, text), extra, codeField(),
      el("div", { class: "ax-actions" }, closeButton(), el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, label)));
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      finish(e.submitter, action, message);
    });
    openDialog(title, form);
  }

  /** O plano gratuito usa uma amostra menor, e o aviso muda junto. */
  function planFields() {
    const paid = el("input", { type: "checkbox", id: "ai-improve-paid", checked: hasPaidPlan });
    const usage = el("p", { class: "ax-note" });
    const draw = () => {
      const free = data.limited.length && !paid.checked;
      usage.textContent = `Isso vai gastar alguns tokens da sua IA e leva alguns minutos.${free ? " No plano gratuito, sai do mesmo limite diário que atende os clientes." : ""}`;
    };
    paid.addEventListener("change", () => { hasPaidPlan = paid.checked; draw(); });
    draw();
    return {
      paid,
      nodes: [data.limited.length ? el("label", { class: "ax-check", for: "ai-improve-paid" }, paid, `${freePlan.question(data.limited)} (prova completa)`) : null, usage],
    };
  }

  function openStart() {
    const { paid, nodes } = planFields();
    ask("Melhorar atendimento", "A IA responde perguntas de cliente em uma loja de exemplo, acha onde erra e testa uma correção. Nada muda no atendimento até você aplicar.",
      "Começar", nodes, () => send(API, "POST", { paid_plan: paid.checked, code: code() }), "Começou. Pode sair desta tela.");
  }

  function openAdjust() {
    const { paid, nodes } = planFields();
    const wish = el("textarea", { id: "ai-improve-wish", class: "admin-input", rows: "4", minlength: "5", maxlength: "500", required: true, placeholder: "Ex.: seja mais simpático e pergunte para quem é o presente" });
    ask("Ajustar a melhoria", "Conte com as suas palavras como a IA deveria responder. Ela refaz a sugestão e testa de novo.",
      "Refazer e testar", [el("label", { for: "ai-improve-wish" }, "Como você quer que ela atenda", wish), ...nodes],
      () => send(API, "POST", { paid_plan: paid.checked, request: wish.value, code: code() }), "Refazendo com o seu pedido.");
  }

  /** A correcao do gestor numa conversa real vira orientacao geral, que passa pela mesma prova. */
  function openCorrection(talk) {
    const { paid, nodes } = planFields();
    const wanted = el("textarea", { id: "ai-improve-wanted", class: "admin-input", rows: "4", minlength: "5", maxlength: "1000", required: true });
    ask("Eu responderia diferente", "Escreva a resposta que você daria. A IA aprende o jeito, testa e mostra o resultado antes de mudar qualquer coisa. Nada é enviado a este cliente.",
      "Ensinar e testar", [
        el("p", {}, el("strong", {}, "Cliente: "), talk.question), reply("A IA respondeu", [talk.reply]),
        el("label", { for: "ai-improve-wanted" }, "Como você responderia", wanted), ...nodes],
      () => send(API, "POST", { paid_plan: paid.checked, request: wanted.value, message_id: talk.id, code: code() }), "Começou. Pode sair desta tela.");
  }

  const decide = (result, action, text, message) => openConfirm(text, (btn) =>
    finish(btn, () => send(`${API}/${result.id}/${action}`, "POST", { code: code() }), message));

  const reply = (title, turns) => el("section", { class: "ax-notice" }, el("h3", {}, title), turns.map((text) => el("p", { class: "ax-reply" }, text)));

  const example = (pair) => el("article", { class: "ax-pair" },
    el("p", {}, el("strong", {}, "Cliente: "), pair.turns.join(" / ")),
    el("div", { class: "ax-two" }, reply("Hoje", pair.before), reply("Com a melhoria", pair.after)));

  /** A conversa corrigida: o que a IA disse, o que o gestor diria e, se ele pedir, a resposta nova. */
  function lesson(result) {
    const { question, reply: said, wanted, after } = result.lesson;
    return el("article", { class: "ax-pair" }, el("p", {}, el("strong", {}, "Cliente: "), question),
      el("div", { class: "ax-two" }, reply("A IA respondeu", [said]), reply("Você responderia", [wanted])),
      after ? reply("Com a melhoria, a IA responde", [after])
        : el("div", { class: "ax-actions" }, button("Ver a resposta nova", async (e) => {
          const next = await run(e.currentTarget, FEEDBACK, () => send(`${API}/${result.id}/replay`, "POST"));
          if (next) { data = next; render(); }
        })));
  }

  function renderConversations() {
    const shown = showAll ? conversations : conversations.slice(0, 5);
    const canTeach = data && !isRunning() && !data.missing_keys.length;
    fill("ai-talks",
      shown.length ? null : el("p", { class: "ax-empty" }, "Nenhuma conversa de produto, preço ou loja ainda."),
      shown.map((talk) => el("article", { class: "ax-pair ax-talk" },
        el("p", { class: "admin-card-sub" }, `${channelName(talk.channel)}, ${new Date(talk.created_at).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" })}`),
        el("p", {}, el("strong", {}, "Cliente: "), talk.question), reply("IA", [talk.reply]),
        canTeach ? el("div", { class: "ax-actions" }, button("Eu responderia diferente", () => openCorrection(talk))) : null)),
      conversations.length > shown.length ? button(`Ver mais (${conversations.length - shown.length})`, () => { showAll = true; renderConversations(); }) : null);
  }

  function renderScore() {
    const { score, state, result } = data;
    if (isRunning()) {
      const mine = state.kind === "improve";
      const bar = el("div", { class: "cat-bar-fill" });
      bar.style.width = `${Math.round((state.total ? state.done / state.total : 0) * 100)}%`;
      bar.style.background = "var(--ax-accent)";
      return [
        el("div", { class: "cat-bar-head" }, el("strong", {}, mine ? PHASES[state.model] || "Preparando a loja de exemplo" : "Uma avaliação da aba IA está rodando"), el("span", {}, state.total ? `${state.done} de ${state.total}` : "")),
        el("div", { class: "cat-bar-track", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": String(state.total), "aria-valuenow": String(state.done), "aria-label": "Andamento" }, bar),
        el("p", { class: "admin-card-sub" }, mine ? "Pode sair desta tela. O atendimento aos clientes continua igual." : "Espere terminar para procurar uma melhoria."),
        mine ? el("div", { class: "ax-actions" }, button("Parar", async (e) => {
          const next = await run(e.currentTarget, FEEDBACK, async () => { await send("/api/v1/admin/ai/evals/stop", "POST"); return A.adminApi(API); });
          if (next) { data = next; render(); say(FEEDBACK, "Parando depois da conversa atual."); watch(); }
        }, "ghost", "O teste para depois da conversa atual. Nada muda no atendimento.")) : null,
      ];
    }
    if (data.missing_keys.length) {
      return [el("p", { class: "ax-empty" }, `Conecte a chave de ${data.missing_keys.join(" e ")} para a IA atender e melhorar.`),
        el("div", {}, button("Ir para Chaves", () => { byId("tab-btn-ai").click(); openSection("ia", "chaves", true); }))];
    }
    const ended = state?.kind === "improve" ? { failed: state.message, stopped: "Você parou antes do fim. Nada foi alterado." }[state.status] : null;
    const open = result?.status === "pending";
    return [
      score ? el("p", { class: "ax-score" }, "A IA acertou ", el("strong", {}, `${score.passed} de ${score.total}`), " perguntas de teste.")
        : el("p", {}, "O atendimento de agora ainda não foi testado."),
      ended ? el("p", { class: "ax-note" }, ended) : null,
      !ended && result?.status === "none" ? el("p", { class: "ax-note" }, result.message) : null,
      el("div", { class: "ax-actions" }, button("Melhorar atendimento", openStart, open ? "" : "primary")),
    ];
  }

  function renderResult() {
    const { result } = data;
    if (isRunning() || !result) return [];
    if (result.status === "applied") {
      return [el("section", { class: "admin-card" }, el("h2", { class: "admin-card-title" }, "Melhoria em uso"), el("p", {}, result.summary),
        el("div", { class: "ax-actions" }, button("Desfazer", () => decide(result, "undo", "A IA volta a atender como atendia antes.", "Desfeito. A IA voltou ao texto anterior."))))];
    }
    if (result.status !== "pending") return [];
    const [before, after] = [result.score, result.new_score];
    // Quem corrigiu uma conversa quer ver a dela; as da prova ficam recolhidas
    const examples = result.examples.length ? result.examples : [result.sample].filter(Boolean);
    const first = result.lesson ? null : examples[0];
    const others = first ? examples.slice(1) : examples;
    return [el("section", { class: "admin-card" },
      el("h2", { class: "admin-card-title" }, result.request ? "Sugestão ajustada" : result.lesson ? "Aprendi com a sua resposta" : "Encontrei 1 melhoria"),
      el("p", {}, result.summary),
      result.note ? el("p", { class: "ax-note" }, result.note) : null,
      el("p", { class: "ax-score" }, "Hoje acerta ", el("strong", {}, `${before[0]} de ${before[1]}`), ". Com a melhoria, ", el("strong", {}, `${after[0]} de ${after[1]}`), "."),
      result.hidden_fixed ? el("p", { class: "admin-card-sub" }, `Também corrigiu ${result.hidden_fixed} ${result.hidden_fixed === 1 ? "pergunta que ela" : "perguntas que ela"} nunca tinha visto.`) : null,
      result.lesson ? lesson(result) : null,
      first ? example(first) : null,
      others.length ? el("details", { class: "ax-details" }, el("summary", {}, `Ver mais exemplos (${others.length})`), others.map(example)) : null,
      el("div", { class: "ax-actions" },
        button("Aplicar", () => decide(result, "apply", "A IA passa a atender assim no site e no WhatsApp. Você pode desfazer depois.", "Aplicado. Já vale para as próximas conversas."), "primary"),
        button("Ajustar", openAdjust),
        button("Agora não", async (e) => {
          const next = await run(e.currentTarget, FEEDBACK, () => send(`${API}/${result.id}/dismiss`, "POST"), "Sugestão fechada. Nada mudou.");
          if (next) { data = next; render(); }
        }, "ghost", "A sugestão é fechada sem mudar o atendimento.")))];
  }

  function renderModel() {
    const better = data.better_model;
    if (isRunning() || !better) return [];
    return [el("section", { class: "admin-card" }, el("h2", { class: "admin-card-title" }, "Outro modelo de IA foi melhor"),
      table(["", "Acertos", "Custo da prova"], [
        [`Hoje: ${better.current}`, `${better.current_passed} de ${better.total}`, reais(better.current_cost_brl)],
        [el("strong", {}, better.model), `${better.passed} de ${better.total}`, reais(better.cost_brl)],
      ], ""),
      el("div", { class: "ax-actions" }, button("Trocar modelo", () => openSwitch("chat", "Conversa com clientes", { provider: better.provider, model: better.model }))))];
  }

  function render() {
    fill("ai-improve", ...renderScore());
    fill("ai-improve-result", ...renderResult(), ...renderModel());
    renderConversations();
  }

  A.modules.aiImprove = onTab("website", load);
})();
