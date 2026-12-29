/* Nucleo compartilhado e bootstrap do painel administrativo ALPHATRIX (login 2FA, HTTP, voz e abas).
 * Os modulos de dominio ficam em /static/js/admin/{dashboard,rag,operations,integrations,catalog,website}.js.
 */
(function () {
  "use strict";

  function extractAdminErrorMessage(data, fallback) {
    const baseMsg = data?.error?.message || data?.detail || fallback;
    const errList = data?.error?.details?.errors;
    if (Array.isArray(errList) && errList.length > 0 && baseMsg === "Request validation failed") {
      const reasons = errList.map((item) => {
        const fld = item.field || (Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : "campo");
        return `${fld}: ${item.msg || "valor inválido"}`;
      });
      return `Erro de validação — ${reasons.join(" | ")}`;
    }
    return baseMsg;
  }

  async function adminApi(url, options = {}) {
    const { headers: optHeaders, ...restOptions } = options;
    const baseHeaders = restOptions.body instanceof FormData ? {} : { "Content-Type": "application/json" };
    const resp = await fetch(url, {
      credentials: "same-origin",
      ...restOptions,
      headers: { ...baseHeaders, ...(optHeaders || {}) },
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      if (data?.error?.details?.code === "WEBSITE_2FA_REQUIRED") document.dispatchEvent(new CustomEvent("admin:door-closed"));
      const err = new Error(extractAdminErrorMessage(data, `HTTP ${resp.status}`));
      err.status = resp.status;
      err.details = data?.error?.details;
      throw err;
    }
    return data;
  }

  /** Liga um campo de estoque ao saldo que a tela mostrou, para enviar so a diferenca. */
  function trackStock(input, seen) {
    const show = (quantity) => {
      stock.seen = Number(quantity);
      stock.unsure = false;
      input.value = String(stock.seen);
    };
    const stock = { input, show, seen: Number(seen), unsure: false, busy: false };
    return stock;
  }

  /**
   * Salva um produto que ja existe. O estoque vai como diferenca (+5, -2): o servidor soma no saldo
   * do momento e nenhuma venda feita com a tela aberta se perde. Devolve o produto e um aviso.
   */
  async function saveProduct(productId, values, stock) {
    const url = `/api/v1/admin/website/products/${productId}`;
    if (stock.busy) throw new Error("Aguarde, o produto ainda está sendo salvo.");
    stock.busy = true;
    try {
      if (stock.unsure) {
        stock.show((await adminApi(url)).inventory.sellable_quantity);
        throw new Error("Este é o estoque atual. Confira o número e salve de novo.");
      }
      const wanted = Math.max(0, Number(stock.input.value || 0));
      const change = wanted - stock.seen;
      let product;
      try {
        product = await adminApi(url, {
          method: "PUT",
          body: JSON.stringify(change ? { ...values, stock_change: change } : values),
        });
      } catch (err) {
        if (err.details?.sellable_quantity !== undefined) stock.show(err.details.sellable_quantity);
        // Sem resposta clara nao da para saber se gravou: relê o saldo antes de somar outra vez
        else if (change && (!err.status || err.status >= 500)) {
          stock.unsure = true;
          throw new Error("Não deu para confirmar se salvou. Clique em salvar de novo para ver o estoque atual.");
        }
        throw err;
      }
      const now = Number(product.inventory.sellable_quantity);
      stock.show(now);
      const note = now === wanted ? "" : ` O estoque mudou enquanto a tela estava aberta. Agora há ${now} unidade(s).`;
      return { product, note };
    } finally {
      stock.busy = false;
    }
  }

  function triggerRecoveryFileDownload(btn, filename, res) {
    if (!btn) return;
    const lines = [
      "ALPHATRIX AI Commerce - Backup 2FA",
      "Guarde este arquivo em local seguro. Nenhuma chave é exibida na tela.",
      res?.totp_manual_secret ? `Chave secreta (TOTP): ${res.totp_manual_secret}` : "",
      "",
      "Códigos de recuperação. Cada um serve uma vez, no lugar do código do aplicativo:",
      ...(res?.recovery_codes || []),
    ].filter((line, idx) => idx === 3 || Boolean(line));

    btn.onclick = () => {
      const blob = new Blob([lines.join("\n") + "\n"], { type: "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
    };
  }

  /** Resultado de uma acao, na linha de aviso do cartao. */
  function note(id, text, color = "var(--success)") {
    const box = document.getElementById(id);
    if (!box) return;
    box.style.color = color;
    box.textContent = text;
  }

  function renderTableMessage(tbody, message, colorVar, columns = 5) {
    tbody.textContent = "";
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = columns;
    td.style.color = colorVar;
    td.textContent = message;
    tr.appendChild(td);
    tbody.appendChild(tr);
  }

  function renderConsoleBox(container, message, colorVar = null) {
    container.textContent = "";
    const box = document.createElement("div");
    box.className = "rag-output-box";
    if (colorVar) box.style.color = colorVar;
    box.textContent = message;
    container.appendChild(box);
  }

  const SVG_NS = "http://www.w3.org/2000/svg";
  function svgEl(tag, attrs = {}) {
    const el = document.createElementNS(SVG_NS, tag);
    Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, String(v)));
    return el;
  }

  function formatBRL(val) {
    return Number(val || 0).toLocaleString("pt-BR", {
      style: "currency",
      currency: "BRL",
    });
  }

  function formatCompactBRL(val) {
    const n = Number(val || 0);
    if (n >= 1000) return `R$ ${(n / 1000).toFixed(1).replace(".", ",")}k`;
    return `R$ ${Math.round(n)}`;
  }

  const modules = {};

  async function refreshAll() {
    const loaders = Object.values(modules)
      .map((mod) => (typeof mod?.load === "function" ? mod.load() : null))
      .filter(Boolean);
    await Promise.all(loaders);
  }

  /** Reduz a foto antes do envio, para a loja abrir rapido. Se o navegador nao abrir o arquivo, vai o original. */
  async function shrinkPhoto(file) {
    const MAX_SIDE = 1600;
    try {
      const bitmap = await createImageBitmap(file, { imageOrientation: "from-image" });
      const scale = Math.min(1, MAX_SIDE / Math.max(bitmap.width, bitmap.height));
      if (scale === 1 && file.size < 300_000) return file;
      const canvas = document.createElement("canvas");
      canvas.width = Math.round(bitmap.width * scale);
      canvas.height = Math.round(bitmap.height * scale);
      canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      // JPG nao guarda transparencia: PNG e WebP seguem em WebP (ou PNG, onde o navegador nao grava WebP)
      const type = file.type === "image/jpeg" ? "image/jpeg" : "image/webp";
      const blob = await new Promise((done) => canvas.toBlob(done, type, 0.88));
      if (!blob || blob.size >= file.size) return file;
      return new File([blob], `foto.${blob.type.split("/")[1]}`, { type: blob.type });
    } catch {
      return file;
    }
  }

  // Namespace compartilhado consumido pelos modulos de dominio em /static/js/admin/*.js
  window.AlphatrixAdmin = {
    adminApi,
    trackStock,
    saveProduct,
    shrinkPhoto,
    extractAdminErrorMessage,
    triggerRecoveryFileDownload,
    note,
    renderTableMessage,
    renderConsoleBox,
    svgEl,
    formatBRL,
    formatCompactBRL,
    modules,
    refreshAll,
  };

  /** Porta de Configuracoes: pede o 2FA uma vez e fecha sozinha. Quem protege de verdade e o servidor. */
  function initSettingsDoor(show) {
    const API = "/api/v1/admin/website/branding";
    const form = document.getElementById("settings-door-form");
    if (!form) return { exists: false, enter: show, leave: show };
    const { run, say, send } = window.AlphatrixAdmin.ui;
    const FEEDBACK = "settings-door-feedback";
    const input = document.getElementById("settings-door-code");
    const DOOR = { parent: "settings", panel: "settings-door" };
    let wanted = null;
    let isOpen = false;
    let timer = null;

    function open(secondsLeft) {
      isOpen = true;
      clearTimeout(timer);
      timer = setTimeout(() => close("O tempo acabou. Digite um código novo para continuar."), secondsLeft * 1000);
      document.dispatchEvent(new CustomEvent("admin:settings-open"));
    }

    function close(message) {
      if (!isOpen) return;
      isOpen = false;
      clearTimeout(timer);
      document.dispatchEvent(new CustomEvent("admin:settings-closed"));
      if (!wanted) return;
      document.querySelectorAll("dialog[open]").forEach((dialog) => dialog.close());
      show(DOOR);
      say(FEEDBACK, message);
      input.focus();
    }

    async function enter(route) {
      wanted = route;
      if (isOpen) return show(route);
      const state = await adminApi(`${API}/status`).catch(() => null);
      // A pessoa pode ter clicado em outra aba enquanto o servidor respondia
      if (wanted !== route) return undefined;
      if (state?.unlocked) {
        open(state.ttl_remaining_seconds);
        return show(route);
      }
      show(DOOR);
      return input.focus();
    }

    form.addEventListener("submit", (e) => {
      e.preventDefault();
      run(e.submitter, FEEDBACK, async () => {
        const state = await send(`${API}/unlock-2fa`, "POST", { code: input.value.trim() });
        input.value = "";
        open(state.expires_in_seconds);
        if (wanted) show(wanted);
      });
    });
    // Um clique tranca tudo: as Configuracoes e, para o ADM, tambem Seguranca e sistema
    async function lock(e) {
      const button = e.currentTarget;
      const doors = [`${API}/lock-2fa`];
      if (document.getElementById("security-open")) doors.push("/api/v1/admin/accounts/lock");
      button.disabled = true;
      const results = await Promise.allSettled(doors.map((url) => adminApi(url, { method: "POST" })));
      button.disabled = false;
      const locked = results.every((result) => result.status === "fulfilled");
      close(locked ? "Configurações bloqueadas." : "A tela fechou, mas o servidor não confirmou o bloqueio. Abra Configurações e clique em Bloquear de novo.");
    }
    document.querySelectorAll("[data-settings-lock]").forEach((button) => button.addEventListener("click", lock));
    document.addEventListener("admin:door-closed", () => close("Digite o código do 2FA para continuar."));
    return { exists: true, enter, leave: (route) => { wanted = null; show(route); } };
  }

  // Alternancia hierarquica entre abas principais e sub-abas (Gestao de Estoque e Configuracoes)
  function initAdminTabs() {
    const tabBtns = document.querySelectorAll(".admin-tabs-bar [data-admin-tab]");
    const panels = document.querySelectorAll("[data-tab-panel]");
    const stockSubBar = document.getElementById("stock-subtabs-bar");
    const settingsSubBar = document.getElementById("settings-subtabs-bar");
    const subTabBtns = document.querySelectorAll("[data-admin-subtab]");
    if (!tabBtns.length || !panels.length) return;

    const tabRouteMap = {
      dashboard: { parent: "dashboard", panel: "dashboard" },
      stock: { parent: "stock", panel: "products" },
      products: { parent: "stock", panel: "products" },
      vectors: { parent: "stock", panel: "vectors" },
      restock: { parent: "stock", panel: "restock" },
      campaigns: { parent: "stock", panel: "campaigns" },
      orders: { parent: "orders", panel: "orders" },
      calendar: { parent: "calendar", panel: "calendar" },
      operations: { parent: "operations", panel: "operations" },
      settings: { parent: "settings", panel: "settings" },
      integrations: { parent: "settings", panel: "integrations" },
      website: { parent: "settings", panel: "website" },
      "sales-rules": { parent: "settings", panel: "sales-rules" },
      ai: { parent: "settings", panel: "ai" },
    };

    const show = (route) => {
      tabBtns.forEach((btn) => {
        const active = btn.dataset.adminTab === route.parent;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
      if (stockSubBar) stockSubBar.hidden = route.parent !== "stock";
      if (settingsSubBar) settingsSubBar.hidden = route.parent !== "settings" || route.panel === "settings-door";
      subTabBtns.forEach((btn) => {
        const active = btn.dataset.adminSubtab === route.panel;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
      panels.forEach((panel) => {
        panel.hidden = panel.dataset.tabPanel !== route.panel;
      });
      document.dispatchEvent(new CustomEvent("admin:tab", { detail: route.panel }));
    };

    const door = initSettingsDoor(show);
    const activateTab = (tabName) => {
      const route = tabRouteMap[tabName] || tabRouteMap.dashboard;
      if (route.parent === "settings") door.enter(route);
      else door.leave(route);
    };

    const params = new URLSearchParams(window.location.search);
    const initialTab = params.get("tab");
    if (initialTab && tabRouteMap[initialTab]) {
      activateTab(initialTab);
    }

    document.querySelectorAll("[data-admin-tab]").forEach((trigger) => {
      trigger.addEventListener("click", () => {
        const target = trigger.dataset.adminTab;
        // Configuracoes abre em Personalizacao; quem nao cuida da loja ve so a propria conta
        if (target) activateTab(target === "settings" && door.exists ? "website" : target);
      });
    });

    subTabBtns.forEach((trigger) => {
      trigger.addEventListener("click", () => {
        const target = trigger.dataset.adminSubtab;
        if (target) activateTab(target);
      });
    });
  }

  document.getElementById("admin-logout-btn")?.addEventListener("click", async () => {
    await adminApi("/api/v1/auth/logout", { method: "POST" }).catch(() => {});
    window.location.href = "/admin/login";
  });
  document.getElementById("admin-refresh-all")?.addEventListener("click", refreshAll);

  document.addEventListener("DOMContentLoaded", () => {
    initAdminTabs();
    Object.values(modules).forEach((mod) => {
      if (typeof mod?.init === "function") mod.init();
    });
    refreshAll();
  });
})();
