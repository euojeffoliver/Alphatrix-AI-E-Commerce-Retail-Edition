/* Aba Personalizacao: dados da empresa, logotipo, icone e tema. Toda mudanca passa pelo aviso (data-confirm). */
(function () {
  "use strict";

  const A = window.AlphatrixAdmin;
  if (!A?.ui || !document.getElementById("ws-themes-grid")) return;

  const { adminApi } = A;
  const { el, button, fill, run, say, send, onTab } = A.ui;
  const API = "/api/v1/admin/website";
  const LOGO = "ws-logo-feedback";
  const FAVICON = "ws-favicon-feedback";
  const THEME = "ws-theme-feedback";
  const byId = (id) => document.getElementById(id);
  const value = (id) => byId(id).value.trim();
  let brand = null;

  function applyThemeTokensGloballyInAdmin(cfg) {
    if (!cfg) return;
    const t = cfg.theme_tokens || {};
    const root = document.documentElement.style;
    if (t.primary_color) root.setProperty("--ax-primary", t.primary_color);
    if (t.secondary_color) root.setProperty("--ax-secondary", t.secondary_color);
    if (t.accent_color) root.setProperty("--ax-accent", t.accent_color);
    if (t.bg_color) root.setProperty("--ax-bg", t.bg_color);
    if (t.surface_color) root.setProperty("--ax-surface", t.surface_color);
    if (t.text_color) root.setProperty("--ax-text", t.text_color);
    if (t.text_muted_color) root.setProperty("--ax-text-muted", t.text_muted_color);
    if (t.hero_bg_color) root.setProperty("--ax-hero-bg", t.hero_bg_color);
    if (t.hero_text_color) root.setProperty("--ax-hero-text", t.hero_text_color);

    const brandEl = document.getElementById("admin-header-brand-name");
    const tagEl = document.getElementById("admin-header-tagline");
    if (brandEl && cfg.store_name) brandEl.textContent = cfg.store_name;
    if (tagEl && cfg.tagline) tagEl.textContent = cfg.tagline;
    if (cfg.store_name) document.title = `Painel Administrativo — ${cfg.store_name}`;

    const customFav = cfg.favicon_url || t.favicon_url || "";
    const logoUrl = cfg.logo_url || t.logo_url || "";
    const effectiveFavicon = customFav || logoUrl || "/static/images/favicon.svg";
    const favLink = document.getElementById("site-favicon-link");
    const favPrevImg = document.getElementById("ws-favicon-preview-img");
    const favPrevTitle = document.getElementById("ws-favicon-preview-title");
    const favCaption = document.getElementById("ws-active-favicon-caption");
    if (favLink) favLink.href = effectiveFavicon;
    if (favPrevImg) favPrevImg.src = effectiveFavicon;
    if (favPrevTitle && cfg.store_name) favPrevTitle.textContent = cfg.store_name;
    if (favCaption) {
      favCaption.textContent = customFav
        ? "Ícone escolhido por você."
        : logoUrl
        ? "Usando o logotipo da loja."
        : "Usando o ícone padrão.";
    }
  }

  /** Resposta do servidor depois de uma mudanca: vale para o painel inteiro. */
  function refresh(next) {
    if (!next) return;
    brand = { ...brand, ...next };
    applyThemeTokensGloballyInAdmin(brand);
    renderLogo();
    renderThemes();
  }

  // Tema
  function themeCard(preset) {
    const colors = preset.theme_tokens || {};
    const active = preset.slug === brand.active_theme_slug;
    const paint = (node, background, color) => {
      node.style.background = background;
      if (color) node.style.color = color;
      return node;
    };
    const use = button("Aplicar", async (e) => {
      refresh(await run(e.currentTarget, THEME, () => send(`${API}/themes/${encodeURIComponent(preset.slug)}/apply`, "POST", {}),
        `Tema "${preset.name}" aplicado no site e no painel.`));
    }, "primary", `O site e o painel passam a usar as cores do tema "${preset.name}". Os clientes veem na hora.`);
    use.setAttribute("aria-label", `Aplicar o tema ${preset.name}`);
    const look = button("Pré-visualizar", () => openPreview(preset));
    look.setAttribute("aria-label", `Pré-visualizar o tema ${preset.name}`);
    return el("div", { class: `theme-preset-card${active ? " is-active" : ""}`, role: "listitem" },
      paint(el("div", { class: "theme-mini-hero", "aria-hidden": "true" },
        el("span", { class: "theme-mini-hero-brand" }, brand.store_name),
        paint(el("span", { class: "theme-mini-hero-pill" }, "Comprar"), colors.accent_color, colors.accent_contrast_color || "#ffffff")),
      colors.hero_bg_color, colors.hero_text_color),
      el("div", { class: "theme-mini-body" },
        el("div", { class: "theme-card-head" }, el("strong", {}, preset.name), active ? el("span", { class: "status-pill approved" }, "Em uso") : null),
        el("div", { class: "theme-card-vibe" }, preset.vibe || ""),
        el("div", { class: "theme-swatch-row", "aria-hidden": "true" },
          ["hero_bg_color", "primary_color", "accent_color", "bg_color"].map((key) => paint(el("span", { class: "theme-swatch-dot" }), colors[key]))),
        el("div", { class: "theme-card-actions" }, look, active ? null : use)));
  }

  const renderThemes = () => fill("ws-themes-grid", (brand.available_themes || []).map(themeCard));

  /** A loja de verdade, com o tema so nesta janela. Serve para olhar: nada nela pode ser clicado. */
  function openPreview(preset) {
    const dialog = byId("theme-preview");
    const frame = el("iframe", { title: `Loja com o tema ${preset.name}`, src: `/?previa_tema=${encodeURIComponent(preset.slug)}` });
    frame.addEventListener("load", () => {
      const page = frame.contentDocument;
      const block = (e) => { e.preventDefault(); e.stopPropagation(); };
      ["click", "submit"].forEach((name) => page?.addEventListener(name, block, true));
      page?.addEventListener("keydown", (e) => { if (e.key === "Escape") dialog.close(); });
    });
    byId("theme-preview-title").textContent = `Prévia do tema ${preset.name}`;
    byId("theme-preview-campaign").hidden = !brand.campaign;
    fill("theme-preview-page", frame);
    dialog.showModal();
  }

  // Logotipo e icone
  const PROPOSAL = { APPROVED: "Em uso", REJECTED: "Recusado", PENDING: "Aguardando você decidir" };

  function proposalCard(item) {
    const inUse = item.status === "APPROVED";
    const decide = (approve, message) => async (e) =>
      refresh(await run(e.currentTarget, LOGO, () => send(`${API}/branding/logo/decide`, "POST", { proposal_id: item.proposal_id, approve }), message));
    return el("div", { class: `logo-proposal-card${inUse ? " is-approved" : ""}` },
      el("div", { class: "logo-proposal-thumb" }, el("img", { src: item.preview_url, alt: item.prompt_description || "Logotipo enviado" })),
      el("p", { class: "admin-card-sub" }, `${item.source === "nano_banana_ai" ? "Criado com IA" : "Enviado por você"}. ${PROPOSAL[item.status] || PROPOSAL.PENDING}.`),
      el("div", { class: "ax-actions" },
        inUse ? null : button("Aplicar", decide(true, "Logotipo aplicado no site e no painel."), "primary", "Este logotipo passa a aparecer no topo do site, no login e na página inicial."),
        inUse || item.status === "REJECTED" ? null
          : button("Recusar", decide(false, "Logotipo recusado."), "danger", "Este logotipo fica marcado como recusado e não vai para o site.")));
  }

  function renderLogo() {
    const url = brand.logo_url || brand.theme_tokens?.logo_url || "";
    const mark = brand.theme_tokens?.logo_mark || brand.store_name.slice(0, 2).toUpperCase();
    fill("ws-active-logo-preview", url ? el("img", { src: url, alt: brand.store_name }) : el("strong", {}, mark));
    byId("ws-active-logo-caption").textContent = url ? "Aparece em todas as páginas." : `Sem imagem: a loja mostra as letras ${mark}.`;
    const items = brand.logo_proposals || [];
    fill("ws-logo-proposals-grid", items.length ? items.map(proposalCard) : el("p", { class: "ax-empty ws-wide" }, "Nenhum logotipo enviado ainda."));
  }

  async function upload(e, feedback, path, message) {
    const body = new FormData(e.target);
    const next = await run(e.submitter, feedback, () => adminApi(`${API}/branding/${path}`, { method: "POST", body }), message);
    if (next) e.target.reset();
    return next;
  }

  // Dados da empresa
  function fillPublicAddress({ url, locked }) {
    const input = document.getElementById("ws-public-address");
    input.value = url;
    input.disabled = locked;
    document.getElementById("ws-public-address-hint").textContent = locked
      ? "Definido na instalação do servidor."
      : url
      ? `O cliente recebe: ${url}/pedidos/ e o código do pedido.`
      : "Em branco, a mensagem sai sem o link.";
  }

  // "09h às 19h" <-> campos de hora; os dois em branco = fechado
  function fillOpeningHours(hours) {
    document.querySelectorAll("[data-hours-day]").forEach((box) => {
      const m = /^(\d{2})h(\d{2})? às (\d{2})h(\d{2})?$/.exec(hours?.[box.dataset.hoursDay] || "");
      box.querySelector('[data-hours="open"]').value = m ? `${m[1]}:${m[2] || "00"}` : "";
      box.querySelector('[data-hours="close"]').value = m ? `${m[3]}:${m[4] || "00"}` : "";
    });
  }

  function readOpeningHours() {
    const hours = {};
    document.querySelectorAll("[data-hours-day]").forEach((box) => {
      const open = box.querySelector('[data-hours="open"]').value;
      const close = box.querySelector('[data-hours="close"]').value;
      if (Boolean(open) !== Boolean(close)) {
        throw new Error("Preencha a abertura e o fechamento, ou deixe os dois em branco se a loja não abre.");
      }
      hours[box.dataset.hoursDay] = open ? `${open}-${close}` : "Fechado";
    });
    return hours;
  }

  let closedDates = [];

  function showClosedDates() {
    fill("ws-closed-list", closedDates.map((iso) => {
      const label = iso.split("-").reverse().join("/");
      const remove = el("button", { type: "button", "aria-label": `Tirar ${label}` }, "×");
      remove.addEventListener("click", () => {
        closedDates = closedDates.filter((day) => day !== iso);
        showClosedDates();
      });
      return el("li", {}, label, remove);
    }));
  }

  function addClosedDate() {
    const day = value("ws-closed-date");
    if (!day) return;
    closedDates = [...new Set([...closedDates, day])].sort();
    byId("ws-closed-date").value = "";
    showClosedDates();
    say("website-identity-feedback", "Dia adicionado. Clique em Salvar dados da empresa para valer.");
  }

  async function load() {
    brand = await run(null, "website-identity-feedback", () => adminApi(`${API}/branding`));
    if (!brand) return;
    byId("ws-store-name").value = brand.store_name || "";
    byId("ws-tagline").value = brand.tagline || "";
    byId("ws-legal-name").value = brand.legal_name || "";
    byId("ws-hero-title").value = brand.theme_tokens?.hero_title || "";
    byId("ws-address").value = brand.address_line ?? brand.address ?? "";
    byId("ws-postal-code").value = brand.postal_code || "";
    byId("ws-support-channels").value = brand.support_channels || "";
    byId("ws-delivery-days").value = brand.business_hours?.delivery_days || "";
    byId("ws-support-phone").value = brand.business_hours?.support_phone || "";
    byId("ws-support-email").value = brand.business_hours?.support_email || "";
    fillOpeningHours(brand.business_hours);
    closedDates = brand.business_hours?.closed_dates || [];
    showClosedDates();
    fillPublicAddress(brand.public_address);
    refresh(brand);
  }

  const readIdentity = () => ({
    store_name: value("ws-store-name"),
    tagline: value("ws-tagline"),
    legal_name: value("ws-legal-name"),
    address: value("ws-address"),
    support_channels: value("ws-support-channels"),
    hero_title: value("ws-hero-title"),
    postal_code: value("ws-postal-code"),
    public_address: value("ws-public-address"),
    business_hours: {
      ...readOpeningHours(),
      closed_dates: closedDates,
      delivery_days: value("ws-delivery-days"),
      support_phone: value("ws-support-phone"),
      support_email: value("ws-support-email"),
    },
  });

  function init() {
    const onSubmit = (id, action) => byId(id).addEventListener("submit", (e) => {
      e.preventDefault();
      action(e);
    });
    const clear = (id, feedback, path, message) => byId(id).addEventListener("click", async (e) =>
      refresh(await run(e.currentTarget, feedback, () => send(`${API}/branding/${path}/clear`, "POST"), message)));

    byId("ws-closed-add").addEventListener("click", addClosedDate);
    onSubmit("website-identity-form", async (e) => {
      const next = await run(e.submitter, "website-identity-feedback", async () =>
        send(`${API}/branding/identity`, "PUT", readIdentity()), "Dados da empresa salvos.");
      if (next) fillPublicAddress(next.public_address);
      refresh(next);
    });
    onSubmit("ws-logo-upload-form", async (e) => {
      if (!(await upload(e, LOGO, "logo/upload"))) return;
      await load();
      say(LOGO, "Logotipo enviado. Ele só vai para o site quando você clicar em Aplicar, abaixo.");
    });
    onSubmit("ws-logo-ai-form", async (e) => {
      say(LOGO, "");
      const done = await run(e.submitter, LOGO, () => send(`${API}/branding/logo/ai-generate`, "POST", {
        style_hint: value("ws-logo-ai-style"), prompt_description: value("ws-logo-ai-prompt"),
      }));
      if (!done) return;
      await load();
      say(LOGO, "Logotipo criado. Ele só vai para o site quando você clicar em Aplicar, abaixo.");
    });
    onSubmit("ws-favicon-form", async (e) => refresh(await upload(e, FAVICON, "favicon/upload", "Ícone da aba trocado no site e no painel.")));
    clear("ws-logo-clear-btn", LOGO, "logo", "A loja voltou a mostrar as letras no lugar do logotipo.");
    clear("ws-favicon-clear-btn", FAVICON, "favicon", "Ícone padrão de volta.");
    byId("theme-preview-close").addEventListener("click", () => byId("theme-preview").close());
    byId("theme-preview").addEventListener("close", () => fill("theme-preview-page"));
  }

  A.modules.website = { init, ...onTab("website", load) };
})();
