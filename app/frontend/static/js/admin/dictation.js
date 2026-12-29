/* Ditado por voz: grava no microfone, transcreve e escreve no campo. */
(function () {
  "use strict";
  const A = window.AlphatrixAdmin;
  if (!A) return;
  const URL_TRANSCRIBE = "/api/v1/admin/website/products/transcribe-description";
  const MAX_SECONDS = 120;

  /** Formato que este navegador sabe gravar. */
  const pickAudioMime = () => {
    if (typeof MediaRecorder === "undefined") return { mimeType: "", ext: ".webm" };
    const candidates = [
      { mimeType: "audio/webm;codecs=opus", ext: ".webm" },
      { mimeType: "audio/webm", ext: ".webm" },
      { mimeType: "audio/mp4", ext: ".m4a" },
      { mimeType: "audio/ogg;codecs=opus", ext: ".ogg" },
      { mimeType: "audio/ogg", ext: ".ogg" },
    ];
    for (const item of candidates) {
      if (typeof MediaRecorder.isTypeSupported === "function" && MediaRecorder.isTypeSupported(item.mimeType)) {
        return item;
      }
    }
    return { mimeType: "", ext: ".webm" };
  };

  /** Alguns navegadores informam um formato e gravam outro: vale o comeco do arquivo. */
  const detectBlobFormat = async (blob, fallbackMime, fallbackExt) => {
    try {
      const head = new Uint8Array(await blob.slice(0, 12).arrayBuffer());
      if (head.length >= 4 && head[0] === 0x1a && head[1] === 0x45 && head[2] === 0xdf && head[3] === 0xa3) {
        return { mime: "audio/webm", ext: ".webm" };
      }
      if (head.length >= 4 && head[0] === 0x4f && head[1] === 0x67 && head[2] === 0x67 && head[3] === 0x53) {
        return { mime: "audio/ogg", ext: ".ogg" };
      }
      if (head.length >= 8 && head[4] === 0x66 && head[5] === 0x74 && head[6] === 0x79 && head[7] === 0x70) {
        return { mime: "audio/mp4", ext: ".m4a" };
      }
      if (
        head.length >= 12 &&
        head[0] === 0x52 && head[1] === 0x49 && head[2] === 0x46 && head[3] === 0x46 &&
        head[8] === 0x57 && head[9] === 0x41 && head[10] === 0x56 && head[11] === 0x45
      ) {
        return { mime: "audio/wav", ext: ".wav" };
      }
    } catch {
      /* fica com o formato informado */
    }
    const clean = (fallbackMime || "audio/webm").split(";")[0].trim().toLowerCase();
    if (clean.includes("ogg")) return { mime: "audio/ogg", ext: ".ogg" };
    if (clean.includes("mp4") || clean.includes("m4a")) return { mime: "audio/mp4", ext: ".m4a" };
    if (clean.includes("wav")) return { mime: "audio/wav", ext: ".wav" };
    return { mime: clean || "audio/webm", ext: fallbackExt || ".webm" };
  };

  /** `show(texto, erro)` mostra a situacao; `idle` e `active` sao os textos do botao. */
  function dictate({ button, input, show, idle, active }) {
    let recorder = null;
    let unsent = null; // gravacao que o servidor nao conseguiu ler: da para enviar de novo

    async function finish(chunks, usedMime, ext) {
      const blob = new Blob(chunks, { type: usedMime });
      if (blob.size < 200) return show("Gravação muito curta. Fale mais perto do microfone.", true);
      const secondTry = Boolean(unsent);
      unsent = null;
      button.textContent = idle;
      button.disabled = true;
      show("Escrevendo o que você falou...");
      try {
        const detected = await detectBlobFormat(blob, usedMime, ext);
        const body = new FormData();
        body.append("file", new File([blob], `voz${detected.ext}`, { type: detected.mime }));
        const { transcript } = await A.adminApi(URL_TRANSCRIBE, { method: "POST", body });
        if (!transcript) return show("Não entendi o áudio. Tente de novo.", true);
        input.value = [input.value.trim(), transcript].filter(Boolean).join(" ");
        input.focus();
        show("Pronto. Confira o texto.");
      } catch (err) {
        if (secondTry) {
          show(err.message, true);
        } else {
          unsent = () => finish(chunks, usedMime, ext);
          button.textContent = "Enviar de novo";
          show(`${err.message} Sua gravação está guardada: clique em Enviar de novo.`, true);
        }
      } finally {
        button.disabled = false;
      }
      return undefined;
    }

    async function start() {
      if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
        show("O microfone não funciona neste navegador. Digite o texto.", true);
        return;
      }
      button.disabled = true;
      let stream;
      try {
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        const { mimeType, ext } = pickAudioMime();
        recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
        const chunks = [];
        let seconds = 0;
        const clock = () => `Gravando ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}. Clique para terminar.`;
        const timer = setInterval(() => {
          seconds += 1;
          show(clock());
          if (seconds >= MAX_SECONDS) recorder?.stop();
        }, 1000);
        recorder.addEventListener("dataavailable", (e) => { if (e.data.size) chunks.push(e.data); });
        recorder.addEventListener("stop", () => {
          const used = recorder.mimeType || mimeType || "audio/webm";
          recorder = null;
          clearInterval(timer);
          stream.getTracks().forEach((track) => track.stop());
          button.classList.remove("recording");
          button.textContent = idle;
          finish(chunks, used, ext);
        }, { once: true });
        recorder.start(250);
        button.classList.add("recording");
        button.textContent = active;
        show(clock());
      } catch (err) {
        recorder = null;
        stream?.getTracks().forEach((track) => track.stop());
        show(err.name === "NotAllowedError" ? "Libere o microfone no navegador para falar." : "Não consegui usar o microfone.", true);
      } finally {
        button.disabled = false;
      }
    }

    button.addEventListener("click", () => {
      if (recorder) recorder.stop();
      else if (unsent) unsent();
      else start();
    });
  }

  A.dictate = dictate;
  A.modules.dictation = {
    init() {
      const button = document.getElementById("wm-desc-mic-btn");
      const status = document.getElementById("wm-desc-mic-status");
      if (!button) return;
      dictate({
        button, input: document.getElementById("wm-prod-desc"), idle: "Falar descrição", active: "Parar e escrever",
        show: (text, isError = false) => {
          status.textContent = text;
          status.style.color = isError ? "var(--danger)" : "var(--muted)";
        },
      });
    },
  };
})();
