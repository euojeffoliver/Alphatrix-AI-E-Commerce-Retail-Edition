/* Visual da loja: menu, fotos, ordenacao, vitrine, pagina do produto e transicoes entre paginas */
(function () {
  "use strict";

  // Marca no menu a parte da pagina que esta na tela
  function initHeaderNavActive() {
    const pills = Array.from(document.querySelectorAll(".ax-pill-nav .ax-nav-pill[data-nav-key]"));
    if (!pills.length) return;

    const setActive = (key) => {
      pills.forEach((el) => {
        el.classList.toggle("is-active", el.dataset.navKey === key);
      });
    };

    const syncFromLocation = () => {
      if (window.location.pathname !== "/") {
        setActive("");
        return;
      }
      const hash = (window.location.hash || "").toLowerCase();
      if (hash === "#vitrine" || hash === "#vitrine-ofertas" || window.location.search.includes("category=")) {
        setActive("vitrine");
      } else if (hash === "#categorias") {
        setActive("categorias");
      } else {
        setActive("novidades");
      }
    };

    pills.forEach((el) => {
      el.addEventListener("click", (ev) => {
        const key = el.dataset.navKey;
        if (window.location.pathname === "/" && (key === "vitrine" || key === "categorias")) {
          const target = document.getElementById(key);
          if (target) {
            ev.preventDefault();
            setActive(key);
            if (window.history && window.history.replaceState) {
              window.history.replaceState(null, "", `#${key}`);
            }
            target.scrollIntoView({ behavior: "smooth", block: "start" });
          }
        }
      });
    });

    window.addEventListener("hashchange", syncFromLocation);
    syncFromLocation();
    return syncFromLocation;
  }
  const syncHeaderNav = initHeaderNavActive();

  // Topo transparente sobre a vitrine e solido depois dela
  function initHeaderScroll() {
    const header = document.querySelector(".ax-header");
    if (!header) return;
    const sync = () => {
      const show = document.querySelector(".ax-show");
      header.classList.toggle("is-scrolled", window.scrollY > (show ? show.offsetHeight * 0.55 : 8));
    };
    window.addEventListener("scroll", sync, { passive: true });
    sync();
  }
  initHeaderScroll();

  // Ordena por preco dentro de cada categoria
  function initCatalogSort() {
    const sortSelect = document.getElementById("catalog-sort");
    const productGrid = document.getElementById("product-grid");
    if (sortSelect && productGrid) {
      sortSelect.addEventListener("change", () => {
        const mode = sortSelect.value;
        const rowGrids = productGrid.querySelectorAll(".ax-category-row-grid");
        const containers = rowGrids.length ? Array.from(rowGrids) : [productGrid];
        containers.forEach((container) => {
          const cards = Array.from(container.querySelectorAll(".product-card"));
          cards.sort((a, b) => {
            const pa = Number(a.dataset.price || 0);
            const pb = Number(b.dataset.price || 0);
            if (mode === "price_asc" || mode === "price-asc") return pa - pb;
            if (mode === "price_desc" || mode === "price-desc") return pb - pa;
            return Number(a.dataset.index || 0) - Number(b.dataset.index || 0);
          });
          cards.forEach((c) => container.appendChild(c));
        });
      });
    }
  }
  initCatalogSort();

  // Contador regressivo das ofertas do dia
  function initCountdown() {
    const el = document.getElementById("alphatrix-countdown");
    if (!el) return;
    let remainingSec = 4 * 3600 + 47 * 60 + 29;
    const tick = () => {
      const h = String(Math.floor(remainingSec / 3600)).padStart(2, "0");
      const m = String(Math.floor((remainingSec % 3600) / 60)).padStart(2, "0");
      const s = String(remainingSec % 60).padStart(2, "0");
      el.textContent = `${h}:${m}:${s}`;
      remainingSec = remainingSec > 0 ? remainingSec - 1 : 4 * 3600 + 59 * 60;
    };
    tick();
    setInterval(tick, 1000);
  }

  // Os cartoes aparecem conforme a pagina rola
  function initScrollReveal() {
    const els = document.querySelectorAll(".product-card.reveal");
    if (!els.length) return;
    if (!("IntersectionObserver" in window)) {
      els.forEach((el) => el.classList.add("visible"));
      return;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            const idx = Number(entry.target.dataset.index || 0);
            setTimeout(() => entry.target.classList.add("visible"), Math.min(idx * 45, 280));
            observer.unobserve(entry.target);
          }
        });
      },
      { threshold: 0.08 }
    );
    els.forEach((el) => observer.observe(el));
  }

  // Palco de detalhe: tom claro ou escuro, zoom, rotacao, favoritos e compartilhamento
  const FAVORITES_KEY = "alphatrix_favorites";

  function readFavorites() {
    try {
      const saved = JSON.parse(window.localStorage.getItem(FAVORITES_KEY) || "[]");
      return Array.isArray(saved) ? saved : [];
    } catch (_err) {
      return [];
    }
  }

  function detailToast(text) {
    const toast = document.getElementById("app-toast");
    if (!toast) return;
    toast.textContent = text;
    toast.classList.add("show");
    window.setTimeout(() => toast.classList.remove("show"), 2500);
  }

  /** Zoom, giro e tom claro ou escuro da foto grande. */
  function initStageControls() {
    const stage = document.getElementById("ax-detail-stage");
    const img = document.getElementById("ax-detail-image");
    const toneBtn = document.getElementById("ax-daynight-toggle");
    /** Cada clique passa para o proximo valor; o primeiro e o normal. */
    const cycle = (id, property, values) => {
      const btn = document.getElementById(id);
      let index = 0;
      if (!btn || !img) return;
      btn.addEventListener("click", () => {
        index = (index + 1) % values.length;
        btn.setAttribute("aria-pressed", String(index !== 0));
        img.style.setProperty(property, values[index]);
      });
    };
    cycle("ax-stage-zoom-btn", "--img-scale", ["1", "1.34"]);
    cycle("ax-stage-rotate-btn", "--img-tilt", ["0deg", "14deg", "-14deg"]);

    if (!toneBtn || !stage) return;
    // O tom inicial vem da foto; o botao troca, e o estado dele segue o palco
    const syncTone = () => toneBtn.setAttribute("aria-pressed", String(stage.dataset.tone === "dark"));
    new MutationObserver(syncTone).observe(stage, { attributeFilter: ["data-tone"] });
    syncTone();
    toneBtn.addEventListener("click", () => window.axStage?.setTone(stage, stage.dataset.tone !== "dark"));
  }

  /** Favoritos ficam so neste navegador. */
  function bindFavorite(btn) {
    const sku = btn.dataset.sku || "";
    const label = btn.querySelector(".js-fav-label");
    const show = (active) => {
      btn.classList.toggle("is-favorited", active);
      btn.setAttribute("aria-pressed", String(active));
      if (label) label.textContent = active ? "Favoritado" : "Favoritar";
    };
    show(readFavorites().includes(sku));
    btn.addEventListener("click", () => {
      const current = readFavorites();
      const adding = !current.includes(sku);
      const updated = adding ? [...current, sku] : current.filter((item) => item !== sku);
      try {
        window.localStorage.setItem(FAVORITES_KEY, JSON.stringify(updated));
      } catch (_err) {
        // Navegacao privada pode bloquear o armazenamento
      }
      show(adding);
      detailToast(adding ? "Produto salvo nos seus favoritos." : "Produto removido dos favoritos.");
    });
  }

  /** Compartilha pelo aparelho; sem isso, copia o link; sem permissao, mostra o link. */
  async function shareProduct(btn) {
    const url = new URL(btn.dataset.url || window.location.pathname, window.location.origin).toString();
    if (navigator.share) {
      try {
        await navigator.share({ title: btn.dataset.title || document.title, url });
        return;
      } catch (_err) {
        // Cancelado: segue para a copia
      }
    }
    try {
      await navigator.clipboard.writeText(url);
      detailToast("Link do produto copiado!");
    } catch (_err) {
      detailToast(url);
    }
  }

  function initDetailStage() {
    const shell = document.getElementById("ax-detail-shell");
    if (!shell || shell.dataset.bound === "1") return;
    shell.dataset.bound = "1";
    initStageControls();
    shell.querySelectorAll(".js-fav-product").forEach(bindFavorite);
    shell.querySelectorAll(".js-share-product").forEach((btn) => {
      btn.addEventListener("click", () => shareProduct(btn));
    });
  }

  // Foto em tela cheia: o Tab fica dentro dela e o Esc fecha
  function initStudioMediaModal() {
    if (window.__akStudioModalBound) return;
    window.__akStudioModalBound = true;

    const modal = document.getElementById("studio-media-modal");
    const closeBtn = document.getElementById("studio-media-close");
    const imgEl = document.getElementById("studio-media-img");
    const skuEl = document.getElementById("studio-media-sku");
    const titleEl = document.getElementById("studio-media-title");
    const zoomBtn = document.getElementById("studio-zoom-toggle");
    const rotateBtn = document.getElementById("studio-rotate-toggle");
    if (!modal || !closeBtn || !imgEl) return;

    let lastFocused = null;
    let studioZoomed = false;
    let studioTilt = 0;
    const tiltSteps = [0, 14, -14];

    const resetTransform = () => {
      studioZoomed = false;
      studioTilt = 0;
      imgEl.style.setProperty("--studio-scale", "1");
      imgEl.style.setProperty("--studio-tilt", "0deg");
      if (zoomBtn) zoomBtn.setAttribute("aria-pressed", "false");
      if (rotateBtn) rotateBtn.setAttribute("aria-pressed", "false");
    };

    const closeModal = () => {
      if (modal.hidden) return;
      modal.classList.remove("is-open", "is-loading");
      modal.hidden = true;
      document.body.style.overflow = "";
      resetTransform();
      if (lastFocused && typeof lastFocused.focus === "function") {
        lastFocused.focus();
      }
    };

    const studioBrand = modal.querySelector(".ax-studio-brand")?.textContent?.trim() || "LOJA";
    const openModal = (trigger) => {
      lastFocused = document.activeElement;
      const src = trigger.dataset.img || "/static/images/products/placeholder.svg";
      const title = trigger.dataset.title || `Produto ${studioBrand}`;
      const sku = trigger.dataset.sku || "";
      const accent = trigger.dataset.accent || "cozinha-cafe";

      resetTransform();
      modal.dataset.accent = accent;
      if (skuEl) skuEl.textContent = sku ? `ESTÚDIO ${studioBrand} · REF ${sku}` : `ESTÚDIO ${studioBrand}`;
      if (titleEl) titleEl.textContent = title;

      modal.classList.add("is-loading");
      imgEl.onload = () => modal.classList.remove("is-loading");
      imgEl.onerror = () => modal.classList.remove("is-loading");
      imgEl.setAttribute("src", src);
      imgEl.setAttribute("alt", title);
      if (imgEl.complete) {
        modal.classList.remove("is-loading");
      }

      modal.hidden = false;
      document.body.style.overflow = "hidden";
      window.requestAnimationFrame(() => modal.classList.add("is-open"));
      closeBtn.focus();
    };

    document.addEventListener("click", (e) => {
      const trigger = e.target.closest(".js-open-studio-media");
      if (!trigger) return;
      e.preventDefault();
      openModal(trigger);
    });

    closeBtn.addEventListener("click", closeModal);
    modal.querySelector(".ax-studio-backdrop")?.addEventListener("click", closeModal);

    if (zoomBtn) {
      zoomBtn.addEventListener("click", () => {
        studioZoomed = !studioZoomed;
        zoomBtn.setAttribute("aria-pressed", studioZoomed ? "true" : "false");
        imgEl.style.setProperty("--studio-scale", studioZoomed ? "1.36" : "1");
      });
    }

    if (rotateBtn) {
      rotateBtn.addEventListener("click", () => {
        studioTilt = (studioTilt + 1) % tiltSteps.length;
        const deg = tiltSteps[studioTilt];
        rotateBtn.setAttribute("aria-pressed", studioTilt !== 0 ? "true" : "false");
        imgEl.style.setProperty("--studio-tilt", deg + "deg");
      });
    }

    document.addEventListener("keydown", (e) => {
      if (modal.hidden) return;
      if (e.key === "Escape") {
        e.preventDefault();
        closeModal();
        return;
      }
      if (e.key === "Tab") {
        const focusables = [closeBtn, zoomBtn, rotateBtn].filter(
          (el) => el && !el.disabled && el.offsetParent !== null
        );
        if (focusables.length === 0) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    });
  }

  // Cursor da loja, so com mouse
  function initCustomCursor() {
    if (window.__akCursorBound) return;
    const finePointer = window.matchMedia("(hover: hover) and (pointer: fine)").matches;
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const cursor = document.getElementById("ax-cursor");
    if (!finePointer || reducedMotion || !cursor) return;
    window.__akCursorBound = true;

    const pill = cursor.querySelector(".ax-cursor-pill");
    let rafPending = false;
    let lastX = -100;
    let lastY = -100;

    const renderCursor = () => {
      rafPending = false;
      cursor.style.setProperty("--cx", lastX + "px");
      cursor.style.setProperty("--cy", lastY + "px");
    };

    document.addEventListener("pointermove", (e) => {
      if (e.pointerType && e.pointerType !== "mouse") return;
      lastX = e.clientX;
      lastY = e.clientY;
      cursor.classList.add("is-visible");

      const hintTarget = e.target.closest("[data-cursor]");
      const hintText = hintTarget ? hintTarget.getAttribute("data-cursor") : "";
      if (hintText && pill) {
        pill.textContent = hintText;
        cursor.classList.add("has-pill");
      } else {
        cursor.classList.remove("has-pill");
      }

      if (!rafPending) {
        rafPending = true;
        window.requestAnimationFrame(renderCursor);
      }
    });

    document.addEventListener("pointerdown", () => cursor.classList.add("is-clicking"));
    document.addEventListener("pointerup", () => {
      window.setTimeout(() => cursor.classList.remove("is-clicking"), 140);
    });
    document.addEventListener("mouseleave", () => cursor.classList.remove("is-visible"));
  }

  // Transicao entre a vitrine e a pagina do produto
  function initSharedTransitions() {
    if (window.__akSharedNavBound) return;
    window.__akSharedNavBound = true;

    const veil = document.getElementById("ax-transition-veil");
    let isNavigating = false;

    const reinitCurrentMain = () => {
      window.axStage?.initPhotos();
      window.axStage?.initShow();
      initCatalogSort();
      initDetailStage();
      initScrollReveal();
    };

    const swapMainFromHtml = (htmlText, fallbackUrl) => {
      const parsed = new DOMParser().parseFromString(htmlText, "text/html");
      const nextMain = parsed.querySelector("main");
      const curMain = document.querySelector("main");
      if (!nextMain || !curMain) {
        window.location.href = fallbackUrl;
        return false;
      }
      document.title = parsed.title || document.title;
      curMain.replaceWith(nextMain);
      reinitCurrentMain();
      window.scrollTo(0, 0);
      return true;
    };

    const markTransitionSource = (originEl, isGoingToDetail) => {
      document.querySelectorAll("[data-vt-temp]").forEach((el) => {
        el.style.viewTransitionName = "";
        el.removeAttribute("data-vt-temp");
      });
      if (!originEl || !document.startViewTransition) return;

      if (isGoingToDetail) {
        const card = originEl.closest(".product-card");
        const show = originEl.closest("#ax-hero");
        const sourceImg = card ? card.querySelector("img") : show?.querySelector(".ax-slide.is-active .ax-float");
        const sourceStage = card || show;
        if (sourceImg) {
          sourceImg.style.viewTransitionName = "ax-product-hero";
          sourceImg.setAttribute("data-vt-temp", "1");
        }
        if (sourceStage) {
          sourceStage.style.viewTransitionName = "ax-accent-stage";
          sourceStage.setAttribute("data-vt-temp", "1");
        }
      }
    };

    const navigateSmoothly = async (targetHref, accentSlug, pushHistory, originEl) => {
      if (isNavigating) return;
      isNavigating = true;

      const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      const waitMs = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));
      const goingDetail = targetHref.startsWith("/produto/");

      try {
        const fetchPromise = fetch(targetHref, {
          credentials: "same-origin",
          headers: { Accept: "text/html" },
        });

        if (!reduced && veil && !document.startViewTransition) {
          veil.dataset.accent = accentSlug || "cozinha-cafe";
          veil.classList.remove("is-revealing");
          veil.classList.add("is-covering");
          await waitMs(440);
        }

        const resp = await fetchPromise;
        if (!resp.ok) {
          window.location.href = targetHref;
          return;
        }
        const html = await resp.text();

        if (!reduced && typeof document.startViewTransition === "function") {
          markTransitionSource(originEl, goingDetail);
          const vt = document.startViewTransition(() => {
            swapMainFromHtml(html, targetHref);
          });
          if (pushHistory) {
            window.history.pushState({ axPath: targetHref }, "", targetHref);
          }
          await vt.finished;
        } else {
          swapMainFromHtml(html, targetHref);
          if (pushHistory) {
            window.history.pushState({ axPath: targetHref }, "", targetHref);
          }
        }

        syncHeaderNav?.();
        if (veil) {
          veil.classList.remove("is-covering");
          veil.classList.add("is-revealing");
          window.setTimeout(() => veil.classList.remove("is-revealing"), 420);
        }
      } catch (_err) {
        window.location.href = targetHref;
      } finally {
        isNavigating = false;
      }
    };

    document.addEventListener("click", (e) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) {
        return;
      }
      const link = e.target.closest("a[href]");
      if (!link) return;
      const url = new URL(link.href, window.location.origin);
      if (url.origin !== window.location.origin) return;

      const isProductRoute = url.pathname.startsWith("/produto/");
      const isStoreHomeReturn = url.pathname === "/" && link.classList.contains("js-transition-back");
      if (!isProductRoute && !isStoreHomeReturn) return;

      e.preventDefault();
      const accentFromCard = link.closest("[data-accent]")?.getAttribute("data-accent");
      const accent = link.dataset.accent || accentFromCard || "cozinha-cafe";
      navigateSmoothly(url.pathname + url.search, accent, true, link);
    });

    window.addEventListener("popstate", () => {
      const path = window.location.pathname;
      if (path === "/" || path.startsWith("/produto/")) {
        navigateSmoothly(path + window.location.search, "cozinha-cafe", false, null);
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initCountdown();
    initScrollReveal();
    initDetailStage();
    initStudioMediaModal();
    initSharedTransitions();
    initCustomCursor();
  });
})();
