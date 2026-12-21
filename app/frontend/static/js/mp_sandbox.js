(function () {
  "use strict";

  document.addEventListener("DOMContentLoaded", () => {
    const actionsEl = document.getElementById("mp-sandbox-actions");
    const feedbackEl = document.getElementById("mp-sandbox-feedback");
    if (!actionsEl) return;

    const orderNumber = actionsEl.dataset.orderNumber;
    const buttons = actionsEl.querySelectorAll(".js-mp-sim-btn");

    buttons.forEach((btn) => {
      btn.addEventListener("click", async () => {
        const decision = btn.dataset.decision || "approved";
        const method = btn.dataset.method || "pix";
        buttons.forEach((b) => {
          b.disabled = true;
        });
        if (feedbackEl) {
          feedbackEl.innerHTML = "";
          const info = document.createElement("div");
          info.className = "alert alert-info";
          info.textContent = "Processando resposta do Mercado Pago Sandbox...";
          feedbackEl.appendChild(info);
        }

        try {
          const res = await fetch(
            `/api/v1/orders/${encodeURIComponent(orderNumber)}/mercadopago/simulate`,
            {
              method: "POST",
              credentials: "same-origin",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ decision, payment_method: method }),
            }
          );
          const data = await res.json().catch(() => ({}));
          if (!res.ok) {
            throw new Error(data?.error?.message || data?.detail || "Falha ao simular pagamento.");
          }
          const resultFlag = decision === "approved" ? "success" : "failure";
          window.location.href = `/pedidos?mp_order=${encodeURIComponent(orderNumber)}&mp_result=${resultFlag}`;
        } catch (err) {
          if (feedbackEl) {
            feedbackEl.innerHTML = "";
            const errBox = document.createElement("div");
            errBox.className = "alert alert-error";
            errBox.textContent = err.message;
            feedbackEl.appendChild(errBox);
          }
          buttons.forEach((b) => {
            b.disabled = false;
          });
        }
      });
    });
  });
})();