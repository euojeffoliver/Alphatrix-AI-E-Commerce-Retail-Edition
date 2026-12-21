(function () {
  "use strict";

  async function apiJson(url, opts = {}) {
    const { headers: optHeaders, ...restOpts } = opts;
    const baseHeaders = restOpts.body instanceof FormData ? {} : { "Content-Type": "application/json" };
    const res = await fetch(url, {
      credentials: "same-origin",
      ...restOpts,
      headers: { ...baseHeaders, ...(optHeaders || {}) },
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data?.error?.message || data?.detail || "Falha ao processar solicitação.");
    }
    return data;
  }

  function showAlert(el, msg, isError = false) {
    if (!el) return;
    el.style.color = isError ? "var(--danger)" : "var(--success)";
    el.textContent = msg;
  }

  function triggerRecoveryDownload(btn, filename, data) {
    if (!btn) return;
    const codes = Array.isArray(data.recovery_codes) ? data.recovery_codes : [];
    const secret = data.totp_manual_secret || "";
    const content = [
      "=== ALPHATRIX — CHAVES DE RECUPERAÇÃO 2FA ===",
      `Segredo manual TOTP: ${secret}`,
      "",
      "Códigos de uso único:",
      ...codes.map((c, idx) => `${idx + 1}. ${c}`),
      "",
    ].join("\n");

    btn.onclick = () => {
      const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    };
  }

  let challengeToken = null;

  function open2FAStep(data) {
    challengeToken = data.challenge_token;
    const loginForm = document.getElementById("cp-login-form");
    const setupForm = document.getElementById("cp-setup-form");
    const tfaPanel = document.getElementById("cp-2fa-panel");
    const enrollBox = document.getElementById("cp-2fa-enroll-box");
    const qrImg = document.getElementById("cp-2fa-qr");
    const dlBtn = document.getElementById("cp-2fa-download-btn");
    const alertBox = document.getElementById("cp-login-alert");

    if (loginForm) loginForm.hidden = true;
    if (setupForm) setupForm.hidden = true;
    if (tfaPanel) tfaPanel.hidden = false;

    if (data.totp_qr_data_uri && enrollBox && qrImg) {
      qrImg.src = data.totp_qr_data_uri;
      triggerRecoveryDownload(dlBtn, "alphatrix-2fa-chaves.txt", data);
      enrollBox.hidden = false;
    }
    showAlert(alertBox, "Confirme o código 2FA do seu autenticador para continuar.", false);
  }

  document.addEventListener("DOMContentLoaded", () => {
    const alertBox = document.getElementById("cp-login-alert");
    const mpFeed = document.getElementById("cp-mp-feedback");
    const qParams = new URLSearchParams(window.location.search);
    if (qParams.get("mp") === "connected") {
      showAlert(mpFeed, "Conta Mercado Pago vinculada e pronta no Sandbox!");
    } else if (qParams.get("mp_error")) {
      showAlert(mpFeed, `Falha no login Mercado Pago: ${qParams.get("mp_error")}`, true);
    }

    document.getElementById("cp-setup-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await apiJson("/api/v1/auth/setup-admin", {
          method: "POST",
          body: JSON.stringify({
            full_name: document.getElementById("cp-setup-name").value.trim(),
            email: document.getElementById("cp-setup-email").value.trim(),
            password: document.getElementById("cp-setup-password").value,
          }),
        });
        open2FAStep(res);
      } catch (err) {
        showAlert(alertBox, err.message, true);
      }
    });

    document.getElementById("cp-login-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await apiJson("/api/v1/auth/login", {
          method: "POST",
          body: JSON.stringify({
            email: document.getElementById("cp-login-email").value.trim(),
            password: document.getElementById("cp-login-password").value,
          }),
        });
        open2FAStep(res);
      } catch (err) {
        showAlert(alertBox, err.message, true);
      }
    });

    document.getElementById("cp-2fa-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!challengeToken) return;
      try {
        await apiJson("/api/v1/auth/2fa/verify", {
          method: "POST",
          body: JSON.stringify({
            challenge_token: challengeToken,
            code: document.getElementById("cp-2fa-code").value.trim(),
          }),
        });
        window.location.reload();
      } catch (err) {
        showAlert(alertBox, err.message, true);
      }
    });

    document.getElementById("cp-mp-oauth-btn")?.addEventListener("click", async () => {
      try {
        const sbx = document.getElementById("cp-mp-sandbox-toggle")?.checked ?? true;
        const res = await apiJson(
          `/api/v1/admin/integrations/mercadopago/authorize?return_to=${encodeURIComponent("/conectar-pagamentos")}&sandbox=${sbx ? "true" : "false"}`
        );
        window.location.href = res.authorize_url;
      } catch (err) {
        showAlert(mpFeed, err.message, true);
      }
    });

    document.getElementById("cp-mp-local-sandbox-btn")?.addEventListener("click", async () => {
      try {
        await apiJson("/api/v1/admin/integrations/mercadopago/connect-sandbox", {
          method: "POST",
          body: JSON.stringify({}),
        });
        window.location.href = "/conectar-pagamentos?mp=connected";
      } catch (err) {
        showAlert(mpFeed, err.message, true);
      }
    });

    document.getElementById("cp-mp-save-settings-btn")?.addEventListener("click", async () => {
      try {
        await apiJson("/api/v1/admin/integrations/mercadopago/settings", {
          method: "PUT",
          body: JSON.stringify({
            sandbox_enabled: Boolean(document.getElementById("cp-mp-sandbox-toggle")?.checked),
            checkout_enabled: Boolean(document.getElementById("cp-mp-checkout-toggle")?.checked),
          }),
        });
        window.location.reload();
      } catch (err) {
        showAlert(mpFeed, err.message, true);
      }
    });

    document.getElementById("cp-mp-disconnect-btn")?.addEventListener("click", async () => {
      try {
        await apiJson("/api/v1/admin/integrations/mercadopago/disconnect", { method: "POST" });
        window.location.reload();
      } catch (err) {
        showAlert(mpFeed, err.message, true);
      }
    });

    document.getElementById("cp-mp-token-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await apiJson("/api/v1/admin/integrations/mercadopago/connect-token", {
          method: "POST",
          body: JSON.stringify({
            access_token: document.getElementById("cp-mp-access-token").value.trim(),
            webhook_secret: document.getElementById("cp-mp-webhook-secret")?.value?.trim() || null,
            sandbox_enabled: true,
          }),
        });
        window.location.href = "/conectar-pagamentos?mp=connected";
      } catch (err) {
        showAlert(mpFeed, err.message, true);
      }
    });
  });
})();