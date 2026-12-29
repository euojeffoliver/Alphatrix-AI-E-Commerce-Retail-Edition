/* Palco dos produtos: enquadra a foto, separa as pecas de um kit e anima a vitrine da pagina inicial */
(function () {
  "use strict";

  const SAMPLE = 120; // lado, em pixels, da copia usada para ler a foto
  const PIECE_SIDE = 900; // lado de cada peca de kit desenhada na tela
  const MAP_SIDE = 450; // lado da copia usada para descobrir as pecas: um quarto dos pixels, bem mais rapido
  const EDGE = 0.15; // folga em volta de cada peca, para a sombra caber
  const calm = window.matchMedia("(prefers-reduced-motion: reduce)");

  /** Copia a foto para um canvas pequeno. Devolve null se ela vier de outro endereco, que o navegador nao deixa ler. */
  function readPixels(img, side) {
    const ratio = img.naturalWidth / img.naturalHeight;
    if (!ratio) return null;
    const w = Math.max(1, Math.round(ratio > 1 ? side : side * ratio));
    const h = Math.max(1, Math.round(ratio > 1 ? side / ratio : side));
    const canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    ctx.drawImage(img, 0, 0, w, h);
    try {
      return { w, h, canvas, data: ctx.getImageData(0, 0, w, h) };
    } catch {
      return null;
    }
  }

  /** O quanto o produto e claro, de 0 (preto) a 1 (branco). */
  function readLight({ data }) {
    const px = data.data;
    let total = 0;
    let light = 0;
    for (let i = 0; i < px.length; i += 4) {
      if (px[i + 3] < 200) continue;
      total += 1;
      light += (Math.max(px[i], px[i + 1], px[i + 2]) + Math.min(px[i], px[i + 1], px[i + 2])) / 510;
    }
    return total ? light / total : 0;
  }

  /** Aproxima o produto quando a foto tem sobra em volta, para todos ocuparem o mesmo espaco no quadro. */
  function fillFrame(img, { w, h, data }, isCutout) {
    const px = data.data;
    const cols = new Array(w).fill(0);
    const rows = new Array(h).fill(0);
    for (let y = 0; y < h; y += 1) {
      for (let x = 0; x < w; x += 1) {
        const i = (y * w + x) * 4;
        if (px[i + 3] > 40 && (isCutout || Math.min(px[i], px[i + 1], px[i + 2]) < 238)) {
          cols[x] += 1;
          rows[y] += 1;
        }
      }
    }
    // Um pontinho solto na borda nao conta como produto
    const solid = (n) => n >= 3;
    const left = cols.findIndex(solid);
    const top = rows.findIndex(solid);
    if (left < 0 || top < 0) return;
    const right = w - cols.slice().reverse().findIndex(solid);
    const bottom = h - rows.slice().reverse().findIndex(solid);
    const scale = Math.min(SAMPLE / (right - left), SAMPLE / (bottom - top), 2.5);
    if (scale < 1.05) return;
    const shiftX = ((w / 2 - (left + right) / 2) / SAMPLE) * 100;
    const shiftY = ((h / 2 - (top + bottom) / 2) / SAMPLE) * 100;
    img.style.scale = scale.toFixed(3);
    img.style.translate = `${(shiftX * scale).toFixed(2)}% ${(shiftY * scale).toFixed(2)}%`;
  }

  /** As cores do palco sao sempre as do tema. So muda para o tom escuro produto quase branco, que sumiria no claro, e campanha. */
  function dress(stage, needsDark) {
    stage.dataset.tone = needsDark || document.body.classList.contains("has-campaign-colors") ? "dark" : "light";
  }

  /** Marca o miolo do produto: tira "r" pixels de cada borda, para pecas que so se encostam ficarem separadas. */
  function thin(px, w, h, r) {
    let from = new Uint8Array(w * h);
    for (let i = 0; i < from.length; i += 1) from[i] = px[i * 4 + 3] > 150 ? 1 : 0;
    for (const [step, count, across, line] of [[1, w, w, h], [w, h, 1, w]]) {
      const to = new Uint8Array(w * h);
      for (let row = 0; row < line; row += 1) {
        const start = row * across;
        let run = 0;
        for (let k = 0; k < count; k += 1) {
          run = from[start + k * step] ? run + 1 : 0;
          if (run > r * 2) to[start + (k - r) * step] = 1;
        }
      }
      from = to;
    }
    return from;
  }

  /** Devolve a cada peca a borda que "thin" tirou: o pixel vai para a peca que chegar nele primeiro. */
  function regrow(label, px, w, h, keep) {
    let edge = [];
    for (let i = 0; i < label.length; i += 1) {
      if (!keep.has(label[i])) label[i] = 0;
      else edge.push(i);
    }
    const take = (to, from, next) => {
      if (to < 0 || to >= label.length || label[to] || px[to * 4 + 3] < 4) return;
      label[to] = label[from];
      next.push(to);
    };
    while (edge.length) {
      const next = [];
      for (const at of edge) {
        const x = at % w;
        if (x > 0) take(at - 1, at, next);
        if (x < w - 1) take(at + 1, at, next);
        take(at - w, at, next);
        take(at + w, at, next);
      }
      edge = next;
    }
  }

  /** Separa as pecas de um kit: cada grupo de pixels que nao encosta em outro vira uma peca que flutua sozinha. */
  function splitPieces(img) {
    const map = readPixels(img, MAP_SIDE);
    if (!map) return;
    const { w, h } = map;
    const px = map.data.data;
    const core = thin(px, w, h, 7);
    const label = new Uint8Array(w * h);
    const stack = new Int32Array(w * h);
    const found = [];
    let size = 0;
    let id = 0;
    const visit = (next) => {
      if (next < 0 || next >= label.length || label[next] || !core[next]) return;
      label[next] = id;
      stack[size] = next;
      size += 1;
    };
    for (let start = 0; start < label.length; start += 1) {
      if (label[start] || !core[start]) continue;
      id = found.length + 1;
      if (id > 254) return; // foto com sujeira demais para separar
      const piece = { id, area: 0, x0: w, x1: 0, y0: h, y1: 0 };
      visit(start);
      while (size) {
        const at = stack[(size -= 1)];
        const x = at % w;
        const y = (at - x) / w;
        piece.area += 1;
        piece.x0 = Math.min(piece.x0, x);
        piece.x1 = Math.max(piece.x1, x);
        piece.y0 = Math.min(piece.y0, y);
        piece.y1 = Math.max(piece.y1, y);
        if (x > 0) visit(at - 1);
        if (x < w - 1) visit(at + 1);
        visit(at - w);
        visit(at + w);
      }
      found.push(piece);
    }
    const whole = found.reduce((sum, p) => sum + p.area, 0);
    const pieces = found.filter((p) => p.area > whole * 0.02);
    if (pieces.length < 2 || pieces.length > 6) return;

    pieces.sort((a, b) => b.area - a.area);
    regrow(label, px, w, h, new Set(pieces.map((p) => p.id)));
    // Os pixels de cada peca saem da copia maior, para a foto continuar nitida
    const big = readPixels(img, PIECE_SIDE);
    const [bw, bh] = [big.w, big.h];
    const source = new Uint32Array(big.data.data.buffer);
    const parts = pieces.map(() => new Uint32Array(source.length));
    const slot = [];
    pieces.forEach((p, i) => { slot[p.id] = parts[i]; });
    for (let y = 0, i = 0; y < bh; y += 1) {
      const row = Math.min(h - 1, Math.floor((y * h) / bh)) * w;
      for (let x = 0; x < bw; x += 1, i += 1) {
        const own = label[row + Math.min(w - 1, Math.floor((x * w) / bw))];
        if (own) slot[own][i] = source[i];
      }
    }
    const box = img.parentElement;
    pieces.forEach((piece, order) => {
      const cut = document.createElement("canvas");
      cut.width = bw;
      cut.height = bh;
      cut.getContext("2d").putImageData(new ImageData(new Uint8ClampedArray(parts[order].buffer), bw, bh), 0, 0);
      const layer = document.createElement("canvas");
      layer.width = Math.round(bw * (1 + EDGE * 2));
      layer.height = Math.round(bh * (1 + EDGE * 2));
      layer.className = "ax-piece";
      const ctx = layer.getContext("2d");
      Object.assign(ctx, { shadowColor: "rgba(0, 0, 0, 0.3)", shadowOffsetY: bw * 0.04, shadowBlur: bw * 0.07 });
      ctx.drawImage(cut, bw * EDGE, bh * EDGE);
      cut.width = 0;
      const cx = (piece.x0 + piece.x1) / 2 / w;
      const cy = (piece.y0 + piece.y1) / 2 / h;
      // A peca maior fica no lugar; as outras se afastam um pouco do centro
      const away = order ? 1 : 0;
      const full = 1 + EDGE * 2;
      layer.style.cssText = `--dx:${((cx - 0.5) * 22 * away / full).toFixed(1)}%;--dy:${((cy - 0.62) * 24 * away / full).toFixed(1)}%;--ox:${((cx + EDGE) * 100 / full).toFixed(1)}%;--oy:${((cy + EDGE) * 100 / full).toFixed(1)}%;--beat:${(3.4 + order * 0.7).toFixed(1)}s;animation-delay:${(-order * 1.3).toFixed(1)}s`;
      box.appendChild(layer);
    });
    box.classList.add("ax-pieces");
  }

  function preparePhoto(img) {
    if (img.dataset.ready) return;
    img.dataset.ready = "1";
    const photo = readPixels(img, SAMPLE);
    const stage = img.closest("[data-stage]");
    if (!photo) {
      if (img.matches(".ax-product-img")) img.classList.add("is-plate");
      return;
    }
    const { w, h, data } = photo;
    const isCutout = [3, (w - 1) * 4 + 3, (h - 1) * w * 4 + 3].some((i) => data.data[i] < 40);
    img.classList.toggle("is-cutout", isCutout);
    if (img.matches(".ax-product-img")) img.classList.toggle("is-plate", !isCutout);
    if ("fit" in img.dataset) fillFrame(img, photo, isCutout);
    if (!stage || stage.classList.contains("ax-mini")) return;
    const needsDark = isCutout && readLight(photo) > 0.82;
    const slide = img.closest(".ax-slide");
    if (slide) slide.needsDark = needsDark;
    if (!slide || slide.classList.contains("is-active")) dress(stage, needsDark);
    // Separar as pecas e pesado: espera o navegador ficar livre
    if (slide && isCutout) (window.requestIdleCallback || window.setTimeout)(() => splitPieces(img));
  }

  /** Troca o tom a pedido de quem esta vendo a pagina do produto. */
  function setTone(stage, dark) {
    stage.dataset.tone = dark ? "dark" : "light";
  }

  function initPhotos() {
    document.querySelectorAll("img[data-fit], img[data-cutout]").forEach((img) => {
      if (img.complete && img.naturalWidth) preparePhoto(img);
      else img.addEventListener("load", () => preparePhoto(img), { once: true });
    });
  }

  /** Vitrine em tela cheia: troca por seta, arraste, teclado ou sozinha, com o anel mostrando o tempo. */
  function initShow() {
    const show = document.getElementById("ax-hero");
    if (!show || show.dataset.bound === "1") return;
    show.dataset.bound = "1";
    const slides = Array.from(show.querySelectorAll(".ax-slide"));
    if (!slides.length) return;
    const live = document.getElementById("ax-hero-live");
    const studio = document.getElementById("ax-hero-studio-btn");
    const pause = document.getElementById("ax-hero-pause-btn");
    const progress = show.querySelector(".ax-next-progress");
    let active = Math.max(0, slides.findIndex((s) => s.classList.contains("is-active")));

    const syncStudio = () => {
      const { name, sku, src } = slides[active].dataset;
      if (!studio) return;
      Object.assign(studio.dataset, { title: name, sku, img: src });
      studio.setAttribute("aria-label", `Ampliar ${name} em tela cheia`);
    };

    const restartRing = () => {
      show.classList.remove("is-playing");
      if (slides.length < 2 || calm.matches || pause?.getAttribute("aria-pressed") === "true") return;
      void show.offsetWidth; // recomeca o anel do zero
      show.classList.add("is-playing");
    };

    const goTo = (target, announce) => {
      const next = (target + slides.length) % slides.length;
      if (next === active) return;
      const from = slides[active];
      const to = slides[next];
      to.classList.add("is-waiting");
      void to.offsetWidth; // posiciona o proximo do lado de fora antes de entrar
      to.classList.remove("is-waiting");
      from.classList.remove("is-active");
      from.inert = true;
      to.classList.add("is-active");
      to.inert = false;
      active = next;
      dress(show, to.needsDark);
      syncStudio();
      if (announce && live) live.textContent = `Destaque ${next + 1} de ${slides.length}: ${to.dataset.name}`;
      restartRing();
    };

    show.querySelector(".js-hero-next")?.addEventListener("click", () => goTo(active + 1, true));
    show.querySelector(".js-hero-prev")?.addEventListener("click", () => goTo(active - 1, true));
    // A segunda metade do anel termina junto com o tempo do produto
    progress?.addEventListener("animationend", () => goTo(active + 1, false));
    pause?.addEventListener("click", () => {
      const stopped = pause.getAttribute("aria-pressed") !== "true";
      pause.setAttribute("aria-pressed", String(stopped));
      restartRing();
    });
    show.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      goTo(active + (e.key === "ArrowRight" ? 1 : -1), true);
    });

    // Quem esta com o mouse ou o teclado dentro do texto e dos botoes nao perde o produto que esta vendo
    const hold = (on) => show.classList.toggle("is-holding", on);
    show.querySelectorAll(".ax-info, .ax-product-link").forEach((el) => {
      el.addEventListener("pointerenter", (e) => e.pointerType === "mouse" && hold(true));
      el.addEventListener("pointerleave", () => hold(false));
      el.addEventListener("focusin", () => hold(true));
      el.addEventListener("focusout", () => hold(false));
    });

    let startX = null;
    let dragged = false;
    show.addEventListener("pointerdown", (e) => {
      startX = e.clientX;
      dragged = false;
    });
    show.addEventListener("pointerup", (e) => {
      if (startX === null) return;
      const dx = e.clientX - startX;
      startX = null;
      if (Math.abs(dx) < 48) return;
      dragged = true;
      goTo(active + (dx < 0 ? 1 : -1), true);
    });
    show.addEventListener("pointercancel", () => { startX = null; });
    show.addEventListener("dragstart", (e) => e.preventDefault());
    // O arraste termina em cima do link: nao pode abrir o produto
    show.addEventListener("click", (e) => {
      if (!dragged) return;
      dragged = false;
      e.preventDefault();
      e.stopPropagation();
    }, true);

    if (!calm.matches && window.matchMedia("(hover: hover) and (pointer: fine)").matches) {
      let frame = 0;
      let x = 0;
      let y = 0;
      let toX = 0;
      let toY = 0;
      const follow = () => {
        x += (toX - x) * 0.09;
        y += (toY - y) * 0.09;
        // So o produto na tela acompanha o mouse
        slides[active].style.setProperty("--px", x.toFixed(3));
        slides[active].style.setProperty("--py", y.toFixed(3));
        frame = Math.abs(toX - x) + Math.abs(toY - y) > 0.004 ? requestAnimationFrame(follow) : 0;
      };
      const aim = (nx, ny) => {
        toX = nx;
        toY = ny;
        if (!frame) frame = requestAnimationFrame(follow);
      };
      show.addEventListener("pointermove", (e) => aim((e.clientX / window.innerWidth) * 2 - 1, (e.clientY / window.innerHeight) * 2 - 1));
      show.addEventListener("pointerleave", () => aim(0, 0));
    }

    // Fora da tela, nada se mexe
    if ("IntersectionObserver" in window) {
      new IntersectionObserver(([entry]) => show.classList.toggle("is-away", !entry.isIntersecting)).observe(show);
    }
    restartRing();
  }

  window.axStage = { initPhotos, initShow, setTone };
  initPhotos();
  initShow();
})();
