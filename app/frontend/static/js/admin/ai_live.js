/* Conversa de teste: escrever como cliente e ver, na hora, como cada modelo responde. Nada e gravado na loja. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.aiModels || !A.aiUi) return;
  const { el, button, send, say } = A.ui;
  const API = "/api/v1/admin/ai/live";
  const TALKS = ["orchestrator", "sales", "product", "inventory", "receiving_schedule", "exchange", "recruitment", "operation_info"];
  const TRY_SAYING = {
    all: "Vocês têm caderno? Quanto custa?", orchestrator: "Quero trocar um produto", sales: "Quero reservar um caderno",
    product: "Me fala mais sobre esse caderno", inventory: "Quantos cadernos vocês têm no estoque?",
    receiving_schedule: "Sou fornecedor e quero agendar uma entrega", exchange: "Quero trocar um produto que veio com defeito",
    recruitment: "Quero trabalhar na loja", operation_info: "Qual é o horário de vocês?",
  };
  const CHECKS = { fixed: "O conferente corrigiu a resposta.", rewritten: "O conferente pediu outra resposta.", blocked: "O conferente barrou a resposta." };
  const seconds = (n) => `${Number(n).toLocaleString("pt-BR", { maximumFractionDigits: 1 })} s`;
  const nameOf = (agent) => A.aiUi.AGENTS[agent] || agent;

  function open(slot) {
    const { data, openDialog, openSwitch, closeButton } = A.aiModels;
    const { providers } = data();
    const dialog = document.getElementById("ai-dialog");
    let session = null;
    let busy = false;
    let closed = false;

    const select = (items) => el("select", { class: "admin-input" }, items.map(([value, text, off]) => el("option", { value, disabled: Boolean(off) }, text)));
    const agent = select([["all", "Todos os agentes"], ...TALKS.map((name) => [name, `Só ${nameOf(name)}`])]);
    const company = select([["", "Como está hoje"], ...providers.map((p) => [p.id, p.key.configured ? p.label : `${p.label} (sem chave)`, !p.key.configured])]);
    const model = select([]);
    const modelField = el("label", {}, "Modelo", model);
    const thread = el("div", { class: "ax-live-thread", role: "log", "aria-live": "polite" });
    const text = el("textarea", { class: "admin-input", rows: "2", maxlength: "1000", required: true, "aria-label": "Mensagem do cliente" });
    const submit = el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, "Enviar");
    const choice = () => (company.value ? { provider: company.value, model: model.value } : null);
    const use = button("Usar este modelo na loja", () => {
      const picked = choice();
      const target = agent.value === "all" ? "chat" : agent.value;
      openSwitch(target, target === "chat" ? "Conversa com clientes" : nameOf(target), picked);
    });

    function refresh() {
      const p = providers.find((item) => item.id === company.value);
      modelField.hidden = !p;
      use.hidden = !p;
      if (p && model.dataset.company !== p.id) {
        model.dataset.company = p.id;
        model.replaceChildren(...p.chat_models.map((m) => el("option", { value: m.id }, m.id)));
      }
      text.placeholder = `Ex.: ${TRY_SAYING[agent.value]}`;
    }

    const bubble = (who, ...body) => {
      const item = el("div", { class: `ax-bubble ${who}` }, body);
      thread.append(item);
      thread.scrollTop = thread.scrollHeight;
      return item;
    };

    function details(answer) {
      const rows = answer.models.map((m) => `${nameOf(m.agent)}: ${m.model}, ${seconds(m.seconds)}${m.failed ? ", falhou" : ""}`);
      const cost = answer.cost_brl === null ? "custo sem preço cadastrado" : A.ui.reais(answer.cost_brl);
      return [
        el("p", { class: "ax-live-note" }, [answer.agent ? `Respondeu: ${nameOf(answer.agent)}` : null, seconds(answer.seconds), cost].filter(Boolean).join(" · ")),
        CHECKS[answer.check] ? el("p", { class: "ax-live-note" }, CHECKS[answer.check]) : null,
        answer.handoff ? el("p", { class: "ax-live-note" }, "Na loja, um atendente seria chamado aqui.") : null,
        rows.length ? el("details", { class: "ax-live-note" }, el("summary", {}, "Modelos usados"), rows.map((row) => el("p", {}, row))) : null,
      ].filter(Boolean);
    }

    async function ask(message) {
      busy = submit.disabled = true;
      say("ai-dialog-feedback", "");
      bubble("is-user", el("p", {}, message));
      const waiting = bubble("is-assistant", el("p", { role: "status" }, session ? "Respondendo..." : "Preparando a cópia da loja. A primeira resposta demora mais."));
      try {
        const answer = await send(API, "POST", { message, session, agent: agent.value, choice: choice() });
        session = answer.session;
        if (closed) return finish();
        waiting.replaceChildren(el("p", {}, answer.error || answer.reply || "Um atendente já assumiu esta conversa. Comece uma nova."), ...details(answer));
        if (answer.error) waiting.classList.add("is-error");
      } catch (err) {
        waiting.remove();
        say("ai-dialog-feedback", err.message, false);
        if (err.status === 404) session = null;
      } finally {
        busy = submit.disabled = false;
        thread.scrollTop = thread.scrollHeight;
      }
      return undefined;
    }

    function finish() {
      const old = session;
      session = null;
      if (old) send(`${API}/end`, "POST", { session: old }).catch(() => undefined);
    }

    const restart = button("Nova conversa", () => {
      if (busy) return;
      finish();
      thread.replaceChildren();
      text.focus();
    });
    const form = el("form", { class: "ax-form" },
      el("p", { class: "admin-card-sub" }, "Escreva como se fosse um cliente. A IA responde com os seus produtos, em uma cópia: nada fica gravado na loja e ninguém da equipe é avisado. O uso conta no seu gasto."),
      el("div", { class: "ax-fieldset" }, el("label", {}, "Trocar o modelo de", agent), el("label", {}, "Empresa", company), modelField),
      thread, text,
      el("div", { class: "ax-actions" }, closeButton("Fechar"), restart, use, submit));
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const message = text.value.trim();
      if (busy || !message) return;
      text.value = "";
      ask(message);
    });
    text.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" || e.shiftKey || e.isComposing) return;
      e.preventDefault();
      form.requestSubmit();
    });
    agent.addEventListener("change", refresh);
    company.addEventListener("change", refresh);

    openDialog("Conversa de teste", form);
    dialog.classList.add("ax-wide");
    // Outra janela pode ocupar o mesmo aviso: a copia da loja some assim que esta sai da tela
    const watch = new MutationObserver(() => { if (!form.isConnected) leave(); });
    function leave() {
      watch.disconnect();
      dialog.removeEventListener("close", leave);
      dialog.classList.remove("ax-wide");
      closed = true;
      if (!busy) finish();
    }
    watch.observe(document.getElementById("ai-dialog-body"), { childList: true });
    dialog.addEventListener("close", leave);
    agent.value = TALKS.includes(slot) ? slot : "all";
    refresh();
    text.focus();
  }

  A.aiLive = { open, TALKS };
})();
