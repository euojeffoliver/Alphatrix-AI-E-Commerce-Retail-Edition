/* Tela do colaborador: busca o que o cliente escreveu e nao deixa enviar duas vezes. */
(function () {
  "use strict";
  const box = document.getElementById("team-chat");
  const form = document.getElementById("team-chat-form");
  const EVERY_MS = 6000;
  let last = Number(box.dataset.last);
  let looking = false;
  const customer = document.querySelector("h1").textContent;
  const toEnd = () => { box.scrollTop = box.scrollHeight; };

  function add(line) {
    const article = document.createElement("article");
    article.className = `team-line is-${line.who}`;
    const text = document.createElement("p");
    text.textContent = line.text;
    const by = document.createElement("small");
    by.textContent = `${line.who === "customer" ? customer : line.by || "Equipe"}, ${line.time}`;
    article.append(text, by);
    box.append(article);
  }

  async function look() {
    // Tela escondida nao conta como vista: o proximo aviso vai para o WhatsApp
    if (looking || document.hidden) return;
    looking = true;
    try {
      const resp = await fetch(`${box.dataset.url}?depois=${last}`, { credentials: "same-origin" });
      if (resp.status === 403) { window.location.reload(); return; }
      if (!resp.ok) return;
      const { messages } = await resp.json();
      messages.filter((line) => line.id > last).forEach((line) => { add(line); last = line.id; });
      if (messages.length) toEnd();
    } catch {
      /* sem internet: tenta na proxima volta */
    } finally {
      looking = false;
    }
  }

  form?.addEventListener("submit", () => { form.querySelector("button").disabled = true; });
  window.addEventListener("pageshow", () => { if (form) form.querySelector("button").disabled = false; });
  document.addEventListener("visibilitychange", look);
  setInterval(look, EVERY_MS);
  toEnd();
})();
