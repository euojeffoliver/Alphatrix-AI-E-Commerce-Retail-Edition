/* Tela inicial do painel: numeros, graficos e pedidos recentes. */
(function () {
  "use strict";

  const A = window.AlphatrixAdmin;
  if (!A) return;

  const { adminApi, formatBRL, formatCompactBRL, svgEl } = A;

  const dashboardState = {
    period: "7d",
    channel: "all",
    chartMode: "revenue",
    orderStatus: "all",
    orderSearch: "",
    data: null,
  };

  function animateValue(el, target, formatter) {
    if (!el) return;
    const duration = 420;
    const startVal = Number(el.dataset.lastVal || 0);
    el.dataset.lastVal = String(target);
    const startTs = performance.now();

    function step(now) {
      const progress = Math.min(1, (now - startTs) / duration);
      const eased = 1 - Math.pow(1 - progress, 3);
      const current = startVal + (target - startVal) * eased;
      el.textContent = formatter(current);
      if (progress < 1) requestAnimationFrame(step);
      else el.textContent = formatter(target);
    }
    requestAnimationFrame(step);
  }

  // O azul antigo da marca vira a cor principal do tema da loja
  function themeColor(color) {
    return color === "#0b3d91" ? "var(--ax-primary, #0f1115)" : color;
  }

  function renderSparkline(mountId, values, strokeColor) {
    const mount = document.getElementById(mountId);
    if (!mount || !Array.isArray(values) || values.length < 2) return;
    mount.textContent = "";

    const w = 68;
    const h = 28;
    const pad = 3;
    const min = Math.min(...values);
    const max = Math.max(...values);
    const span = Math.max(1, max - min);

    const pts = values.map((v, i) => {
      const x = pad + (i / (values.length - 1)) * (w - pad * 2);
      const y = h - pad - ((v - min) / span) * (h - pad * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });

    const svg = svgEl("svg", { viewBox: `0 0 ${w} ${h}`, width: w, height: h });
    const poly = svgEl("polyline", {
      fill: "none",
      stroke: strokeColor,
      "stroke-width": 2.4,
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      points: pts.join(" "),
    });
    svg.appendChild(poly);
    mount.appendChild(svg);
  }

  function renderRevenueChart() {
    const mount = document.getElementById("revenue-svg-mount");
    const tooltip = document.getElementById("chart-tooltip");
    const series = dashboardState.data?.series || [];
    if (!mount || !series.length) return;
    mount.textContent = "";

    const mode = dashboardState.chartMode;
    const values = series.map((pt) => (mode === "revenue" ? pt.revenue : pt.orders));
    const maxVal = Math.max(...values, 1) * 1.14;

    const w = 560;
    const h = 250;
    const padL = 56;
    const padR = 20;
    const padT = 18;
    const padB = 34;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    const svg = svgEl("svg", { viewBox: `0 0 ${w} ${h}`, class: "revenue-svg" });
    const defs = svgEl("defs");
    const grad = svgEl("linearGradient", { id: "axAreaGrad", x1: "0", y1: "0", x2: "0", y2: "1" });
    grad.appendChild(svgEl("stop", { offset: "0%", "stop-color": "var(--ax-accent, #ff4d00)", "stop-opacity": "0.26" }));
    grad.appendChild(svgEl("stop", { offset: "100%", "stop-color": "#0f1115", "stop-opacity": "0.02" }));
    defs.appendChild(grad);
    svg.appendChild(defs);

    const steps = 4;
    for (let i = 0; i <= steps; i++) {
      const ratio = i / steps;
      const y = padT + plotH - ratio * plotH;
      svg.appendChild(svgEl("line", { x1: padL, y1: y, x2: w - padR, y2: y, class: "chart-grid-line" }));
      const label = svgEl("text", { x: padL - 8, y: y + 4, "text-anchor": "end", class: "chart-axis-text" });
      const tickVal = maxVal * ratio;
      label.textContent = mode === "revenue" ? formatCompactBRL(tickVal) : `${Math.round(tickVal)}`;
      svg.appendChild(label);
    }

    const coords = series.map((pt, idx) => {
      const x = series.length === 1 ? padL + plotW / 2 : padL + (idx / (series.length - 1)) * plotW;
      const val = mode === "revenue" ? pt.revenue : pt.orders;
      const y = padT + plotH - (val / maxVal) * plotH;
      return { x, y, pt };
    });

    const linePath = coords
      .map((c, idx) => `${idx === 0 ? "M" : "L"} ${c.x.toFixed(1)} ${c.y.toFixed(1)}`)
      .join(" ");
    const areaPath = `${linePath} L ${coords[coords.length - 1].x.toFixed(1)} ${(padT + plotH).toFixed(1)} L ${coords[0].x.toFixed(1)} ${(padT + plotH).toFixed(1)} Z`;
    svg.appendChild(svgEl("path", { d: areaPath, fill: "url(#axAreaGrad)" }));
    svg.appendChild(svgEl("path", { d: linePath, class: "chart-line-path" }));

    coords.forEach(({ x, y, pt }) => {
      const xLabel = svgEl("text", { x, y: h - 10, "text-anchor": "middle", class: "chart-axis-text" });
      xLabel.textContent = pt.label;
      svg.appendChild(xLabel);

      const node = svgEl("circle", { cx: x, cy: y, r: 5.5, class: "chart-node" });
      const showTip = () => {
        if (!tooltip) return;
        tooltip.textContent = "";
        const title = document.createElement("strong");
        title.textContent = `${pt.label} · ${dashboardState.data.period_label}`;
        const l1 = document.createElement("div");
        l1.textContent = `Faturamento: ${formatBRL(pt.revenue)}`;
        const l2 = document.createElement("div");
        l2.textContent = `Vendas: ${pt.orders} pedidos`;
        const l3 = document.createElement("div");
        l3.textContent = `Ticket médio: ${formatBRL(pt.avg_ticket)}`;
        tooltip.append(title, l1, l2, l3);
        tooltip.hidden = false;
        node.setAttribute("r", "7.5");
      };
      const hideTip = () => {
        if (tooltip) tooltip.hidden = true;
        node.setAttribute("r", "5.5");
      };

      node.addEventListener("mouseenter", showTip);
      node.addEventListener("mouseleave", hideTip);
      node.addEventListener("click", showTip);
      svg.appendChild(node);
    });

    mount.appendChild(svg);
  }

  function textNode(tag, text, className = "") {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.textContent = text;
    return node;
  }

  function channelLegend(channel) {
    const swatch = textNode("span", "", "legend-swatch");
    swatch.style.background = themeColor(channel.color);
    const left = textNode("div", "", "legend-left");
    left.append(swatch, textNode("span", channel.label));
    const right = textNode("div", "", "legend-right");
    right.append(
      textNode("strong", `${channel.share}%`),
      textNode("small", `${formatCompactBRL(channel.revenue)} · ${channel.orders} ped.`)
    );
    const item = textNode("div", "", "legend-item");
    item.append(left, right);
    return item;
  }

  /** Rosca com a participacao de cada canal. O centro mostra o primeiro, o WhatsApp. */
  function channelDonut(channels) {
    const size = 136;
    const center = size / 2;
    const ring = { cx: center, cy: center, r: 48, fill: "none", "stroke-width": 16 };
    const length = 2 * Math.PI * ring.r;
    const svg = svgEl("svg", { viewBox: `0 0 ${size} ${size}`, width: size, height: size });
    svg.appendChild(svgEl("circle", { ...ring, stroke: "#e2e8f0" }));

    let offset = 0;
    channels.forEach((channel) => {
      const part = (channel.share / 100) * length;
      svg.appendChild(svgEl("circle", {
        ...ring,
        stroke: themeColor(channel.color),
        "stroke-dasharray": `${part.toFixed(1)} ${(length - part).toFixed(1)}`,
        "stroke-dashoffset": (-offset).toFixed(1),
        transform: `rotate(-90 ${center} ${center})`,
      }));
      offset += part;
    });

    const label = (text, y, attrs) => {
      const node = svgEl("text", { x: center, y, "text-anchor": "middle", ...attrs });
      node.textContent = text;
      svg.appendChild(node);
    };
    label(`${channels[0]?.share || 0}%`, center + 2, {
      fill: "var(--ax-accent, #ff4d00)", "font-size": "15", "font-weight": "900",
    });
    label("WhatsApp", center + 16, { fill: "#64748b", "font-size": "9.5", "font-weight": "700" });
    return svg;
  }

  function categoryBar(category) {
    const value = textNode("span", `${category.share}% · ${formatCompactBRL(category.revenue)}`);
    value.style.color = "var(--muted)";
    const head = textNode("div", "", "cat-bar-head");
    head.append(textNode("span", category.name), value);
    const fill = textNode("div", "", "cat-bar-fill");
    fill.style.width = `${category.share}%`;
    fill.style.background = themeColor(category.color);
    const track = textNode("div", "", "cat-bar-track");
    track.appendChild(fill);
    const row = textNode("div", "", "cat-bar-row");
    row.append(head, track);
    return row;
  }

  function noCategories() {
    const empty = textNode("div", "Nenhuma venda por categoria neste período.");
    empty.style.padding = "12px 0";
    empty.style.fontSize = "0.85rem";
    empty.style.color = "var(--muted)";
    return empty;
  }

  function renderChannelDonutAndCategories() {
    const donut = document.getElementById("channel-donut-mount");
    const legend = document.getElementById("channel-legend");
    const bars = document.getElementById("category-bars-mount");
    if (!donut || !legend || !bars) return;
    const channels = dashboardState.data?.channels || [];
    const categories = dashboardState.data?.categories || [];
    donut.replaceChildren(channelDonut(channels));
    legend.replaceChildren(...channels.map(channelLegend));
    bars.replaceChildren(...(categories.length ? categories.map(categoryBar) : [noCategories()]));
  }

  function renderTopProducts() {
    const mount = document.getElementById("top-products-mount");
    const pill = document.getElementById("top-products-period-pill");
    const products = dashboardState.data?.top_products || [];
    if (!mount) return;
    mount.textContent = "";
    if (pill && dashboardState.data?.period_label) {
      pill.textContent = dashboardState.data.period_label;
    }

    if (!products.length) {
      const emptyProd = document.createElement("div");
      emptyProd.style.padding = "18px 0";
      emptyProd.style.textAlign = "center";
      emptyProd.style.fontSize = "0.86rem";
      emptyProd.style.color = "var(--muted)";
      emptyProd.textContent = "Nenhuma venda registrada neste período.";
      mount.appendChild(emptyProd);
      return;
    }

    products.forEach((p, idx) => {
      const row = document.createElement("div");
      row.className = "rank-product-row";

      const pos = document.createElement("span");
      pos.className = "rank-pos";
      pos.textContent = `${idx + 1}`;

      const img = document.createElement("img");
      img.className = "rank-thumb";
      img.src = p.image_url;
      img.alt = p.name;
      img.loading = "lazy";

      const info = document.createElement("div");
      info.className = "rank-info";

      const titleRow = document.createElement("div");
      titleRow.className = "rank-title-row";
      const title = document.createElement("span");
      title.className = "rank-title";
      title.textContent = p.name;
      const rev = document.createElement("span");
      rev.className = "rank-revenue";
      rev.textContent = formatBRL(p.revenue);
      titleRow.append(title, rev);

      const subRow = document.createElement("div");
      subRow.className = "rank-sub-row";
      const metaLeft = document.createElement("span");
      metaLeft.textContent = `${p.sku} · ${p.category}`;
      const metaRight = document.createElement("span");
      metaRight.textContent = `${p.units_sold} un. · Estoque: ${p.stock}`;
      subRow.append(metaLeft, metaRight);

      const barBg = document.createElement("div");
      barBg.className = "top-bar-bg";
      const barFill = document.createElement("div");
      barFill.className = "top-bar-fill";
      barFill.style.width = `${p.bar_pct}%`;
      barBg.appendChild(barFill);

      info.append(titleRow, subRow, barBg);
      row.append(pos, img, info);
      mount.appendChild(row);
    });
  }

  function renderOrdersFeed() {
    const feed = document.getElementById("recent-orders-feed");
    const orders = dashboardState.data?.recent_orders || [];
    if (!feed) return;
    feed.textContent = "";

    const query = dashboardState.orderSearch.trim().toLowerCase();
    const filtered = orders.filter((ord) => {
      if (dashboardState.orderStatus !== "all" && ord.status_key !== dashboardState.orderStatus) {
        return false;
      }
      if (!query) return true;
      return (
        ord.customer_name.toLowerCase().includes(query) ||
        ord.order_code.toLowerCase().includes(query) ||
        ord.items_summary.toLowerCase().includes(query)
      );
    });

    if (!filtered.length) {
      const empty = document.createElement("div");
      empty.style.padding = "20px";
      empty.style.textAlign = "center";
      empty.style.color = "var(--muted)";
      empty.style.fontSize = "0.86rem";
      empty.textContent = "Nenhuma venda encontrada para esse filtro.";
      feed.appendChild(empty);
      return;
    }

    filtered.forEach((ord) => {
      const card = document.createElement("div");
      card.className = "order-feed-item";

      const avatar = document.createElement("div");
      avatar.className = "order-avatar";
      avatar.textContent = ord.initials || "CL";

      const main = document.createElement("div");
      main.className = "order-feed-main";

      const top = document.createElement("div");
      top.className = "order-feed-top";
      const name = document.createElement("strong");
      name.textContent = ord.customer_name;
      const code = document.createElement("span");
      code.className = "order-code-tag";
      code.textContent = ord.order_code;
      const ch = document.createElement("span");
      ch.className = `channel-pill ${ord.channel === "whatsapp" ? "wa" : "web"}`;
      ch.textContent = ord.channel_label;
      const timeTag = document.createElement("span");
      timeTag.className = "order-time-tag";
      timeTag.textContent = ord.time_ago;
      top.append(name, code, ch, timeTag);

      const items = document.createElement("div");
      items.className = "order-items-line";
      items.textContent = ord.items_summary;
      main.append(top, items);

      const right = document.createElement("div");
      right.className = "order-feed-right";
      const amt = document.createElement("span");
      amt.className = "order-amount";
      amt.textContent = formatBRL(ord.amount);
      const st = document.createElement("span");
      st.className = `status-pill ${ord.status_key}`;
      st.textContent = ord.status_label;
      right.append(amt, st);

      card.append(avatar, main, right);
      feed.appendChild(card);
    });
  }

  async function loadHealthOverview() {
    const card = document.getElementById("health-onboarding-card");
    if (!card) return;
    try {
      const data = await adminApi("/api/v1/admin/health-overview");
      const integ = data.integrations || {};
      const setBadge = (id, label, ok, warnText) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.className = `status-pill ${ok ? "approved" : "pickup"}`;
        el.textContent = ok ? `${label}: OK` : `${label}: ${warnText}`;
      };
      setBadge(
        "health-badge-whatsapp",
        "WhatsApp",
        Boolean(integ.whatsapp_connected),
        integ.whatsapp_configured ? "Desconectado" : "Pendente"
      );
      setBadge("health-badge-mp", "Mercado Pago", Boolean(integ.mercadopago_configured), "Pendente");
      setBadge("health-badge-gemini", "IA", Boolean(integ.ai_configured), "Sem chave");

      const ob = data.onboarding || {};
      const kpis = data.ecosystem_kpis || {};
      const summary = document.getElementById("onboarding-summary-text");
      if (summary) {
        summary.textContent = `${ob.completed || 0} de ${ob.total || 4} etapas concluídas · ${kpis.orders_total || 0} pedidos · ${kpis.reservations_total || 0} reservas · ${kpis.exchanges_total || 0} trocas triadas.`;
      }

      const strip = document.getElementById("onboarding-steps-strip");
      if (strip && Array.isArray(ob.steps)) {
        strip.textContent = "";
        ob.steps.forEach((step, idx) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "admin-btn admin-btn-ghost";
          btn.style.justifyContent = "flex-start";
          btn.style.fontSize = "0.82rem";
          btn.style.padding = "9px 12px";
          btn.style.borderColor = step.done ? "rgba(22, 163, 74, 0.35)" : "rgba(15, 17, 21, 0.14)";
          btn.textContent = `${step.done ? "✓" : idx + 1 + "."} ${step.label}`;
          btn.addEventListener("click", () => {
            const target =
              document.querySelector(`[data-admin-subtab="${step.tab}"]`) ||
              document.querySelector(`[data-admin-tab="${step.tab}"]`);
            if (target) target.click();
          });
          strip.appendChild(btn);
        });
      }
    } catch {
      /* falha silenciosa no widget de resumo */
    }
  }

  async function loadPaymentsSummary() {
    if (!document.getElementById("payments-summary")) return;
    const { el, fill } = A.ui;
    const note = document.getElementById("payments-summary-note");
    try {
      const data = await adminApi(`/api/v1/admin/integrations/payments/summary?period=${dashboardState.period}`);
      const count = (n) => (n === 1 ? "1 pagamento" : `${n} pagamentos`);
      const figure = (label, value, detail) =>
        el("div", {}, el("dt", {}, label), el("dd", {}, value), el("small", {}, detail));
      note.textContent = "Dinheiro de verdade no período escolhido acima.";
      fill(
        "payments-summary",
        figure("Pago", formatBRL(data.paid), count(data.paid_count)),
        figure("Aguardando", formatBRL(data.waiting), count(data.waiting_count)),
        figure("Estornado", formatBRL(data.refunded), "Estornos feitos pela loja"),
        figure("Testes", String(data.test_count), "Não entram nos valores")
      );
    } catch (err) {
      note.textContent = `Não foi possível carregar os pagamentos: ${err.message}`;
    }
  }

  async function loadDashboardAnalytics() {
    if (!document.getElementById("tab-panel-dashboard")) return;
    loadPaymentsSummary();
    try {
      const params = new URLSearchParams({
        period: dashboardState.period,
        channel: dashboardState.channel,
      });
      const data = await adminApi(`/api/v1/admin/analytics?${params.toString()}`);
      dashboardState.data = data;

      animateValue(document.getElementById("metric-revenue"), data.kpis.revenue, formatBRL);
      animateValue(document.getElementById("metric-orders"), data.kpis.orders, (v) =>
        Math.round(v).toLocaleString("pt-BR")
      );
      animateValue(document.getElementById("metric-customers"), data.kpis.customers, (v) =>
        Math.round(v).toLocaleString("pt-BR")
      );

      const setTxt = (id, text) => {
        const el = document.getElementById(id);
        if (el) el.textContent = text;
      };
      setTxt("metric-revenue-delta", data.kpis.revenue_delta);
      setTxt("metric-ticket", `Ticket médio ${formatBRL(data.kpis.avg_ticket)}`);
      const k = data.kpis;
      const decimal = (v) => v.toFixed(1).replace(".", ",");
      setTxt(
        "metric-customers-delta",
        [
          [k.customers_whatsapp, "no WhatsApp"],
          [k.customers_site, "no chat do site"],
          [k.customers_only_bought, "só compraram"],
        ]
          .filter(([count]) => count > 0)
          .map(([count, label]) => `${count} ${count === 1 && label === "só compraram" ? "só comprou" : label}`)
          .join(" · ") || "Ninguém no período"
      );
      setTxt("metric-conversion", k.conversion_rate === null ? "—" : `${decimal(k.conversion_rate)}%`);
      setTxt(
        "metric-conversion-detail",
        k.talked
          ? `${k.bought_after_talking} de ${k.talked} que conversaram compraram depois`
          : "Nenhuma conversa no período"
      );
      setTxt(
        "reviews-summary",
        k.reviews.count
          ? `Nota dos clientes: ${decimal(k.reviews.average)} de 5 (${k.reviews.count === 1 ? "1 avaliação" : `${k.reviews.count} avaliações`} no período).`
          : "Nenhuma avaliação de cliente no período."
      );

      const liveTxt = document.getElementById("live-status-text");
      if (liveTxt && data.live_counts) {
        liveTxt.textContent = `${data.live_counts.active_products} produtos ativos · ${data.live_counts.indexed_vectors} vetores · ${data.live_counts.real_orders} pedido(s) real(is)`;
      }

      renderSparkline("spark-revenue", data.sparklines.revenue, "var(--ax-accent, #ff4d00)");
      renderSparkline("spark-orders", data.sparklines.orders, "var(--ax-accent, #ff4d00)");
      renderSparkline("spark-customers", data.sparklines.customers, "var(--ax-accent, #ff4d00)");

      renderRevenueChart();
      renderChannelDonutAndCategories();
      renderTopProducts();
      renderOrdersFeed();
      loadHealthOverview();
    } catch {
      /* erro de sessao ja tratado no servidor */
    }
  }

  function initDashboardControls() {
    document.querySelectorAll("#period-filters [data-period]").forEach((btn) => {
      btn.addEventListener("click", () => {
        dashboardState.period = btn.dataset.period;
        document.querySelectorAll("#period-filters .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        loadDashboardAnalytics();
      });
    });

    document.querySelectorAll("#channel-filters [data-channel]").forEach((btn) => {
      btn.addEventListener("click", () => {
        dashboardState.channel = btn.dataset.channel;
        document.querySelectorAll("#channel-filters .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        loadDashboardAnalytics();
      });
    });

    document.querySelectorAll("#chart-metric-toggle [data-chart-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        dashboardState.chartMode = btn.dataset.chartMode;
        document
          .querySelectorAll("#chart-metric-toggle .seg-btn")
          .forEach((b) => b.classList.toggle("active", b === btn));
        renderRevenueChart();
      });
    });

    document.querySelectorAll("#orders-status-filters [data-order-status]").forEach((btn) => {
      btn.addEventListener("click", () => {
        dashboardState.orderStatus = btn.dataset.orderStatus;
        document
          .querySelectorAll("#orders-status-filters .pill-filter")
          .forEach((b) => b.classList.toggle("active", b === btn));
        renderOrdersFeed();
      });
    });

    document.getElementById("orders-search-input")?.addEventListener("input", (e) => {
      dashboardState.orderSearch = e.target.value || "";
      renderOrdersFeed();
    });

    document.getElementById("dashboard-refresh-btn")?.addEventListener("click", loadDashboardAnalytics);
  }

  A.modules.dashboard = {
    init: initDashboardControls,
    load: loadDashboardAnalytics,
  };
})();
