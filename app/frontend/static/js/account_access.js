/* Entrar em etapas (e-mail, senha e codigo), criar conta, senha esquecida e confirmacao do WhatsApp. */
(function () {
  "use strict";
  const root = document.getElementById("account-access");
  if (!root) return;

  const byId = (id) => document.getElementById(id);
  const step = (name) => root.querySelector(`[data-step="${name}"]`);
  const PANEL_ROLES = new Set(["admin", "company_admin", "super_admin", "staff"]);
  // flow: login | signin (codigo do cliente) | fix (corrigir o numero) | forgot (senha esquecida) | phone (confirmar depois de entrar)
  const state = { email: "", flow: "login", token: null, current: root.dataset.start, back: "email" };
  let resendTimer = null;

  async function api(path, body) {
    const resp = await fetch(`/api/v1${path}`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.ok) return data;
    const error = new Error(data?.error?.message || "Não deu certo agora. Tente de novo em instantes.");
    error.status = resp.status;
    throw error;
  }

  function show(name) {
    if (name === "support" && state.current !== "support") state.back = state.current;
    const target = name === "back" ? state.back : name;
    root.querySelectorAll(".aa-step").forEach((el) => {
      el.hidden = el.dataset.step !== target;
    });
    state.current = target;
    byId("aa-notice").hidden = true;
    const box = step(target);
    (box.querySelector("input:not([hidden])") || box.querySelector("h1")).focus();
  }

  /** Janela de erro; depois do OK, volta para a etapa pedida. */
  function fail(message, backTo) {
    const dialog = byId("aa-error");
    byId("aa-error-text").textContent = message;
    dialog.addEventListener("close", () => {
      if (backTo) show(backTo);
      else step(state.current).querySelector("input:not([hidden])")?.focus();
    }, { once: true });
    dialog.showModal();
  }

  function notice(text) {
    const box = byId("aa-notice");
    box.textContent = text;
    box.hidden = false;
  }

  function restart(text) {
    state.flow = "login";
    state.token = null;
    root.querySelectorAll('input[type="password"], #auth-2fa-code, #aa-code').forEach((el) => { el.value = ""; });
    show("email");
    if (text) notice(text);
  }

  function saveRecoveryKeys(res) {
    const lines = [
      "Chaves de recuperação do 2FA",
      `Chave para digitar no aplicativo: ${res.totp_manual_secret}`,
      "",
      "Cada código abaixo serve uma vez, no lugar do código do aplicativo:",
      ...(res.recovery_codes || []),
      "",
    ];
    const url = URL.createObjectURL(new Blob([lines.join("\n")], { type: "text/plain;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "chaves-2fa.txt";
    link.click();
    URL.revokeObjectURL(url);
  }

  /** Resposta do login, do cadastro e da senha recriada: abre a proxima etapa ou entra de vez. */
  function openSecondFactor(res) {
    if (res.access_token) {
      finish();
      return;
    }
    if (res.second_factor === "whatsapp" || res.second_factor === "email") {
      state.flow = "signin";
      state.token = res.challenge_token;
      openCode(res.message, res.resend_after, res.second_factor === "email" ? "Código do e-mail" : undefined);
      byId("aa-fix-phone").hidden = !res.can_correct_phone;
      return;
    }
    const enroll = Boolean(res.enrollment_required);
    state.token = res.challenge_token;
    step("twofa").querySelector("[data-twofa-title]").textContent = enroll ? "Ative o 2FA" : "Código do 2FA";
    byId("auth-2fa-enroll-box").hidden = !enroll;
    byId("auth-2fa-code").value = "";
    if (enroll) {
      byId("auth-2fa-qr").src = res.totp_qr_data_uri;
      byId("auth-2fa-download-codes-btn").onclick = () => saveRecoveryKeys(res);
    }
    show("twofa");
  }

  function countdown(seconds) {
    const button = byId("aa-resend");
    clearInterval(resendTimer);
    let left = seconds;
    const paint = () => {
      button.disabled = left > 0;
      button.textContent = left > 0 ? `Enviar de novo em ${left} s` : "Enviar de novo";
      if (left <= 0) clearInterval(resendTimer);
      left -= 1;
    };
    paint();
    resendTimer = setInterval(paint, 1000);
  }

  function openCode(text, seconds, title = "Código do WhatsApp") {
    step("code").querySelector("[data-code-title]").textContent = title;
    byId("aa-fix-phone").hidden = true;
    step("code").querySelector("[data-code-text]").textContent = text;
    byId("aa-code").value = "";
    byId("aa-code-support").hidden = state.flow === "phone";
    show("code");
    countdown(seconds);
  }

  const finish = () => window.location.assign(root.dataset.next || "/");
  const allowSkip = (on) => root.querySelectorAll("[data-skip-phone]").forEach((el) => { el.hidden = !on; });

  async function sendPhoneCode(path, body) {
    try {
      const res = await api(path, body);
      if (!res.sent) {
        // A loja esta sem WhatsApp: a compra nao pode ficar presa por isso
        allowSkip(true);
        fail("Não conseguimos enviar o código agora. Você pode continuar e confirmar no próximo acesso.");
        return;
      }
      openCode(`Enviamos um código para o número de ${res.phone}. Ele vale por 10 minutos.`, res.resend_after);
    } catch (err) {
      if (err.status === 429 || /suporte/i.test(err.message)) allowSkip(true);
      throw err;
    }
  }

  const submit = {
    email() {
      state.email = byId("login-email").value.trim();
      state.flow = "login";
      root.querySelectorAll("[data-email]").forEach((el) => { el.textContent = state.email; });
      root.querySelectorAll("[data-email-value]").forEach((el) => { el.value = state.email; });
      byId("login-password").value = "";
      show("password");
    },
    async password() {
      let res;
      try {
        res = await api("/auth/login", { email: state.email, password: byId("login-password").value });
      } catch (err) {
        byId("login-password").value = "";
        fail(err.message, "email");
        return;
      }
      if (root.dataset.panel && !PANEL_ROLES.has(res.user?.role)) {
        await api("/auth/logout").catch(() => {});
        fail("Esta conta não tem acesso ao painel.", "email");
        return;
      }
      if (res.new_password_token) {
        state.flow = "reset";
        state.token = res.new_password_token;
        show("newpassword");
        return;
      }
      openSecondFactor(res);
    },
    async twofa() {
      const code = byId("auth-2fa-code").value.trim();
      if (state.flow === "forgot") {
        const res = await api("/auth/forgot/2fa", { token: state.token, code });
        state.token = res.token;
        show("newpassword");
        return;
      }
      const res = await api("/auth/2fa/verify", { challenge_token: state.token, code });
      if (!res.phone_required) {
        finish();
        return;
      }
      state.flow = "phone";
      byId("aa-phone").required = !res.phone_hint;
      byId("aa-phone-hint").textContent = res.phone_hint
        ? `Deixe em branco para usar o número do cadastro, de ${res.phone_hint}.`
        : "O número fica cifrado no nosso banco.";
      show("phone");
    },
    async code() {
      const code = byId("aa-code").value;
      if (state.flow === "phone") {
        await api("/account/phone/confirm", { code });
        finish();
        return;
      }
      if (state.flow === "signin") {
        await api("/auth/2fa/verify", { challenge_token: state.token, code });
        finish();
        return;
      }
      const res = await api("/auth/forgot/code", { token: state.token, code });
      state.token = res.token;
      if (res.needs_2fa) openSecondFactor({ challenge_token: res.token });
      else show("newpassword");
    },
    async newpassword() {
      const password = byId("aa-new-password").value;
      if (password !== byId("aa-new-password-2").value) throw new Error("As duas senhas estão diferentes.");
      const body = { token: state.token, new_password: password };
      if (state.flow === "forgot") {
        const res = await api("/auth/forgot/password", body);
        restart(res.message);
        return;
      }
      openSecondFactor(await api("/auth/access-reset", body));
    },
    async phone() {
      const phone = byId("aa-phone").value.trim();
      if (state.flow === "fix") openSecondFactor(await resendSignIn({ phone }));
      else await sendPhoneCode("/account/phone", phone ? { phone } : {});
    },
    async register() {
      const setup = Boolean(root.dataset.setup);
      openSecondFactor(
        await api(setup ? "/auth/setup-admin" : "/auth/register", {
          full_name: byId("reg-name").value,
          email: byId("reg-email").value,
          password: byId("reg-password").value,
          ...(setup ? { setup_code: byId("reg-setup-code")?.value } : { phone: byId("reg-phone").value }),
        })
      );
    },
  };

  const resendSignIn = (extra) => api("/auth/2fa/resend", { challenge_token: state.token, ...extra });

  function fixPhone() {
    state.flow = "fix";
    byId("aa-phone").required = true;
    byId("aa-phone").value = "";
    byId("aa-phone-hint").textContent = "Vamos mandar o código para este número.";
    show("phone");
  }

  async function resend() {
    if (state.flow === "phone") await sendPhoneCode("/account/phone/resend");
    else if (state.flow === "signin") openSecondFactor(await resendSignIn());
    else await startForgot();
  }

  async function startForgot() {
    const res = await api("/auth/forgot", { email: state.email });
    state.flow = "forgot";
    state.token = res.token;
    openCode(res.message, res.resend_after);
  }

  /** Trava o botao enquanto espera; prazo vencido volta ao comeco. */
  async function guard(button, action) {
    button.disabled = true;
    try {
      await action();
      // "Enviar de novo" fica por conta da contagem
      if (button.id !== "aa-resend") button.disabled = false;
    } catch (err) {
      button.disabled = false;
      fail(err.message, /prazo acabou|expirad/i.test(err.message) ? "email" : null);
    }
  }

  root.querySelectorAll("form.aa-step").forEach((form) => {
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      guard(form.querySelector('[type="submit"]'), async () => submit[form.dataset.step]());
    });
  });
  root.addEventListener("click", (e) => {
    const go = e.target.closest("[data-go]");
    if (go) show(go.dataset.go);
    if (e.target.closest("[data-skip-phone]")) finish();
  });
  byId("forgot-start-btn").addEventListener("click", (e) => guard(e.currentTarget, startForgot));
  byId("aa-resend").addEventListener("click", (e) => guard(e.currentTarget, resend));
  byId("aa-fix-phone").addEventListener("click", fixPhone);
})();
