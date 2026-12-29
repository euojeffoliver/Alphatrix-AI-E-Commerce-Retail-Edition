/* Aba IA, Tom das respostas: o gerente escolhe o tom e o prompt que valem para toda resposta da IA. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.aiModels || !document.getElementById("ai-style")) return;
  const { el, button, fill, run, say, send, onTab } = A.ui;
  const { openConfirm, code } = A.aiModels;
  const API = "/api/v1/admin/ai/style";
  const FEEDBACK = "ai-style-feedback";
  const byId = (id) => document.getElementById(id);
  let data = null;

  const toneOf = (id) => data.tones.find((tone) => tone.id === id);
  const chosen = () => document.querySelector('input[name="ai-tone"]:checked')?.value || "";

  const publish = (text, action, message) => openConfirm(text, async (btn) => {
    const next = await run(btn, "ai-dialog-feedback", action);
    if (!next) return;
    byId("ai-dialog").close();
    render(next);
    say(FEEDBACK, message);
  });

  function render(next) {
    data = next;
    const text = el("textarea", { id: "ai-style-prompt", class: "admin-input", rows: "12", minlength: String(data.min_chars), maxlength: String(data.max_chars), required: true, "aria-describedby": "ai-style-help" });
    text.value = data.prompt;
    // So troca o texto sozinho enquanto ninguem escreveu nada proprio
    let ready = data.prompt;
    const untouched = () => !text.value.trim() || text.value === ready || data.tones.some((tone) => tone.prompt === text.value);

    const useReady = () => {
      if (!chosen()) return say(FEEDBACK, "Escolha um tom primeiro.", false);
      text.value = ready = toneOf(chosen()).prompt;
      return say(FEEDBACK, "Texto pronto deste tom no campo. Falta publicar.");
    };

    const pick = () => {
      if (untouched()) text.value = ready = toneOf(chosen()).prompt;
      else say(FEEDBACK, "O seu texto foi mantido. Para trocar, use “Gerar automático” ou “Usar texto pronto”.");
    };

    async function generate(e) {
      const btn = e.currentTarget;
      if (!chosen()) return say(FEEDBACK, "Escolha um tom primeiro.", false);
      const ideas = untouched() ? "" : text.value;
      btn.textContent = "Gerando...";
      const result = await run(btn, FEEDBACK, () => send(`${API}/generate`, "POST", { tone: chosen(), ideas }), "Texto pronto. Leia, ajuste se quiser e publique.");
      btn.textContent = "Gerar automático";
      if (result) text.value = ready = result.prompt;
      return undefined;
    }

    const form = el("form", { class: "ax-form" },
      el("fieldset", { class: "ax-fieldset ax-option-grid" }, el("legend", {}, "1. Escolha o tom"),
        data.tones.map((tone) => el("label", { class: "ax-check", for: `ai-tone-${tone.id}` },
          el("input", { type: "radio", name: "ai-tone", id: `ai-tone-${tone.id}`, value: tone.id, checked: tone.id === data.tone, required: true, onchange: pick }),
          el("span", {}, el("strong", {}, tone.name), el("br"), el("span", { class: "admin-card-sub" }, `“${tone.example}”`))))),
      el("label", { for: "ai-style-prompt" }, "2. Prompt da resposta", text),
      el("p", { id: "ai-style-help", class: "admin-card-sub" }, "Escreva só como a IA deve falar. Aceita títulos (##) e listas (-). Preço, horário e regras da loja vêm dos cadastros. As respostas saem curtas e sem emoji."),
      el("div", { class: "ax-actions" }, button("Gerar automático", generate), button("Usar texto pronto", useReady)),
      el("div", { class: "ax-actions" },
        el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, "Publicar"),
        data.prompt ? button("Voltar ao padrão", () => publish("A IA volta a falar do jeito padrão do sistema. O seu texto sai de uso.",
          () => send(`${API}/reset`, "POST", { code: code() }), "Jeito padrão de volta. Já vale para as próximas respostas.")) : null));
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const body = { tone: chosen(), prompt: text.value };
      publish(`A IA passa a responder no tom ${toneOf(body.tone).name}, no site e no WhatsApp.`,
        () => send(API, "PUT", { ...body, code: code() }), "Publicado. Já vale para as próximas respostas.");
    });

    fill("ai-style",
      el("p", {}, el("span", { class: `status-pill ${data.prompt ? "approved" : "pending"}` }, data.prompt ? `Em uso: ${toneOf(data.tone)?.name || "Da loja"}` : "Em uso: padrão do sistema")),
      form);
  }

  A.modules.aiStyle = onTab("ai", async () => {
    // Trocar de aba nao apaga o que ainda nao foi publicado
    if (data) return;
    const next = await run(null, FEEDBACK, () => A.adminApi(API));
    if (next) render(next);
  });
})();
