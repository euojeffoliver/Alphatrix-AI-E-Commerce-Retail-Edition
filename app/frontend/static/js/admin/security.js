/* Seguranca e sistema: tranca por 2FA e Redefinir o acesso de uma pessoa. So o ADM recebe esta tela. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  const box = document.getElementById("security-open");
  if (!A || !box) return;
  const { el, button, table, fill, say, run, send, onTab } = A.ui;
  const API = "/api/v1/admin/accounts";
  const byId = (id) => document.getElementById(id);
  const ROLES = { admin: "Administrador", company_admin: "Administrador", super_admin: "Super administrador", staff: "Funcionário", customer: "Cliente" };
  let page = 1;
  let lockTimer = null;

  function setLocked(locked, secondsLeft = 0) {
    byId("security-locked").hidden = !locked;
    box.hidden = locked;
    clearTimeout(lockTimer);
    if (locked) {
      // Nada do que estava aberto fica na pagina
      fill("accounts-list");
      fill("system-health");
      document.dispatchEvent(new CustomEvent("admin:security-closed"));
      byId("reset-dialog").close();
      return;
    }
    lockTimer = setTimeout(() => {
      setLocked(true);
      say("security-lock-feedback", "O tempo acabou. Digite um código novo para continuar.");
    }, secondsLeft * 1000);
    loadAccounts();
    document.dispatchEvent(new CustomEvent("admin:security-open"));
  }

  async function checkLock() {
    const state = await run(null, "security-lock-feedback", () => A.adminApi(`${API}/lock`));
    setLocked(!state?.unlocked, state?.seconds_left);
  }

  function unlock(e) {
    e.preventDefault();
    const input = byId("security-unlock-code");
    return run(e.submitter, "security-lock-feedback", async () => {
      const state = await send(`${API}/unlock`, "POST", { code: input.value.trim() });
      input.value = "";
      setLocked(false, state.seconds_left);
    });
  }

  // Lista
  function situation(account) {
    if (!account.active) return "Desativada";
    if (account.waiting_reset) return "Aguardando criar senha nova";
    if (!account.uses_app) return "Entra com código no WhatsApp";
    return account.two_factor ? "2FA ativo" : "Sem 2FA";
  }

  function phoneText(account) {
    if (!account.phone) return "Sem número";
    return account.phone_verified ? account.phone : `${account.phone}, não confirmado`;
  }

  async function loadAccounts() {
    const query = new URLSearchParams({ group: byId("accounts-group").value, search: byId("accounts-search").value.trim(), page });
    await run(null, "accounts-feedback", async () => {
      const data = await A.adminApi(`${API}?${query}`);
      fill(
        "accounts-list",
        table(
          ["Pessoa", "Perfil", "WhatsApp", "Situação", "Ação"],
          data.items.map((account) => [
            el("div", {}, el("strong", {}, account.name), el("br"), account.email),
            ROLES[account.role] || account.role,
            phoneText(account),
            situation(account),
            account.is_me
              ? "Sua conta: veja Meu 2FA, abaixo"
              : account.active
                ? el("button", { type: "button", class: "admin-btn admin-btn-ghost", "aria-label": `Redefinir o acesso de ${account.name}`, onclick: () => openReset(account) }, "Redefinir")
                : null,
          ]),
          "Ninguém encontrado."
        )
      );
      byId("accounts-prev").hidden = page === 1;
      byId("accounts-next").hidden = !data.has_more;
    });
  }

  const turnPage = (step) => {
    page += step;
    return loadAccounts();
  };

  // Redefinir
  function openReset(account) {
    const newPhone = el("input", { type: "tel", id: "reset-phone", class: "admin-input", maxlength: "20", placeholder: "(11) 98888-7777" });
    const code = el("input", { type: "text", id: "reset-code", class: "admin-input", required: true, minlength: "6", maxlength: "24", autocomplete: "one-time-code", placeholder: "000000" });
    const checked = el("input", { type: "checkbox", id: "reset-checked", required: true });
    const staffAdmin = account.role !== "staff" && account.role !== "customer";
    const showPhone = account.phone
      ? button("Ver número", async (e) => {
          const data = await run(e.currentTarget, "reset-feedback", () => A.adminApi(`${API}/${account.id}/phone`));
          if (data) showPhone.replaceWith(el("strong", {}, `+${data.phone}`));
        })
      : null;
    const submit = async (e) => {
      e.preventDefault();
      const result = await run(e.submitter, "reset-feedback", () =>
        send(`${API}/${account.id}/reset`, "POST", {
          code: code.value.trim(),
          identity_checked: checked.checked,
          ...(newPhone.value.trim() ? { new_phone: newPhone.value.trim() } : {}),
        })
      );
      code.value = "";
      if (result) showResult(account, result);
    };
    fill(
      "reset-body",
      el("h2", { id: "reset-title", class: "admin-card-title" }, `Redefinir o acesso de ${account.name}`),
      el("p", {}, "A senha e o 2FA de agora deixam de funcionar, e a pessoa sai de todos os aparelhos."),
      el("p", {}, `No próximo acesso ela digita o e-mail, usa o código no lugar da senha e cria uma senha nova${account.role === "customer" ? "." : ". Depois, lê um QR Code novo."}`),
      el("h3", {}, "Antes, confirme quem é"),
      el(
        "ul",
        {},
        el("li", {}, "Ligue você para o número do cadastro. Não confie em quem só mandou mensagem. ", showPhone),
        el("li", {}, account.role === "customer" ? "Pergunte algo do último pedido." : "Confirme com o responsável pela equipe."),
        el("li", {}, "Se a pessoa trocou de número, peça um documento com foto.")
      ),
      el(
        "form",
        { class: "ax-form", onsubmit: submit, "data-confirm": `${account.name} sai de todos os aparelhos e precisa criar um acesso novo.` },
        staffAdmin
          ? el("p", {}, "Conta de administrador: o código aparece aqui na tela, e você entrega em mãos.")
          : el("label", { for: "reset-phone" }, account.phone ? `WhatsApp novo, só se ela trocou de número (hoje é o de ${account.phone})` : "WhatsApp da pessoa, com DDD (opcional)", newPhone),
        el("label", { class: "ax-check", for: "reset-checked" }, checked, " Confirmei que é a própria pessoa"),
        el("label", { for: "reset-code" }, "Seu código do 2FA", code),
        el("p", { class: "admin-card-sub" }, "Se acabou de usar um código para abrir esta tela, espere o próximo aparecer."),
        el("div", { id: "reset-feedback", class: "ax-feedback" }),
        el("button", { type: "submit", class: "admin-btn admin-btn-danger" }, "Redefinir acesso")
      )
    );
    byId("reset-dialog").showModal();
  }

  function showResult(account, result) {
    const minutes = `Vale por ${result.expires_minutes} minutos e funciona uma vez.`;
    const title = el("h2", { id: "reset-title", class: "admin-card-title", tabindex: "-1" }, "Acesso redefinido");
    if (result.sent) {
      fill("reset-body", title, el("p", {}, `O código foi para o WhatsApp de ${result.phone}. ${minutes}`));
    } else {
      const spaced = `${result.code.slice(0, 3)} ${result.code.slice(3)}`;
      const copy = button("Copiar código", async () => {
        await navigator.clipboard.writeText(result.code);
        copy.textContent = "Copiado";
      });
      fill(
        "reset-body",
        title,
        el("p", {}, result.phone ? "O WhatsApp da loja não enviou o código. Passe por ligação para o número do cadastro ou em pessoa." : "Passe este código por ligação ou em pessoa."),
        el("p", { class: "ax-code" }, spaced),
        copy,
        el("p", {}, `${minutes} Ele não aparece de novo depois que você fechar.`)
      );
    }
    byId("reset-body").append(el("p", {}, "Avise a pessoa: na entrada, ela digita este código no lugar da senha. A tela de entrada não explica isso, por segurança."));
    title.focus();
    say("accounts-feedback", `Acesso de ${account.name} redefinido.`);
    loadAccounts();
  }

  A.modules.security = {
    init() {
      byId("security-unlock-form").addEventListener("submit", unlock);
      // O botao Bloquear do topo e um so para todas as abas (admin.js)
      document.addEventListener("admin:settings-closed", () => setLocked(true));
      byId("accounts-filter").addEventListener("submit", (e) => {
        e.preventDefault();
        page = 1;
        loadAccounts();
      });
      byId("accounts-group").addEventListener("change", () => {
        page = 1;
        loadAccounts();
      });
      byId("accounts-prev").addEventListener("click", () => turnPage(-1));
      byId("accounts-next").addEventListener("click", () => turnPage(1));
      byId("reset-close").addEventListener("click", () => byId("reset-dialog").close());
      // O codigo mostrado uma vez some junto com a janela
      byId("reset-dialog").addEventListener("close", () => fill("reset-body"));
    },
    ...onTab("settings", checkLock),
  };
})();
