/* Aba IA: chaves dos provedores e qual modelo faz cada funcao. Toda troca pede o codigo do autenticador. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A?.ui || !document.getElementById("ai-models")) return;
  const { el, button, table, fill, run, say, send } = A.ui;
  const API = "/api/v1/admin/ai";
  const byId = (id) => document.getElementById(id);
  const AGENTS = {
    orchestrator: "Triagem", sales: "Vendas", product: "Produto", inventory: "Estoque", receiving_schedule: "Agendamento de recebimento",
    exchange: "Trocas", recruitment: "Vagas", operation_info: "Informações da operação", catalog_manager: "Gestão de catálogo",
    admin_assistant: "Assistente do painel", visao: "Leitura de fotos", texto_de_produto: "Texto de produto",
  };
  /** As cinco funcoes, na ordem da tela. `onLabel`: so existe nas que podem ser desligadas. */
  const FUNCTIONS = {
    chat: { name: "Conversa com clientes", about: "Responde no chat do site e no WhatsApp." },
    image: {
      name: "Imagens e logotipo", about: "Cria fotos de estúdio dos produtos e o logotipo.",
      onLabel: "Gerar imagens com IA (cobrado por imagem)",
    },
    search: {
      name: "Pesquisa na internet", about: "Procura a resposta fora da loja quando ela não está no catálogo nem nos PDFs.",
      onLabel: "Pesquisar quando a loja não tiver a resposta",
    },
    audio: { name: "Áudios", about: "Transforma em texto o que o cliente fala e a sua descrição por voz." },
    documents: { name: "Leitura de PDFs", about: "Encontra nos seus PDFs o trecho que responde à pergunta." },
  };
  const WAITING = {
    image: "Gerando uma imagem. Pode levar um minuto.", search: "Fazendo uma pesquisa de verdade.",
    audio: "Enviando um áudio de um segundo.", documents: "Comparando três textos curtos.",
  };
  const OUTCOMES = {
    answered: "Respondida com fonte", blocked_topic: "Assunto só da loja", no_reliable_answer: "Sem resposta segura",
    daily_limit: "Limite do dia", error: "Falhou",
  };
  const OTHER = "__outro";
  let data = null;

  const provider = (id) => data.providers.find((p) => p.id === id);
  const of = (p) => (p.id === "google" ? "do Google" : `da ${p.label}`);
  const usd = (n) => Number(n).toLocaleString("pt-BR", { maximumFractionDigits: 3 });
  const describe = (c) => `${c.model} (${provider(c.provider).label})`;
  const KEY_NOTES = {
    openrouter: "Aqui entram só os modelos gratuitos. Conta nova tem 50 usos por dia; quem já comprou 10 créditos tem 1.000. Cada mensagem do cliente gasta cerca de 3.",
    mistral: "A chave só responde com créditos ou plano pago na Mistral.",
  };
  const price = (p) => (p && !p.input && !p.output ? "gratuito" : p ? `US$ ${usd(p.input)} entrada, US$ ${usd(p.output)} saída por 1 milhão de tokens` : "sem preço cadastrado");
  const codeField = () =>
    el("label", { for: "ai-dialog-code" }, "Código do autenticador (2FA)",
      el("input", { id: "ai-dialog-code", class: "admin-input", type: "text", minlength: "6", maxlength: "32", inputmode: "numeric", autocomplete: "one-time-code", required: true }));
  const code = () => byId("ai-dialog-code").value.trim();
  const closeButton = (text = "Cancelar") => button(text, () => byId("ai-dialog").close());
  const modelName = (m) => `${m.id}${m.photos === false ? ", não lê fotos" : ""}`;

  function open(title, ...body) {
    byId("ai-dialog-title").textContent = title;
    say("ai-dialog-feedback", "");
    byId("ai-dialog").classList.remove("ax-confirm");
    fill("ai-dialog-body", body);
    if (!byId("ai-dialog").open) byId("ai-dialog").showModal();
  }

  async function finish(btn, action, message, feedback = "ai-models-feedback") {
    const next = await run(btn, "ai-dialog-feedback", action);
    if (!next) return;
    byId("ai-dialog").close();
    render(next);
    say(feedback, message);
  }

  /** O aviso padrao do painel, com o codigo do autenticador junto quando a mudanca pede. */
  function openConfirm(text, onYes, needsCode = true) {
    const form = el("form", { class: "ax-form" }, el("p", {}, text), needsCode ? codeField() : null,
      el("div", { class: "ax-actions" }, button(A.ui.CONFIRM.no, () => byId("ai-dialog").close()),
        el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, A.ui.CONFIRM.yes)));
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      onYes(e.submitter);
    });
    open(A.ui.CONFIRM.title, form);
    byId("ai-dialog").classList.add("ax-confirm");
  }

  // Chave: o aviso sai no topo, que aparece em todas as abas
  const confirmWithCode = (text, action, message, feedback) => openConfirm(text, (btn) => finish(btn, action, message, feedback));

  // Empresas com limite gratuito, usadas na avaliacao e na melhoria
  const PAID = { groq: "meu plano do Groq é pago", openrouter: "já comprei 10 créditos ou mais no OpenRouter" };
  const freeNames = (ids) => ids.map((id) => ({ groq: "Groq", openrouter: "OpenRouter" })[id]).join(" e do ");
  const freePlan = {
    question: (ids) => {
      const text = ids.map((id) => PAID[id]).join(" e ");
      return text.charAt(0).toUpperCase() + text.slice(1);
    },
    /** No OpenRouter o limite do dia e da conta: dois modelos somam. No Groq cada modelo tem o seu. */
    isOver: (id, rows, paid) => {
      const mine = rows.filter((row) => row.model.startsWith(`${id}:`));
      return mine.some((row) => row.over_free_day)
        || (id === "openrouter" && mine.reduce((sum, row) => sum + row.calls, 0) > (paid ? 1000 : 50));
    },
    share: (ids) => `No plano gratuito do ${freeNames(ids)}, a avaliação usa parte do limite do dia, o mesmo que atende os clientes.`,
    over: (ids) => `Isto pode passar do limite do ${freeNames(ids)} por dia e parar no meio.`,
  };

  function openKey(p) {
    const form = el("form", { class: "ax-form", "data-confirm": `A IA passa a usar esta chave ${of(p)}.` },
      el("p", {}, `Crie uma chave só para a loja, com limite de gasto, no `,
        el("a", { href: p.key_page, target: "_blank", rel: "noopener noreferrer" }, `site ${of(p)}`),
        ". Ela é guardada cifrada e não aparece mais na tela."),
      KEY_NOTES[p.id] ? el("p", { class: "ax-note" }, KEY_NOTES[p.id]) : null,
      el("label", { for: "ai-dialog-key" }, "Chave",
        el("input", { id: "ai-dialog-key", class: "admin-input", type: "password", minlength: "20", maxlength: "300", autocomplete: "off", required: true })),
      codeField(),
      el("div", { class: "ax-actions" }, closeButton(), el("button", { type: "submit", class: "admin-btn admin-btn-primary" }, "Conferir e salvar")));
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      finish(e.submitter, () => send(`${API}/keys/${p.id}`, "PUT", { api_key: byId("ai-dialog-key").value.trim(), code: code() }),
        `Chave ${of(p)} conferida e salva. Já está valendo, sem reiniciar a loja.`, "ai-usage-feedback");
    });
    open(`Chave ${of(p)}`, form);
  }

  const SKIP = { ok: "pickup", label: "Não testado" };
  function results(result) {
    return el("div", { class: "ax-test" },
      result.steps.map((s) => {
        const pill = s.ok === null ? SKIP : s.ok ? { ok: "approved", label: "Passou" } : { ok: "pending", label: "Falhou" };
        return el("div", { class: "ax-test-row" },
          el("span", { class: `status-pill ${pill.ok}` }, pill.label),
          el("div", {}, el("strong", {}, s.label), s.ok === false ? el("p", {}, s.detail) : null),
          s.seconds === null ? null : el("span", { class: "ax-test-time" }, `${usd(s.seconds)} s`));
      }),
      result.cost_brl === null ? null
        : el("p", { class: "admin-card-sub" }, `Custo do teste: ${A.ui.reais(result.cost_brl)}.`));
  }

  /** `preset`: modelo ja escolhido em outra tela, como o vencedor da avaliacao. */
  function openSwitch(slot, title, preset = null) {
    const isAgent = !(slot in FUNCTIONS);
    const isSearch = slot === "search";
    const { onLabel } = FUNCTIONS[slot] || {};
    const current = isAgent ? data.agents[slot] : choiceOf(slot);
    const isOn = slot === "image" ? data.image.enabled : data.web_search.enabled;
    const listOf = (p) => (slot === "image" ? p.image_models : p.function_models[slot] || p.chat_models);
    // Para as fotos so entra modelo que le imagem
    const modelsOf = (p) => (slot === "visao" ? listOf(p).filter((m) => m.photos) : listOf(p));
    const options = data.providers.filter((p) => modelsOf(p).length);
    const others = data.providers.filter((p) => !options.includes(p)).map((p) => p.label);
    const select = (id, items) => el("select", { id, class: "admin-input" }, items.map(([value, text]) => el("option", { value }, text)));

    const enabled = onLabel ? el("input", { type: "checkbox", id: "ai-dialog-enabled", checked: isOn }) : null;
    const limit = isSearch
      ? el("input", { type: "number", id: "ai-dialog-limit", class: "admin-input", min: "1", max: "1000", required: true, value: String(data.web_search.daily_limit) })
      : null;
    const limitField = limit ? el("label", { for: "ai-dialog-limit" }, "Máximo de pesquisas por dia", limit) : null;
    const who = select("ai-dialog-provider", [
      ...(isAgent ? [["", "Usar o modelo geral da conversa"]] : []),
      ...options.map((p) => [p.id, p.key.configured ? p.label : `${p.label} (sem chave)`]),
    ]);
    const which = el("select", { id: "ai-dialog-model", class: "admin-input" });
    const other = el("input", { id: "ai-dialog-other", class: "admin-input", type: "text", maxlength: "80", placeholder: "Nome exato do modelo", "aria-label": "Nome exato do modelo" });
    const priceNote = el("p", { class: "admin-card-sub" });
    const testBox = el("div", {});
    const confirmBox = el("div", { class: "ax-form" });
    const modelField = el("label", { for: "ai-dialog-model" }, "Modelo", which);
    const keyButton = button("Conectar chave", () => openKey(provider(who.value)), "primary");
    const testButton = button("Testar modelo", test);
    const submit = button("Colocar em uso", () => save(), "primary", "Esta função da IA muda agora, para todos os clientes.");
    const lock = (on) => { submit.disabled = on; submit.title = on ? "Teste o modelo antes" : ""; };
    const photoNote = el("p", { class: "ax-note" });
    let save = () => undefined;

    const off = () => (enabled && !enabled.checked) || !who.value;
    const chosen = () => ({ provider: who.value, model: which.value === OTHER ? other.value.trim() : which.value });

    function fillModels() {
      const p = provider(who.value);
      if (!p) return;
      const list = [...modelsOf(p)];
      if (current?.provider === p.id && !list.some((m) => m.id === current.model)) list.unshift({ id: current.model });
      which.replaceChildren(...list.map((m) => el("option", { value: m.id }, modelName(m))), el("option", { value: OTHER }, "Outro (digitar o nome)"));
      if (current?.provider === p.id) which.value = current.model;
    }

    function refresh() {
      const p = provider(who.value);
      say("ai-dialog-feedback", "");
      testBox.replaceChildren();
      confirmBox.replaceChildren();
      submit.textContent = "Colocar em uso";
      lock(true);
      who.parentElement.hidden = Boolean(enabled && !enabled.checked);
      if (limitField) limitField.hidden = !enabled.checked;
      modelField.hidden = off();
      other.hidden = off() || which.value !== OTHER;
      priceNote.hidden = off();
      const keepsPhotos = slot === "chat" && !data.agents.visao && listOf(p || { chat_models: [], function_models: {} }).find((m) => m.id === which.value)?.photos === false;
      photoNote.hidden = !keepsPhotos;
      photoNote.textContent = keepsPhotos ? `Este modelo não lê fotos. As fotos dos clientes continuam com ${describe(current)}.` : "";
      priceNote.textContent = p && !off() ? priceText(which.value, listOf(p)) : "";
      testButton.hidden = off() || !p.key.configured;
      keyButton.hidden = off() || p.key.configured;
      if (off()) askCode();
      else if (!p.key.configured) say("ai-dialog-feedback", `Falta a chave ${of(p)}. Conecte-a para testar o modelo.`, false);
    }

    /** Ultimo passo: aviso de privacidade, quando a empresa e nova, e o codigo. */
    function askCode() {
      const p = off() ? null : provider(who.value);
      const search = data.web_search;
      const newSearch = isSearch && !off() && search.notice_version !== search.current_notice_version;
      const notices = [...(newSearch ? search.notice : []), ...(p?.notice && !p.notice_accepted ? p.notice : [])];
      submit.textContent = off() ? "Salvar" : "Colocar em uso";
      lock(false);
      confirmBox.replaceChildren(
        ...(slot === "documents" ? [el("p", { class: "ax-note" }, "Ao confirmar, todos os PDFs são lidos de novo com este modelo. Com muitas páginas, leva alguns minutos e tem custo. Até terminar, as buscas usam o modelo atual.")] : []),
        ...(notices.length ? [
          el("div", { class: "ax-notice" }, notices.map((n) => el("div", {}, el("h3", {}, n.title), el("p", {}, n.text)))),
          el("label", { class: "ax-check", for: "ai-dialog-accept" }, el("input", { type: "checkbox", id: "ai-dialog-accept" }), "Li e quero continuar"),
        ] : []),
        codeField());

      save = () => {
        if (limit && !off() && !limit.reportValidity()) return undefined;
        if (notices.length && !byId("ai-dialog-accept").checked) return say("ai-dialog-feedback", "Marque que leu o aviso para continuar.", false);
        if (!byId("ai-dialog-code").reportValidity()) return undefined;
        const general = isAgent && !who.value;
        // Imagem desligada guarda o modelo que ja estava
        const choice = general ? null : off() ? { provider: current.provider, model: current.model } : chosen();
        return finish(submit, () => send(`${API}/models/${slot}`, "PUT", {
          choice, code: code(), notice_version: notices.length ? data.notice_version : null, enabled: enabled ? enabled.checked : null,
          ...(isSearch ? { daily_limit: Number(limit.value), search_notice_version: search.current_notice_version } : {}),
        }), slot === "documents" ? "Lendo os PDFs com o modelo novo. Esta tela avisa quando terminar." : "Pronto, a mudança já vale.");
      };
    }

    async function test() {
      confirmBox.replaceChildren();
      lock(true);
      if (which.value === OTHER && !other.value.trim()) return say("ai-dialog-feedback", "Digite o nome do modelo.", false);
      testBox.replaceChildren(el("p", { class: "admin-card-sub", role: "status" }, WAITING[slot] || "Testando com dados inventados. Leva alguns segundos."));
      const asked = JSON.stringify(chosen());
      const result = await run(testButton, "ai-dialog-feedback", () => send(`${API}/models/test`, "POST", { use: isAgent ? "chat" : slot, ...chosen() }));
      // A pessoa trocou o modelo na tela enquanto o teste rodava
      if (asked !== JSON.stringify(chosen())) return undefined;
      testBox.replaceChildren(...(result ? [results(result)] : []));
      if (result?.passed) askCode();
      else if (result) say("ai-dialog-feedback", onLabel && !isOn ? "O teste não passou. A função continua desligada." : "Este modelo não passou. O atual continua em uso.", false);
      return undefined;
    }

    who.addEventListener("change", () => { fillModels(); refresh(); });
    which.addEventListener("change", refresh);
    other.addEventListener("input", refresh);
    enabled?.addEventListener("change", refresh);
    open(title, el("div", { class: "ax-form" },
      enabled ? el("label", { class: "ax-check", for: "ai-dialog-enabled" }, enabled, onLabel) : null,
      el("label", { for: "ai-dialog-provider" }, "Empresa", who), modelField, other, priceNote, photoNote, limitField,
      others.length ? el("p", { class: "admin-card-sub" }, `Não fazem esta função aqui: ${others.join(", ")}.`) : null,
      el("p", { class: "admin-card-sub" }, "Para trocar: escolha o modelo, teste e coloque em uso com o código do autenticador."),
      el("div", {}, testButton, keyButton), testBox, confirmBox, el("div", { class: "ax-actions" }, closeButton(), submit)));
    who.value = preset?.provider ?? current?.provider ?? "";
    fillModels();
    if (preset) {
      const known = [...which.options].some((option) => option.value === preset.model);
      which.value = known ? preset.model : OTHER;
      if (!known) other.value = preset.model;
    }
    refresh();
  }

  const choiceOf = (slot) => (slot in data.functions ? data.functions[slot] : data[slot]);

  function priceText(model, list) {
    if (model === "gpt-transcribe") return "Preço: cobrado por minuto de áudio. Não entra no gasto estimado.";
    return `Preço: ${price(list.find((m) => m.id === model)?.price)}.`;
  }

  function goBack(slot, name) {
    const before = data.previous[slot];
    confirmWithCode(`${name} volta a usar ${before ? describe(before) : "o modelo geral da conversa"}.`,
      () => send(`${API}/models/${slot}/previous`, "POST", { code: code() }), "Pronto, o modelo anterior voltou.");
  }

  /** Sem a chave da empresa escolhida, a linha ja oferece conectar. */
  function connectButton(slot) {
    const p = slot in FUNCTIONS && provider(choiceOf(slot).provider);
    return p && !p.key.configured ? button("Conectar chave", () => openKey(p), "primary") : null;
  }

  const changeButtons = (slot, name) =>
    el("div", { class: "ax-actions" }, connectButton(slot), button(slot in FUNCTIONS && slot !== "chat" ? "Configurar" : "Trocar modelo", () => openSwitch(slot, name)),
      slot === "chat" || A.aiLive?.TALKS.includes(slot) ? button("Testar conversa", () => A.aiLive.open(slot)) : null,
      slot in data.previous && slot !== "search" && slot !== "documents" ? button("Voltar ao anterior", () => goBack(slot, name)) : null);

  function situation(slot) {
    const pill = (kind, text, note) => el("div", {}, el("span", { class: `status-pill ${kind}` }, text), note ? el("p", { class: "admin-card-sub" }, note) : null);
    const search = data.web_search;
    if (slot === "image" && !data.image.enabled) return pill("pickup", "Desligada");
    if (slot === "search" && !search.enabled) return pill("pickup", "Desligada", search.waiting_test ? "Falta passar no teste." : "");
    if (slot === "search") return pill("approved", "Ligada", `Hoje: ${search.searches_today} de ${search.daily_limit}.`);
    const { status, message } = data.documents_switch;
    if (slot === "documents" && status === "running") return pill("pending", "Lendo os PDFs");
    if (slot === "documents" && status !== "idle") return pill("approved", "Ligada", message);
    const key = provider(choiceOf(slot).provider).key.configured;
    return key ? pill("approved", "Ligada") : pill("pending", "Sem chave");
  }

  function lastSearches() {
    const { recent } = data.web_search;
    if (!recent.length) return null;
    return el("details", { class: "ax-details" }, el("summary", {}, "Últimas pesquisas na internet"),
      table(["Quando", "Pergunta", "Resultado"], recent.map((r) => [
        new Date(r.created_at).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" }), r.query, OUTCOMES[r.outcome] || r.outcome,
      ]), ""));
  }

  /** Enquanto os PDFs sao lidos de novo, confere a cada 5 segundos. */
  let watching = null;
  function watchDocuments() {
    clearTimeout(watching);
    if (data.documents_switch.status !== "running") return;
    watching = setTimeout(async () => {
      try {
        render((await A.adminApi(API)).models);
      } catch {
        watchDocuments();
      }
    }, 5000);
  }

  function render(next) {
    data = next;
    watchDocuments();
    A.ui.showImageAi(data.image.enabled);
    const google = provider("google");
    fill("ai-start", google.key.configured ? null : el("section", { class: "admin-card" },
      el("h2", { class: "admin-card-title" }, "Conecte a chave do Google para ligar a IA"),
      el("p", { class: "admin-card-sub" }, "O Gemini já vem escolhido, mas só funciona com a sua chave. A loja confere a chave, guarda cifrada e começa a usar na hora."),
      button("Conectar chave do Google", () => openKey(google), "primary")));
    fill("ai-providers", table(["Empresa", "Chave", ""], data.providers.map((p) => [
      el("strong", {}, p.label),
      p.key.configured ? `${p.key.masked} (${p.key.source === "panel" ? "salva no painel" : "do arquivo .env"})` : "Não conectada",
      el("div", { class: "ax-actions" }, button(p.key.configured ? "Trocar chave" : "Conectar", () => openKey(p)),
        p.id !== "google" && p.key.source === "panel"
          ? button("Remover", () => confirmWithCode(`A chave ${of(p)} é apagada daqui. Apague também no site da empresa.`,
              () => send(`${API}/keys/${p.id}/remove`, "POST", { code: code() }), "Chave removida.", "ai-usage-feedback"), "danger")
          : null),
    ]), ""));
    fill("ai-models",
      table(["Função", "Situação", "Modelo", ""], Object.entries(FUNCTIONS).map(([slot, f]) => [
        el("div", {}, el("strong", {}, f.name), el("p", { class: "admin-card-sub" }, f.about)),
        situation(slot), describe(choiceOf(slot)), changeButtons(slot, f.name),
      ]), ""),
      lastSearches());
    fill("ai-agents",
      table(["Agente", "Modelo em uso", ""], Object.entries(data.agents).map(([name, own]) =>
        [el("strong", {}, AGENTS[name] || name), own ? describe(own) : `${describe(data.chat)}, o mesmo da conversa`, changeButtons(name, AGENTS[name] || name)]), ""));
  }

  A.aiModels = { data: () => data, render, openSwitch, openDialog: open, openConfirm, codeField, code, closeButton, freePlan };
})();
