/* Aba Personalizacao, Chat do site: o que o atendimento da loja oferece ao cliente. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  const form = document.getElementById("site-chat-form");
  if (!A?.ui || !form) return;
  const { run, send, onTab } = A.ui;
  const API = "/api/v1/admin/website/chat";
  const FEEDBACK = "site-chat-feedback";
  const field = (name) => form.elements[name];
  const extras = ["read_image", "read_audio", "offer"];
  const waits = ["read_wait", "reply_wait", "offer_minutes"];

  /** Com o chat desligado, o resto continua guardado, mas nao vale. */
  function sync() {
    extras.forEach((name) => { field(name).disabled = !field("enabled").checked; });
    ["read_wait", "reply_wait"].forEach((name) => { field(name).disabled = !field("enabled").checked; });
    field("offer_minutes").disabled = !field("enabled").checked || !field("offer").checked;
  }

  function render(options) {
    ["enabled", ...extras].forEach((name) => { field(name).checked = options[name]; });
    waits.forEach((name) => { field(name).value = String(options[name]); });
    sync();
  }

  form.addEventListener("change", sync);
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(["enabled", ...extras].map((name) => [name, field(name).checked]));
    waits.forEach((name) => { body[name] = Number(field(name).value); });
    const saved = await run(e.submitter, FEEDBACK, () => send(API, "PUT", body), "Chat do site salvo.");
    if (saved) render(saved);
  });

  A.modules.siteChat = onTab("website", async () => {
    const options = await run(null, FEEDBACK, () => A.adminApi(API));
    if (options) render(options);
  });
})();
