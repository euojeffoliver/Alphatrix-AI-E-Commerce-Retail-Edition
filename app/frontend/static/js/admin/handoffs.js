/* Aba Atendimentos: abre a conversa entre a equipe e o cliente e responde pelo numero da loja. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  const list = document.getElementById("handoffs-list");
  const view = document.getElementById("handoff-chat");
  if (!A?.ui || !list || !view) return;
  const { el, button, run, say, send, channelName } = A.ui;
  const FEEDBACK = "ops-feedback";
  const EVERY_MS = 8000;
  const OUTCOME = {
    sent: "Resposta enviada.",
    repeated: "Esta resposta já tinha sido enviada.",
    retry: "O WhatsApp não aceitou agora. A mensagem está guardada e vamos tentar de novo.",
    doubt: "Sem confirmação do WhatsApp. Confira no celular da loja antes de escrever de novo.",
  };
  let open = null;

  const line = (m, customer) =>
    el("article", { class: `team-line is-${m.who}` },
      el("p", {}, m.text),
      el("small", {}, `${m.who === "customer" ? customer : m.by || "Equipe"}, ${m.time}`));

  function add(messages) {
    const fresh = messages.filter((m) => m.id > open.last);
    if (!fresh.length) return;
    open.box.append(...fresh.map((m) => line(m, open.customer)));
    open.last = fresh[fresh.length - 1].id;
    open.box.scrollTop = open.box.scrollHeight;
  }

  async function look() {
    const mine = open;
    if (!mine || document.hidden || view.offsetParent === null) return;
    try {
      const chat = await A.adminApi(`/api/v1/admin/handoffs/${mine.id}/chat?after=${mine.last}`);
      if (open === mine) add(chat.messages);
    } catch {
      /* tenta na proxima volta */
    }
  }

  function close() {
    open = null;
    view.hidden = true;
    view.replaceChildren();
    list.hidden = false;
    A.modules.operations.loadHandoffs();
  }

  async function show(id) {
    const chat = await A.adminApi(`/api/v1/admin/handoffs/${id}/chat`);
    const box = el("section", { class: "team-chat", "aria-live": "polite", "aria-label": "Conversa com o cliente" });
    const text = el("textarea", { id: "handoff-text", rows: "3", maxlength: "2000", required: true });
    const submit = el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, chat.channel.startsWith("whatsapp_") ? "Enviar pelo número da loja" : "Enviar no chat do site");
    const form = el("form", { class: "team-chat-form", onsubmit: async (e) => {
      e.preventDefault();
      const body = text.value.trim();
      if (!body) return;
      const done = await run(submit, FEEDBACK, () => send(`/api/v1/admin/handoffs/${id}/reply`, "POST", { text: body }));
      if (!done) return;
      text.value = "";
      say(FEEDBACK, OUTCOME[done.outcome], ["sent", "repeated"].includes(done.outcome));
      look();
    } }, el("label", { for: "handoff-text" }, "Sua resposta"), text, submit);
    const facts = [channelName(chat.channel), chat.customer_phone, chat.assigned_to ? `com ${chat.assigned_to}` : "ninguém assumiu ainda"];
    const act = (label, body, okText, confirm) => button(label, async (e) => {
      if (await run(e.currentTarget, FEEDBACK, () => send(`/api/v1/admin/handoffs/${id}`, "PATCH", body), okText)) close();
    }, "ghost", confirm);

    view.replaceChildren(...[
      el("div", { class: "team-chat-head" },
        el("div", {}, el("h2", {}, chat.customer_name), el("p", { class: "ax-sub" }, facts.filter(Boolean).join(", "))),
        button("Voltar para a lista", close)),
      chat.summary ? el("p", { class: "team-chat-summary" }, el("strong", {}, "Resumo: "), chat.summary) : null,
      box,
      chat.blocked ? el("p", { class: "ax-empty" }, chat.blocked) : form,
      chat.status === "resolved" ? null : el("div", { class: "ax-actions" },
        act("Encerrar atendimento", { status: "resolved", resolution_notes: "Atendimento concluído pela equipe." }, "Atendimento encerrado.", "A IA volta a responder este cliente."),
        chat.assigned_to ? act("Liberar para a equipe", { status: "pending" }, "Atendimento liberado.", "Outra pessoa da equipe vai poder assumir este cliente.") : null),
      el("p", { class: "ax-sub" }, "O que for respondido pelo celular da loja não aparece aqui."),
    ].filter(Boolean));
    list.hidden = true;
    view.hidden = false;
    open = { id, box, last: 0, customer: chat.customer_name };
    add(chat.messages);
  }

  A.openHandoff = (btn, id) => run(btn, FEEDBACK, () => show(id));
  setInterval(look, EVERY_MS);
})();
