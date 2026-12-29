/* API oficial do WhatsApp: conta da Meta, endereco de recebimento e canal dos avisos. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.ui || !document.getElementById("wa-cloud-card")) return;
  const { el, fill, run, send, onTab, conversation } = A.ui;
  const API = "/api/v1/admin/integrations/whatsapp-cloud";
  const FEEDBACK = "wa-cloud-feedback";
  const byId = (id) => document.getElementById(id);
  const value = (id) => byId(id).value.trim();
  let current = null;

  function render(s) {
    current = s;
    const label = s.enabled ? "Ligada" : s.configured ? "Desligada" : "Não configurada";
    byId("wa-cloud-pill").className = `status-pill ${s.enabled ? "approved" : "pickup"}`;
    byId("wa-cloud-pill").textContent = label;
    const line = (name, text) => (text ? el("div", { class: "ax-line" }, el("span", {}, name), el("strong", {}, text)) : null);
    const fromPanel = s.source === "panel";
    fill(
      "wa-cloud-status",
      line("Número", [s.display_phone, s.verified_name].filter(Boolean).join(", ")),
      line("Token", s.token_masked),
      s.source === "env" ? el("p", { class: "ax-note" }, "Conta configurada no arquivo .env do servidor. Para gerenciar por aqui, conecte de novo.") : null,
      fromPanel && !s.subscribed
        ? el("p", { class: "ax-note" }, "Os dados estão certos, mas a Meta não confirmou a inscrição para entregar mensagens. Confira as permissões do token e salve de novo.")
        : null
    );
    byId("wa-cloud-connect").open = !s.configured;
    byId("wa-cloud-options").hidden = !s.configured;
    byId("wa-cloud-webhook").value = s.webhook_url;
    byId("wa-cloud-verify").value = s.verify_token || "Definido no arquivo .env";
    byId("wa-cloud-https").hidden = s.webhook_url.startsWith("https://");
    conversation.fill("wa-cloud", s.conversation);
    byId("wa-cloud-channel").value = s.notices_channel;
    byId("wa-cloud-suggested").textContent = s.suggested_template;
    byId("wa-cloud-template").value = s.template_name;
    byId("wa-cloud-language").value = s.template_language;
    byId("wa-cloud-toggle").hidden = !fromPanel;
    byId("wa-cloud-toggle-label").hidden = s.enabled;
    byId("wa-cloud-toggle-code").required = !s.enabled;
    byId("wa-cloud-toggle-btn").textContent = s.enabled ? "Desligar API oficial" : "Ligar API oficial";
    byId("wa-cloud-toggle-btn").className = `admin-btn admin-btn-${s.enabled ? "danger" : "primary"}`;
  }

  function onSubmit(id, action) {
    byId(id).addEventListener("submit", (e) => {
      e.preventDefault();
      action(e);
    });
  }

  async function save(e, call, okText) {
    const next = await run(e.submitter, FEEDBACK, call, okText);
    if (next) render(next);
    byId(FEEDBACK).scrollIntoView({ block: "nearest" });
    return next;
  }

  A.modules.whatsappCloud = {
    init() {
      onSubmit("wa-cloud-form", async (e) => {
        const saved = await save(e, () =>
          send(API, "PUT", {
            phone_number_id: value("wa-cloud-phone-id"), waba_id: value("wa-cloud-waba-id"),
            token: value("wa-cloud-token"), app_secret: value("wa-cloud-secret"), code: value("wa-cloud-code"),
          }), "Conta conferida com a Meta e salva.");
        if (saved) byId("wa-cloud-form").reset();
      });
      onSubmit("wa-cloud-ai-form", (e) =>
        save(e, () => send(`${API}/conversation`, "PUT", conversation.read("wa-cloud")), "Atendimento salvo.")
      );
      onSubmit("wa-cloud-notices", (e) =>
        save(e, () =>
          send(`${API}/notices`, "PUT", {
            notices_channel: value("wa-cloud-channel"), template_name: value("wa-cloud-template"), template_language: value("wa-cloud-language"),
          }), "Avisos salvos.")
      );
      onSubmit("wa-cloud-test", (e) =>
        run(e.submitter, FEEDBACK, () => send(`${API}/test`, "POST", { phone: value("wa-cloud-test-phone") }), "A Meta aceitou a mensagem. Confira no celular.")
      );
      onSubmit("wa-cloud-toggle", async (e) => {
        const enabled = !current.enabled;
        await save(e, () => send(`${API}/enabled`, "POST", { enabled, ...(enabled ? { code: value("wa-cloud-toggle-code") } : {}) }),
          enabled ? "API oficial ligada." : "API oficial desligada.");
        byId("wa-cloud-toggle-code").value = "";
      });
    },
    ...onTab("integrations", () => run(null, FEEDBACK, async () => render(await A.adminApi(API)))),
  };
})();
