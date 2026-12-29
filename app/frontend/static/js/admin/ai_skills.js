/* Aba IA, Jeitos de atender (skills): fichas que o gerente escreve e a IA abre quando o assunto aparece. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.aiModels || !document.getElementById("ai-skills")) return;
  const { el, button, table, fill, run, say, send, onTab } = A.ui;
  const { openDialog, openConfirm, codeField, code, closeButton } = A.aiModels;
  const API = "/api/v1/admin/ai/skills";
  const byId = (id) => document.getElementById(id);
  const EXAMPLES = [
    {
      name: "Cliente procurando presente", when_to_use: "Quando o cliente diz que quer comprar um presente para alguém.",
      instructions: "1. Pergunte para quem é e quanto a pessoa quer gastar.\n2. Mostre no máximo duas opções que tenham estoque.\n3. Diga em uma frase por que cada uma combina com quem vai ganhar.\n4. Pergunte se quer reservar.",
    },
    {
      name: "Cliente em dúvida entre dois produtos", when_to_use: "Quando o cliente compara dois produtos ou diz que não sabe qual escolher.",
      instructions: "1. Pergunte onde e com que frequência ele vai usar.\n2. Compare só o que muda no uso dele.\n3. Recomende um dos dois e diga o motivo em uma frase.\n4. Não empurre o mais caro.",
    },
    {
      name: "Compra para empresa", when_to_use: "Quando o cliente compra para empresa, escola ou evento, ou pede muitas unidades.",
      instructions: "1. Pergunte a quantidade e para quando precisa.\n2. Confira o estoque antes de confirmar.\n3. Se não houver o suficiente, diga quantas unidades existem hoje.\n4. Se pedir condição especial, chame um atendente.",
    },
  ];
  let data = null;

  const area = (id, max, rows, value = "") => {
    const node = el("textarea", { id, class: "admin-input", maxlength: String(max), rows: String(rows) });
    node.value = value;
    return node;
  };

  async function finish(btn, action, message, feedback = "ai-dialog-feedback") {
    const next = await run(btn, feedback, action);
    if (!next) return;
    if (byId("ai-dialog").open) byId("ai-dialog").close();
    render(next);
    say("ai-skills-feedback", message);
  }

  const confirm = (text, action, message, needsCode) => openConfirm(text, (btn) => finish(btn, action, message), needsCode);

  const reply = (title, text) => el("section", { class: "ax-notice" }, el("h3", {}, title), el("p", { class: "ax-reply" }, text));

  function openEditor(skill = null, start = {}) {
    const values = { ...start, ...skill };
    const name = el("input", { id: "ai-skill-name", class: "admin-input", type: "text", minlength: "3", maxlength: "80", required: true, value: values.name || "" });
    const when = area("ai-skill-when", 300, 2, values.when_to_use);
    const how = area("ai-skill-how", 3000, 8, values.instructions);
    [[when, "10"], [how, "20"]].forEach(([node, min]) => { node.required = true; node.setAttribute("minlength", min); });
    const free = area("ai-skill-free", 3000, 4);
    const question = el("input", { id: "ai-skill-question", class: "admin-input", type: "text", maxlength: "500", placeholder: "Ex.: quero dar um presente para minha mãe" });
    const answers = el("div", {});
    const fields = () => ({ name: name.value, when_to_use: when.value, instructions: how.value });

    async function organize(e) {
      const btn = e.currentTarget;
      if (free.value.trim().length < 20) return say("ai-dialog-feedback", "Escreva um pouco mais, com pelo menos 20 letras.", false);
      const next = await run(btn, "ai-dialog-feedback", () => send(`${API}/organize`, "POST", { text: free.value }),
        "Campos preenchidos. Leia e ajuste antes de salvar.");
      if (next) { name.value = next.name; when.value = next.when_to_use; how.value = next.instructions; }
      return undefined;
    }

    async function test(e) {
      const btn = e.currentTarget;
      if (![name, when, how].every((node) => node.reportValidity())) return;
      if (question.value.trim().length < 2) {
        say("ai-dialog-feedback", "Escreva uma pergunta de cliente para testar.", false);
        return;
      }
      answers.replaceChildren(el("p", { class: "admin-card-sub", role: "status" }, "Respondendo duas vezes. Leva alguns segundos."));
      const result = await run(btn, "ai-dialog-feedback", () =>
        send(`${API}/test`, "POST", { ...fields(), message: question.value, skill_id: skill?.id ?? null }));
      answers.replaceChildren(...(result ? [
        el("div", { class: "ax-two" }, reply("Hoje, sem este jeito", result.without), reply("Com este jeito", result.with)),
        result.used ? null : el("p", { class: "ax-note" }, "A IA não usou este jeito nesta pergunta. Se deveria ter usado, explique melhor o campo “Quando usar”."),
      ].filter(Boolean) : []));
    }

    const form = el("form", { class: "ax-form", "data-confirm": skill?.is_active ? "A IA passa a usar este texto com clientes de verdade." : "O rascunho é salvo. A IA só usa depois que você publicar." },
      skill ? null : el("details", { class: "ax-details" }, el("summary", {}, "Escrever de qualquer jeito e a IA organiza"),
        el("div", { class: "ax-form" }, el("label", { for: "ai-skill-free" }, "Conte como você atende nesse caso", free),
          el("div", {}, button("Organizar com IA", organize)))),
      el("label", { for: "ai-skill-name" }, "Nome", name),
      el("label", { for: "ai-skill-when" }, "Quando usar", when),
      el("label", { for: "ai-skill-how" }, "Como atender, passo a passo", how),
      el("p", { class: "admin-card-sub" }, "Não escreva preço nem desconto: a IA usa o que está no cadastro."),
      el("section", { class: "ax-detail-box ax-form" },
        el("label", { for: "ai-skill-question" }, "Testar antes, com uma pergunta de cliente", question),
        el("div", {}, button("Testar", test)), answers,
        el("p", { class: "admin-card-sub" }, "O teste usa o seu catálogo e cerca de 6 chamadas de IA. Nada é enviado nem reservado.")),
      skill?.is_active ? codeField() : null,
      el("div", { class: "ax-actions" }, closeButton(),
        el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, skill ? "Salvar" : "Salvar rascunho")));
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const body = { ...fields(), ...(skill?.is_active ? { code: code() } : {}) };
      finish(e.submitter, () => send(skill ? `${API}/${skill.id}` : API, skill ? "PUT" : "POST", body),
        skill?.is_active ? "Salvo. Já vale para as próximas conversas." : "Rascunho salvo. Publique quando quiser que a IA use.");
    });
    openDialog(skill ? "Editar jeito de atender" : "Novo jeito de atender", form);
  }

  const actions = (skill) => el("div", { class: "ax-actions" },
    skill.is_active
      ? button("Desligar", (e) => finish(e.currentTarget, () => send(`${API}/${skill.id}/unpublish`, "POST"), "Desligado. A IA já parou de usar.", "ai-skills-feedback"),
          "ghost", `A IA deixa de usar “${skill.name}” com os clientes.`)
      : button("Publicar", () => confirm(`A IA passa a usar “${skill.name}” com clientes de verdade, no site e no WhatsApp.`,
          () => send(`${API}/${skill.id}/publish`, "POST", { code: code() }), "Publicado. Já vale para as próximas conversas.", true), "primary"),
    button("Editar", () => openEditor(skill)),
    skill.has_previous
      ? button("Voltar versão", () => confirm(`O texto de “${skill.name}” volta a ser o de antes da última edição.`,
          () => send(`${API}/${skill.id}/previous`, "POST", skill.is_active ? { code: code() } : {}), "Texto anterior de volta.", skill.is_active))
      : null,
    skill.is_active ? null
      : button("Apagar", () => confirm(`“${skill.name}” é apagado. Não dá para desfazer.`, () => send(`${API}/${skill.id}`, "DELETE"), "Apagado.", false), "danger"));

  const uses = (skill) => skill.uses
    ? `${skill.uses.toLocaleString("pt-BR")} ${skill.uses === 1 ? "resposta" : "respostas"}, a última em ${new Date(skill.last_used_at).toLocaleDateString("pt-BR")}`
    : "Ainda não usado";

  function render(next) {
    data = next;
    const active = data.skills.filter((s) => s.is_active).length;
    fill("ai-skills",
      el("div", { class: "ax-actions" }, button("Novo jeito de atender", () => openEditor(), "primary")),
      data.skills.length ? table(["Jeito de atender", "Situação", "Uso", ""], data.skills.map((s) => [
        el("div", {}, el("strong", {}, s.name), el("p", { class: "admin-card-sub" }, s.when_to_use)),
        el("span", { class: `status-pill ${s.is_active ? "approved" : "pending"}` }, s.is_active ? "Em uso" : "Rascunho"),
        uses(s), actions(s),
      ]), "") : el("p", { class: "ax-empty" }, "Nenhum ainda. Crie um ou comece com um exemplo pronto."),
      data.skills.length ? el("p", { class: "admin-card-sub" }, `Em uso: ${active} de ${data.max_active}. Cada um aumenta um pouco o custo das mensagens.`) : null,
      el("details", { class: "ax-details", open: !data.skills.length }, el("summary", {}, "Exemplos prontos"),
        el("div", { class: "ax-two" }, EXAMPLES.map((example) => el("section", { class: "ax-notice" },
          el("h3", {}, example.name), el("p", {}, example.when_to_use), button("Usar como base", () => openEditor(null, example)))))));
  }

  A.modules.aiSkills = onTab("ai", async () => {
    const next = await run(null, "ai-skills-feedback", () => A.adminApi(API));
    if (next) render(next);
  });
})();
