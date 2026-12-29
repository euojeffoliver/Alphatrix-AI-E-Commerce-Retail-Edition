/* Assistente do painel. A IA so propoe: cada cartao grava apenas quando o administrador confirma. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.ui || !document.getElementById("assistant-panel")) return;
  const { el, button, fill, run, say, send, onTab } = A.ui;
  const API = "/api/v1/admin/assistant";
  const PRODUCTS = "/api/v1/admin/website/products";
  const byId = (id) => document.getElementById(id);
  const HELLO =
    "Olá! Envie a foto de um produto e escreva ou fale a descrição, o preço e o estoque. Você também pode pedir uma alteração no catálogo ou uma campanha. Eu preparo e você confirma antes de salvar.";

  let history = [];
  let cards = [];
  let categories = [];
  let photo = null;
  let lastPhoto = null;
  let busy = false;
  let seq = 0;

  const openCards = () => cards.filter((c) => !c.done);
  const refreshCatalog = () => A.modules.catalog?.loadProductsPanel?.();

  // Conversa

  function append(node) {
    const thread = byId("assistant-thread");
    thread.append(node);
    thread.scrollTop = thread.scrollHeight;
    return node;
  }

  function bubble(role, text, image) {
    return append(
      el(
        "div",
        { class: `ax-bubble is-${role}` },
        image ? el("img", { src: URL.createObjectURL(image), alt: "Foto enviada" }) : null,
        text ? el("p", {}, text) : null
      )
    );
  }

  function remember(role, text) {
    history = [...history, { role, text: text.slice(0, 4000) }].slice(-20);
  }

  function setPhoto(file) {
    photo = file;
    byId("assistant-photo").hidden = !file;
    if (file) byId("assistant-photo-img").src = URL.createObjectURL(file);
    byId("assistant-file").value = "";
  }

  async function submit(e) {
    e.preventDefault();
    const input = byId("assistant-text");
    const text = input.value.trim();
    if (busy || (!text && !photo)) return;
    busy = true;
    const sent = photo;
    if (sent) lastPhoto = sent;
    // A foto acompanha a conversa enquanto o produto novo nao foi confirmado
    const image = sent || (openCards().some((c) => c.data.type === "new_product") ? lastPhoto : null);
    const body = new FormData();
    body.append("message", text);
    body.append("history", JSON.stringify(history));
    body.append("drafts", JSON.stringify(openCards().map((c) => c.read())));
    if (image) body.append("photo", image, image.name);

    const mine = bubble("user", text, sent);
    input.value = "";
    setPhoto(null);
    const waiting = bubble("assistant", "Preparando...");
    const answer = await run(byId("assistant-send"), "assistant-feedback", () =>
      A.adminApi(`${API}/message`, { method: "POST", body })
    );
    waiting.remove();
    busy = false;
    if (!answer) {
      // Devolve o que foi escrito, para a pessoa tentar de novo
      mine.remove();
      if (!input.value) input.value = text;
      if (sent && !photo) setPhoto(sent);
      return;
    }
    categories = answer.categories;
    remember("user", text || "Enviei uma foto.");
    remember("assistant", answer.reply);
    bubble("assistant", answer.reply);
    answer.proposals.forEach((proposal) => addCard(proposal, image));
  }

  async function reset() {
    if (openCards().length && !(await A.ui.ask("Os cartões que você não confirmou serão perdidos."))) return;
    history = [];
    cards = [];
    lastPhoto = null;
    setPhoto(null);
    say("assistant-feedback", "");
    byId("assistant-thread").replaceChildren();
    bubble("assistant", HELLO);
  }

  // Cartoes

  const cardKey = (d) => (["new_product", "campaign"].includes(d.type) ? d.type : `${d.type}:${d.product_id}`);

  function addCard(data, image) {
    const key = cardKey(data);
    const previous = openCards().find((c) => c.key === key);
    const card = { key, data, done: false, feedback: `assistant-card-${++seq}` };
    if (previous?.id) card.id = previous.id;
    if (previous) {
      previous.node.remove();
      cards = cards.filter((c) => c !== previous);
    }
    const build = { new_product: productCard, product_change: productCard, product_action: actionCard, campaign: campaignCard }[data.type];
    card.node = el("article", { class: "ax-assist-card" }, build(card, image), el("div", { id: card.feedback, class: "ax-feedback" }));
    cards.push(card);
    append(card.node);
  }

  function field(label, control) {
    return el("label", {}, label, control);
  }

  function discard(card) {
    return button("Descartar", () => {
      card.done = true;
      card.node.remove();
      remember("user", `Descartei o cartão ${card.data.name || card.data.title}.`);
    });
  }

  function finish(card, text, ...actions) {
    card.done = true;
    remember("user", `Confirmei na tela: ${text}`);
    card.node.replaceChildren(el("p", { class: "ax-assist-done" }, text), el("div", { class: "ax-actions" }, actions));
  }

  /** Trava todos os botoes do cartao durante a gravacao, para nao gravar duas vezes. */
  async function confirm(card, action) {
    const buttons = [...card.node.querySelectorAll("button")];
    buttons.forEach((b) => { b.disabled = true; });
    const result = await run(null, card.feedback, action);
    buttons.forEach((b) => { b.disabled = false; });
    return result;
  }

  function productCard(card, image) {
    const d = card.data;
    const isNew = d.type === "new_product";
    const name = el("input", { class: "admin-input", value: d.name, maxLength: 200, minLength: 2, required: true });
    const sku = el("input", { class: "admin-input", value: d.sku, maxLength: 64, minLength: 2, required: true, readOnly: !isNew || Boolean(card.id) });
    const price = el("input", { class: "admin-input", type: "number", min: "0", step: "0.01", inputmode: "decimal", value: d.price ?? "", required: true });
    const quantity = el("input", { class: "admin-input", type: "number", min: "0", step: "1", inputmode: "numeric", value: String(d.quantity ?? ""), required: true });
    const description = el("textarea", { class: "admin-input", rows: "4", maxLength: 4000, required: true });
    description.value = d.description;
    const stock = isNew ? null : A.trackStock(quantity, d.current.quantity);
    const category = el(
      "select",
      { class: "admin-input", required: true },
      el("option", { value: "" }, "Escolha"),
      categories.map((c) => el("option", { value: String(c.id) }, c.name)),
      d.new_category ? el("option", { value: "new" }, `Criar "${d.new_category}"`) : null
    );
    category.value = d.new_category ? "new" : String(d.category_id ?? "");
    const usePhoto = image ? el("input", { type: "checkbox", checked: isNew }) : null;

    card.read = () => ({
      type: d.type, product_id: d.product_id, sku: sku.value, name: name.value, description: description.value,
      category: category.value === "new" ? d.new_category : category.selectedOptions[0]?.textContent,
      price: price.value, quantity: quantity.value,
    });

    async function save(publish) {
      if (category.value === "new") {
        const created = await send("/api/v1/admin/website/categories", "POST", { name: d.new_category });
        categories.push({ id: created.id, name: created.name });
        category.append(el("option", { value: String(created.id) }, created.name));
        category.value = String(created.id);
        category.querySelector('option[value="new"]').remove();
      }
      const values = {
        name: name.value.trim(), description: description.value.trim(), category_id: Number(category.value),
        price: price.value, quantity_available: Number(quantity.value),
      };
      let id = isNew ? card.id : d.product_id;
      let note = "";
      const existed = Boolean(id);
      if (!existed) {
        // Nasce como rascunho: so vai para a loja depois que a foto subir
        const created = await send(PRODUCTS, "POST", { ...values, sku: sku.value.trim(), publish_immediately: false });
        id = card.id = created.id;
        sku.readOnly = true;
      }
      if (usePhoto?.checked && !card.photoSent) {
        const body = new FormData();
        body.append("file", image, image.name);
        body.append("role", "original");
        body.append("is_primary", "true");
        await A.adminApi(`${PRODUCTS}/${id}/images`, { method: "POST", body });
        card.photoSent = true;
      }
      if (isNew && (existed || publish)) {
        await send(`${PRODUCTS}/${id}`, "PUT", { ...values, publish_immediately: publish });
      } else if (!isNew) {
        // Em produto existente vai so o que mudou, para nao desfazer uma venda feita nesse meio-tempo
        const { quantity_available: _stock, ...texts } = values;
        const changed = Object.fromEntries(
          Object.entries(texts).filter(([k, v]) => (k === "price" ? Number(v) !== Number(d.current[k]) : v !== d.current[k]))
        );
        ({ note } = await A.saveProduct(id, { ...changed, publish_immediately: publish }, stock));
      }
      return { id, note };
    }

    const live = d.status === "PUBLISHED";
    async function act(publish) {
      if (!form.reportValidity()) return;
      const saved = await confirm(card, () => save(publish));
      refreshCatalog();
      if (!saved) return;
      const { id, note } = saved;
      const where = publish ? (live ? "alterado na loja" : "publicado na loja") : "salvo como rascunho";
      finish(card, `${name.value.trim()} (${sku.value}) ${where}.${note}`, publish ? el("a", { class: "admin-btn admin-btn-ghost", href: `/produto/${id}`, target: "_blank", rel: "noopener" }, "Ver na loja") : null);
    }

    const form = el(
      "form",
      { class: "ax-form", onsubmit: (e) => { e.preventDefault(); act(true); } },
      el("h3", {}, isNew ? "Produto novo" : "Alterar produto"),
      image && isNew ? el("img", { class: "ax-assist-cover", src: URL.createObjectURL(image), alt: "Foto do produto" }) : null,
      d.missing.length ? el("p", { class: "ax-note" }, `Preencha ${d.missing.join(" e ")}.`) : null,
      field("Nome", name),
      el("div", { class: "ax-assist-pair" }, field("Preço (R$)", price), field("Estoque", quantity)),
      isNew ? null : el("p", { class: "ax-sub" }, `Hoje: R$ ${d.current.price.replace(".", ",")} e ${d.current.quantity} em estoque.`),
      el("div", { class: "ax-assist-pair" }, field("Categoria", category), field("SKU", sku)),
      field("Descrição", description),
      usePhoto ? el("label", { class: "ax-check" }, usePhoto, "Usar a foto enviada") : null,
      el(
        "div",
        { class: "ax-actions" },
        el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, live ? "Salvar alteração" : "Publicar na loja"),
        live ? null : button("Salvar rascunho", () => act(false)),
        discard(card)
      )
    );
    // Produto existente sem preco informado mostra o valor atual, entao nao ha o que preencher
    if (!isNew) form.querySelector(".ax-note")?.remove();
    return form;
  }

  function actionCard(card) {
    const d = card.data;
    const [title, label, kind, done, call] = {
      publish: ["Publicar na loja", "Publicar", "primary", "publicado na loja", () => send(`${PRODUCTS}/${d.product_id}`, "PUT", { publish_immediately: true })],
      remove: ["Retirar do catálogo", "Retirar", "danger", "retirado do catálogo", () => A.adminApi(`${PRODUCTS}/${d.product_id}`, { method: "DELETE" })],
      feature: ["Destacar na vitrine", "Destacar", "primary", "em destaque na vitrine", () => send(`${PRODUCTS}/${d.product_id}/showcase`, "POST", { is_featured: true })],
      unfeature: ["Tirar o destaque", "Tirar destaque", "primary", "sem destaque", () => send(`${PRODUCTS}/${d.product_id}/showcase`, "POST", { is_featured: false })],
    }[d.action];
    card.read = () => ({ type: d.type, product_id: d.product_id, action: d.action, name: d.name, sku: d.sku });
    return el(
      "div",
      {},
      el("h3", {}, title),
      el("p", {}, `${d.name} (${d.sku})`),
      el(
        "div",
        { class: "ax-actions" },
        button(label, async () => {
          const ok = await confirm(card, call);
          refreshCatalog();
          if (ok) finish(card, `${d.name} (${d.sku}) ${done}.`);
        }, kind),
        discard(card)
      )
    );
  }

  async function copy(text, feedbackId) {
    try {
      await navigator.clipboard.writeText(text);
      say(feedbackId, "Texto copiado.");
    } catch {
      say(feedbackId, "O navegador não deixou copiar. Selecione o texto e copie.", false);
    }
  }

  function campaignFields(c) {
    const title = el("input", { class: "admin-input", value: c.title, minLength: 2, maxLength: 200, required: true });
    const season = el("input", { class: "admin-input", value: c.season_or_event, minLength: 2, maxLength: 120, required: true });
    const text = el("textarea", { class: "admin-input", rows: "7", minLength: 2, maxLength: 4000, required: true });
    text.value = c.text;
    return {
      nodes: [field("Nome da campanha", title), field("Data ou motivo", season), field("Texto", text)],
      read: () => ({ title: title.value.trim(), season_or_event: season.value.trim(), text: text.value.trim() }),
    };
  }

  /** Desconto para a loja inteira: o servidor cria o cupom de cada cliente no carrinho. */
  function offerFields(o) {
    const percent = el("input", { class: "admin-input", type: "number", min: "1", max: "90", step: "1", inputmode: "numeric", value: o.discount_percent ?? "", placeholder: "Sem desconto" });
    const endsOn = el("input", { class: "admin-input", type: "date", value: o.ends_on || "" });
    const sync = () => { endsOn.required = Boolean(percent.value); };
    percent.addEventListener("input", sync);
    sync();
    return {
      percent, endsOn,
      nodes: [field("Desconto em tudo (%)", percent), field("Último dia", endsOn)],
      read: () => ({ discount_percent: percent.value ? Number(percent.value) : null, ends_on: endsOn.value || null }),
    };
  }

  const warningNote = (warnings) =>
    warnings.length ? el("div", { class: "ax-note" }, "Confira antes de usar:", el("ul", {}, warnings.map((w) => el("li", {}, w)))) : null;

  /** Aviso padrao antes de ir ao ar. Com desconto, mostra a conta e pede o codigo do autenticador. */
  function confirmLive(site, action, done) {
    const { discount_percent: percent, ends_on: endsOn, uses_per_customer: uses } = site;
    const text = percent
      ? `Todos os produtos ficam com ${percent}% de desconto até ${endsOn.split("-").reverse().join("/")}. Um produto de R$ 100,00 sai por ${A.ui.reais(100 - percent)}. ${
        uses ? `Cada cliente pode usar em ${uses} ${uses === 1 ? "compra" : "compras"}.` : "O mesmo cliente pode usar em quantas compras quiser."}`
      : "A campanha aparece agora em todas as páginas da loja, sem desconto.";
    const { openConfirm, code } = A.aiModels;
    openConfirm(text, async (btn) => {
      const result = await run(btn, "ai-dialog-feedback", () => action(percent ? code() : null));
      if (!result) return;
      byId("ai-dialog").close();
      done(result);
    }, Boolean(percent));
  }

  function campaignCard(card) {
    const fields = campaignFields(card.data);
    const offer = offerFields(card.data);
    const values = () => ({ ...fields.read(), ...offer.read() });
    card.read = () => ({ type: "campaign", ...fields.read(), discount_percent: offer.percent.value, ends_on: offer.endsOn.value });
    const store = () => (card.saved
      ? send(`${API}/campaigns/${card.saved.id}`, "PUT", fields.read())
      : send(`${API}/campaigns`, "POST", values()));
    const saved = (campaign, where) => {
      finish(card, `Campanha "${campaign.title}" ${where}`, button("Copiar texto", () => copy(campaign.text, "assistant-feedback")));
      A.modules.assistant.load();
    };
    const goLive = () => {
      if (!form.reportValidity()) return;
      confirmLive({ ...offer.read(), uses_per_customer: 1 }, async (code) => {
        // Se o codigo falhar, a campanha ja salva e reaproveitada na nova tentativa
        card.saved = await store();
        const { headline, badge, palette } = card.saved.site;
        return send(`${API}/campaigns/${card.saved.id}/site`, "PUT", { active: true, headline, badge, palette, ...offer.read(), uses_per_customer: 1, code });
      }, (campaign) => saved(campaign, "no ar em todas as páginas da loja."));
    };
    const form = campaignForm();
    return form;

    function campaignForm() {
    return el(
      "form",
      {
        class: "ax-form",
        onsubmit: async (e) => {
          e.preventDefault();
          const campaign = await confirm(card, store);
          if (campaign) saved(campaign, "salva em Gestão de Estoque, Campanhas. Ela ainda não está no ar.");
        },
      },
      el("h3", {}, "Campanha"),
      warningNote(card.data.warnings),
      fields.nodes,
      el("div", { class: "ax-assist-pair" }, offer.nodes),
      el("p", { class: "ax-sub" }, "Com desconto, cada cliente com conta recebe um cupom só dele ao colocar um produto no carrinho."),
      el(
        "div",
        { class: "ax-actions" },
        button("Colocar no ar", goLive, "primary"),
        el("button", { type: "submit", class: "admin-btn admin-btn-ghost" }, "Só salvar"),
        button("Copiar texto", () => copy(fields.read().text, card.feedback)),
        discard(card)
      )
    );
    }
  }

  // Aba Campanhas

  /** Como a campanha aparece no site: frase da faixa, selo, cores e ate quando. */
  function siteForm(c, palettes, canConfirmPhone) {
    const input = (attrs) => el("input", { class: "admin-input", ...attrs });
    const headline = input({ value: c.site.headline, minLength: 2, maxLength: 90, required: true });
    const badge = input({ value: c.site.badge, maxLength: 18, placeholder: "Sem selo" });
    const offer = offerFields(c.site);
    const uses = input({ type: "number", min: "1", max: "100", step: "1", inputmode: "numeric", value: c.site.uses_per_customer ?? "", placeholder: "Sem limite" });
    const phoneNote = el("p", { class: "ax-note" }, "O WhatsApp da loja está desconectado, e o cliente precisa confirmar o número para usar o cupom. Conecte em Configurações, Integrações, ou deixe Compras por cliente em branco.");
    const syncOffer = () => {
      uses.disabled = !offer.percent.value;
      phoneNote.hidden = canConfirmPhone || !offer.percent.value || !uses.value;
    };
    // O selo acompanha o desconto enquanto a pessoa nao escrever outro
    offer.percent.addEventListener("input", () => {
      if (!badge.value.trim() || /^\d+% OFF$/.test(badge.value)) badge.value = offer.percent.value ? `${offer.percent.value}% OFF` : "";
      syncOffer();
      draw();
    });
    uses.addEventListener("input", syncOffer);
    const palette = el("select", { class: "admin-input" }, palettes.map((p) => el("option", { value: p.id }, p.label)));
    palette.value = c.site.palette;
    const preview = el("div", { class: "ax-campaign-preview", "aria-hidden": "true" });
    const draw = () => {
      const colors = palettes.find((p) => p.id === palette.value);
      preview.style.background = colors.background || "var(--ax-primary)";
      const tag = el("span", {}, badge.value.trim());
      tag.style.background = colors.accent || "var(--ax-accent)";
      tag.style.color = colors.contrast || "var(--ax-accent-contrast)";
      preview.replaceChildren(el("strong", {}, headline.value), ...(badge.value.trim() ? [tag] : []));
    };
    [headline, badge, palette].forEach((node) => node.addEventListener("input", draw));
    draw();
    syncOffer();

    const values = () => ({
      headline: headline.value.trim(), badge: badge.value.trim(), palette: palette.value, ...offer.read(),
      uses_per_customer: uses.value ? Number(uses.value) : null,
    });
    const put = (body) => send(`${API}/campaigns/${c.id}/site`, "PUT", { ...values(), ...body });
    const shown = async (text) => { await loadCampaigns(); say("campaigns-feedback", text); };
    const live = c.site.active;
    return el("form", {
      class: "ax-form",
      onsubmit: (e) => {
        e.preventDefault();
        confirmLive(values(), (code) => put({ active: true, code }), () => shown(live ? "Mudanças no ar." : "Campanha no ar em todas as páginas da loja."));
      },
    },
      preview,
      field("Frase no topo do site", headline),
      el("div", { class: "ax-form is-inline" },
        field("Selo nos produtos", badge), field("Cores", palette)),
      el("div", { class: "ax-form is-inline" }, offer.nodes, field("Compras por cliente", uses)),
      phoneNote,
      c.results.orders ? el("p", { class: "ax-sub" }, `${c.results.orders} ${c.results.orders === 1 ? "pedido usou" : "pedidos usaram"} o desconto. Total descontado: ${A.ui.reais(c.results.discount)}.`) : null,
      el("div", { class: "ax-actions" },
        el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, live ? "Salvar mudanças" : "Colocar no ar"),
        live ? button("Tirar do ar", async (e) => {
          // Vai o que esta salvo: um campo pela metade nao pode impedir de tirar do ar
          const { active, expired, ...current } = c.site;
          if (await run(e.currentTarget, "campaigns-feedback", () => put({ ...current, active: false }))) shown("Campanha fora do ar. A loja voltou ao normal.");
        }, "danger", c.site.discount_percent ? "A campanha sai da loja e os cupons dela param de valer agora." : "A campanha sai da loja agora.") : null,
        live ? el("a", { class: "admin-btn admin-btn-ghost", href: "/", target: "_blank", rel: "noopener" }, "Ver na loja") : null));
  }

  function campaignItem(c, palettes, canConfirmPhone) {
    const fields = campaignFields(c);
    const feedback = `campaign-${c.id}-feedback`;
    const [label, color] = c.site.expired ? ["Prazo encerrado", "pending"] : c.site.active ? ["No ar", "approved"] : ["Fora do ar", "pickup"];
    return el(
      "section",
      { class: "admin-card" },
      el("div", { class: "integration-head" },
        el("div", {}, el("h2", { class: "admin-card-title" }, c.title),
          el("p", { class: "admin-card-sub" }, `${c.season_or_event}, criada em ${new Date(c.created_at).toLocaleDateString("pt-BR")}`)),
        el("span", { class: `status-pill ${color}` }, label)),
      warningNote(c.warnings),
      siteForm(c, palettes, canConfirmPhone),
      el("details", { class: "ax-details ax-row ax-campaign" },
      el("summary", {}, "Texto da campanha"),
      el(
        "form",
        {
          class: "ax-form",
          onsubmit: async (e) => {
            e.preventDefault();
            await run(e.submitter, feedback, () => send(`${API}/campaigns/${c.id}`, "PUT", fields.read()), "Texto salvo.");
          },
        },
        fields.nodes,
        el(
          "div",
          { class: "ax-actions" },
          el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, "Salvar"),
          button("Copiar texto", () => copy(fields.read().text, feedback)),
          button("Excluir", async (e) => {
            const ok = await run(e.currentTarget, feedback, () => A.adminApi(`${API}/campaigns/${c.id}`, { method: "DELETE" }));
            if (ok) loadCampaigns();
          }, "danger", `A campanha "${c.title}" é excluída.${c.site.active ? " Ela também sai do site." : ""}`)
        )
      )),
      el("div", { id: feedback, class: "ax-feedback" })
    );
  }

  const loadCampaigns = () =>
    run(null, "campaigns-feedback", async () => {
      const { items, palettes, can_confirm_phone: canConfirmPhone } = await A.adminApi(`${API}/campaigns`);
      fill("campaigns-list", items.length ? items.map((c) => campaignItem(c, palettes, canConfirmPhone)) : el("p", { class: "ax-empty" }, "Nenhuma campanha salva."));
    });

  // Painel

  function toggle(open, starter) {
    byId("assistant-panel").hidden = !open;
    byId("assistant-toggle").hidden = open;
    byId("assistant-toggle").setAttribute("aria-expanded", String(open));
    if (!open) {
      byId("assistant-toggle").focus();
      return;
    }
    const input = byId("assistant-text");
    if (starter && !input.value) input.value = starter;
    input.focus();
  }

  A.modules.assistant = {
    init() {
      byId("assistant-toggle").addEventListener("click", () => toggle(true));
      byId("assistant-close").addEventListener("click", () => toggle(false));
      byId("assistant-panel").addEventListener("keydown", (e) => {
        if (e.key === "Escape") toggle(false);
      });
      document.querySelectorAll("[data-open-assistant]").forEach((b) =>
        b.addEventListener("click", () => toggle(true, b.dataset.openAssistant))
      );
      byId("assistant-reset").addEventListener("click", reset);
      byId("assistant-form").addEventListener("submit", submit);
      byId("assistant-text").addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
          e.preventDefault();
          byId("assistant-form").requestSubmit();
        }
      });
      byId("assistant-file").addEventListener("change", async (e) => {
        const file = e.target.files[0];
        if (file) setPhoto(await A.shrinkPhoto(file));
      });
      A.dictate({
        button: byId("assistant-mic"), input: byId("assistant-text"), idle: "Falar", active: "Parar",
        show: (text, isError = false) => say("assistant-feedback", text, !isError),
      });
      byId("assistant-photo-remove").addEventListener("click", () => setPhoto(null));
      window.addEventListener("beforeunload", (e) => {
        if (openCards().length) e.preventDefault();
      });
      bubble("assistant", HELLO);
    },
    ...onTab("campaigns", loadCampaigns),
  };
})();
