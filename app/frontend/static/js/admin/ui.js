/* Pecas de tela compartilhadas pelos modulos do painel. Todo texto entra por textContent. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A) return;

  /** el("button", { class: "x", onclick: fn }, "texto", outroElemento) */
  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    Object.entries(attrs).forEach(([key, value]) => {
      if (value === null || value === undefined || value === false) return;
      if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else if (key === "class") node.className = value;
      else if (key in node && typeof value !== "string") node[key] = value;
      else node.setAttribute(key, value === true ? "" : value);
    });
    node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
    return node;
  }

  /** `confirm`: o que vai mudar. Com ele, o aviso padrao aparece antes de executar. */
  function button(label, onclick, kind = "ghost", confirm = null) {
    return el("button", { type: "button", class: `admin-btn admin-btn-${kind}`, onclick, "data-confirm": confirm }, label);
  }

  /** Aviso unico do painel. Os textos dos botoes e o titulo sao sempre os mesmos; so muda a frase do meio. */
  const CONFIRM = { title: "Deseja continuar?", yes: "Sim, continuar", no: "Não, deixar como está" };

  function ask(text) {
    const dialog = document.getElementById("confirm-dialog");
    document.getElementById("confirm-text").textContent = text;
    dialog.returnValue = "";
    dialog.showModal();
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "yes"), { once: true });
    });
  }

  /** Todo botao, caixa ou formulario com data-confirm passa pelo aviso. Sem "Sim", a acao nem comeca. */
  function guardChanges() {
    const allowed = new WeakSet();
    const guard = async (event, node, repeat) => {
      if (!node || allowed.delete(node)) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (!(await ask(node.dataset.confirm))) return;
      allowed.add(node);
      repeat();
      allowed.delete(node);
    };
    document.addEventListener("click", (e) => {
      const node = e.target.closest?.("[data-confirm]:not(form)");
      guard(e, node, () => node.click());
    }, true);
    document.addEventListener("submit", (e) => {
      const form = e.target.closest("form[data-confirm]");
      const by = e.submitter;
      guard(e, form, () => form.requestSubmit(by));
    }, true);
  }

  /** Tabela com rotulo em cada celula, para virar cartao no celular. */
  function table(headers, rows, emptyText) {
    if (!rows.length) return el("p", { class: "ax-empty" }, emptyText);
    return el(
      "div",
      { class: "ax-table-wrap" },
      el(
        "table",
        { class: "admin-table ax-stack-table" },
        el("thead", {}, el("tr", {}, headers.map((h) => el("th", { scope: "col" }, h)))),
        el(
          "tbody",
          {},
          rows.map((cells) =>
            el("tr", {}, cells.map((cell, i) => el("td", { "data-label": headers[i] }, cell ?? "—")))
          )
        )
      )
    );
  }

  function fill(id, ...nodes) {
    const box = document.getElementById(id);
    if (box) box.replaceChildren(...nodes.flat().filter(Boolean));
    return box;
  }

  function say(id, text, ok = true) {
    const box = document.getElementById(id);
    if (!box) return;
    box.setAttribute("role", ok ? "status" : "alert");
    box.className = `ax-feedback ${ok ? "is-ok" : "is-error"}`;
    box.textContent = text;
  }

  /** Executa a acao com o botao travado e mostra o resultado em `feedbackId`. */
  async function run(btn, feedbackId, action, okText) {
    if (btn) btn.disabled = true;
    say(feedbackId, "");
    try {
      const result = await action();
      if (okText) say(feedbackId, okText);
      return result;
    } catch (err) {
      say(feedbackId, err.message, false);
      return undefined;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  const send = (url, method, body) =>
    A.adminApi(url, { method, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });

  /** Carrega o modulo quando a aba abre, e nao na abertura do painel. */
  function onTab(panel, load) {
    const isOpen = () => document.querySelector(`[data-tab-panel="${panel}"]`)?.hidden === false;
    document.addEventListener("admin:tab", (e) => {
      if (e.detail === panel) load();
    });
    return { load: () => (isOpen() ? load() : null) };
  }

  const channelName = (channel) => (channel.startsWith("whatsapp") ? "WhatsApp" : channel === "instagram" ? "Instagram" : "Site");

  const isoDate = (date) =>
    `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;

  /** Abas dentro de uma pagina: [data-ax-tabs="grupo"] mostra o [data-ax-view="grupo:aba"] escolhido. */
  function openSection(group, name, focus = false) {
    const bar = document.querySelector(`[data-ax-tabs="${group}"]`);
    if (!bar?.querySelector(`[data-ax-tab="${name}"]`)) return;
    bar.querySelectorAll("[data-ax-tab]").forEach((tab) => {
      const on = tab.dataset.axTab === name;
      tab.setAttribute("aria-selected", String(on));
      tab.tabIndex = on ? 0 : -1;
      if (on && focus) tab.focus();
      document.querySelector(`[data-ax-view="${group}:${tab.dataset.axTab}"]`).hidden = !on;
    });
  }

  A.modules.sections = {
    init() {
      guardChanges();
      showImageAi(document.body.dataset.aiImages === "on");
      document.querySelectorAll("[data-ax-tabs]").forEach((bar) => {
        const tabs = [...bar.querySelectorAll("[data-ax-tab]")];
        const open = (tab, focus) => openSection(bar.dataset.axTabs, tab.dataset.axTab, focus);
        bar.addEventListener("click", (e) => {
          const tab = e.target.closest("[data-ax-tab]");
          if (tab) open(tab);
        });
        bar.addEventListener("keydown", (e) => {
          const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
          if (!step) return;
          e.preventDefault();
          open(tabs[(tabs.indexOf(document.activeElement) + step + tabs.length) % tabs.length], true);
        });
      });
      // Volta do login do Mercado Pago: abre direto nele
      const params = new URLSearchParams(window.location.search);
      if (["mp", "mp_error"].some((name) => params.has(name))) openSection("integracoes", "mercadopago");
    },
  };

  /** Dinheiro sempre com centavos. O que custa menos de um centavo diz isso, em vez de virar zero. */
  const reais = (value) => {
    if (value === null || value === undefined) return "Sem preço";
    if (value > 0 && value < 0.01) return "menos de R$ 0,01";
    return Number(value).toLocaleString("pt-BR", { style: "currency", currency: "BRL" });
  };

  /** Criar imagem com IA e cobrado: desligada em Funcoes da IA, a opcao some das telas. */
  function showImageAi(enabled) {
    document.querySelectorAll("[data-ai-image]").forEach((box) => { box.hidden = !enabled; });
    const option = document.getElementById("wm-prod-generate-image-opt");
    if (option && !(enabled && option.dataset.userTouched)) option.checked = enabled;
  }

  /** Ajustes do atendimento da IA: os mesmos campos nas duas conexoes do WhatsApp. */
  const conversation = (() => {
    const names = ["read_image", "read_audio", "typing", "read_wait", "reply_wait"];
    const field = (prefix, name) => document.getElementById(`${prefix}-${name.replace("_", "-")}`);
    return {
      fill(prefix, values) {
        names.forEach((name) => {
          const input = field(prefix, name);
          if (input.type === "checkbox") input.checked = values[name];
          else input.value = String(values[name]);
        });
      },
      read: (prefix) => Object.fromEntries(names.map((name) => {
        const input = field(prefix, name);
        return [name, input.type === "checkbox" ? input.checked : Number(input.value)];
      })),
    };
  })();

  A.ui = { CONFIRM, ask, reais, showImageAi, openSection, el, button, table, fill, say, run, send, onTab, isoDate, channelName, conversation };
})();
