/* Seguranca e sistema, Logs: a explicacao para o gestor e, ao lado, as linhas originais que nunca mudam. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  const box = document.getElementById("logs-explained");
  if (!A || !box) return;
  const { el, button, fill, table, run, openSection } = A.ui;
  const API = "/api/v1/admin/store/logs";
  const FEEDBACK = "logs-feedback";
  const byId = (id) => document.getElementById(id);
  const number = (n) => Number(n).toLocaleString("pt-BR");
  const PERIODS = { today: "Hoje", yesterday: "Ontem", "7days": "7 dias" };
  const WEIGHTS = {
    urgent: ["Precisa de você", "ax-order-cancelled"], watch: ["Vale acompanhar", "pending"], handled: ["Resolvido sozinho", "delivered"],
  };
  const LEVELS = { DEBUG: "Detalhe", INFO: "Rotina", WARNING: "Aviso", ERROR: "Erro", CRITICAL: "Erro grave" };
  const SEALS = { changed: "Linha alterada depois de gravada", unknown: "Sem como conferir: a chave do sistema mudou" };
  const SHOW = 30;
  let period = "today";
  let event = null;
  // De qual explicacao a pessoa saiu e em que altura da tela ela estava
  let origin = null;
  let page = 1;
  let all = false;

  const pill = ([text, kind]) => el("span", { class: `status-pill ${kind}` }, text);

  function drawPeriods() {
    document.querySelectorAll("[data-log-periods]").forEach((bar) => bar.replaceChildren(...Object.entries(PERIODS).map(([key, label]) =>
      el("button", { type: "button", class: `seg-btn${key === period ? " active" : ""}`, "aria-pressed": String(key === period),
        onclick: () => { period = key; event = null; origin = null; page = 1; all = false; load(); } }, label))));
  }

  function eventCard(item) {
    return el("article", { class: "ax-pick" },
      el("p", {}, pill(WEIGHTS[item.weight])),
      el("h3", {}, item.title),
      item.quote ? el("p", {}, `"${item.quote}"`) : null,
      item.where ? el("p", { class: "ax-sub" }, `Origem no sistema: ${item.where}`) : null,
      el("p", {}, `${number(item.count)} ${item.count === 1 ? "vez" : "vezes"}, ${item.when}.`),
      el("p", { class: "ax-sub" }, item.action),
      item.verified ? null : el("p", { class: "ax-note" }, "Esta explicação não bateu com o registro original. Confie nas linhas originais."),
      el("div", { class: "ax-actions" }, button("Ver linhas originais", (e) => {
        event = item; page = 1;
        origin = { button: e.currentTarget, top: e.currentTarget.getBoundingClientRect().top };
        openSection("logs", "original", true);
        loadRecords();
      })));
  }

  function renderExplained(d) {
    const { urgent, watch, handled } = d.weights;
    const shown = all ? d.events : d.events.slice(0, SHOW);
    const headline = urgent ? `${number(urgent)} ${urgent === 1 ? "assunto precisa" : "assuntos precisam"} de você.` : d.events.length ? "Nada precisa de você agora." : "Nenhum aviso e nenhum erro neste período.";
    fill("logs-explained",
      el("p", { class: `ax-verdict ${urgent ? "is-stop" : "is-ok"}` }, headline),
      el("div", { class: "ax-stats" }, [["Vale acompanhar", watch], ["Resolvidos sozinhos", handled], ["Registros de rotina", d.routine], ["Total de registros", d.records]]
        .map(([label, value]) => el("div", {}, el("span", {}, label), el("strong", {}, number(value))))),
      proof(d),
      shown.map(eventCard),
      d.events.length > shown.length ? el("div", { class: "ax-actions" }, button(`Mostrar os outros ${number(d.events.length - shown.length)}`, () => { all = true; renderExplained(d); })) : null);
  }

  /** O que a conferencia garante, dito como foi feito. */
  function proof(d) {
    if (d.changed) return el("p", { class: "ax-note" }, `Atenção: ${number(d.changed)} ${d.changed === 1 ? "linha foi alterada" : "linhas foram alteradas"} depois de gravada. Abra o registro original e mostre a quem cuida do sistema.`);
    if (!d.complete) return el("p", { class: "ax-note" }, "A conferência achou diferença entre as explicações e o registro. Confie no registro original.");
    if (d.not_checked) return el("p", { class: "ax-note" }, `${number(d.not_checked)} linhas são de antes da troca da chave do sistema, e o selo delas não pode ser conferido.`);
    return d.records ? el("p", { class: "ax-sub" }, "Conferido: todo aviso e todo erro do registro original está aqui, com a mesma quantidade e o mesmo horário.") : null;
  }

  /** Volta para a mesma explicacao, na mesma altura da tela. */
  function goBack() {
    const { button: from, top } = origin;
    event = null;
    origin = null;
    page = 1;
    openSection("logs", "explicado");
    from.focus({ preventScroll: true });
    window.scrollBy({ top: from.getBoundingClientRect().top - top, behavior: "instant" });
    loadRecords();
  }

  const time = (iso) => new Date(iso).toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });

  function renderRecords(d) {
    const move = (step) => { page += step; loadRecords(); };
    fill("logs-records",
      event ? el("p", { class: "ax-note" }, `Só as linhas de: ${event.title}.`) : null,
      origin ? el("div", { class: "ax-actions" }, button("Voltar", goBack), event ? button("Ver todas", () => { event = null; page = 1; loadRecords(); }) : null) : null,
      el("p", { class: "ax-sub" }, `${number(d.total)} ${d.total === 1 ? "linha" : "linhas"}, da mais nova para a mais antiga. Página ${page} de ${d.pages}.`),
      table(["Horário", "Tipo", "Origem", "Registro"], d.records.map((line) => [
        time(line.time), LEVELS[line.level] || line.level, line.where,
        el("div", { class: "ax-log-line" }, el("code", {}, line.message),
          line.error ? el("span", { class: "ax-sub" }, [line.error, ...line.path].join(" | ")) : null,
          SEALS[line.seal] ? el("span", { class: "ax-feedback is-error" }, SEALS[line.seal]) : null),
      ]), "Nenhuma linha com este filtro."),
      el("div", { class: "ax-actions" }, page > 1 ? button("Mais novas", () => move(-1)) : null, page < d.pages ? button("Mais antigas", () => move(1)) : null));
  }

  const loadRecords = () => run(null, FEEDBACK, async () => {
    const query = new URLSearchParams({ period, page, level: byId("logs-level").value, search: byId("logs-search").value.trim() });
    if (event) query.set("event", event.id);
    renderRecords(await A.adminApi(`${API}/records?${query}`));
  });

  async function load() {
    drawPeriods();
    await run(null, FEEDBACK, async () => renderExplained(await A.adminApi(`${API}?period=${period}`)));
    await loadRecords();
  }

  byId("logs-filter").addEventListener("submit", (e) => { e.preventDefault(); page = 1; loadRecords(); });
  // So carrega com a area aberta pelo 2FA, e quando a aba e escolhida
  byId("axt-geral-logs").addEventListener("click", () => { event = null; origin = null; page = 1; load(); });
  document.addEventListener("admin:security-open", () => { if (byId("axt-geral-logs").getAttribute("aria-selected") === "true") load(); });
  document.addEventListener("admin:security-closed", () => { event = null; origin = null; page = 1; fill("logs-explained"); fill("logs-records"); });
})();
