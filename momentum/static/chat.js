const form = document.querySelector("#chat");
const field = document.querySelector("#mensaje");
const button = form.querySelector("button");
const status = document.querySelector("#estado");
const list = document.querySelector("#mensajes");
const labels = {cliente: "Vos", asistente: "Momentum", asesor: "Asesor"};

let token = sessionStorage.getItem("momentum-chat");
let pending = null;
let lastHistory = "";
let reading = false;

async function request(path, body, {download = false} = {}) {
  const headers = token ? {Authorization: "Bearer " + token} : {};
  const options = {headers};
  if (body) {
    headers["Content-Type"] = "application/json";
    options.method = "POST";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  if (!response.ok) throw new Error("No pudimos conectar con el chat.");
  return download ? response.blob() : response.json();
}

function attachmentButton(file) {
  const download = document.createElement("button");
  download.type = "button";
  download.textContent = "Descargar " + file.nombre;
  download.addEventListener("click", async () => {
    download.disabled = true;
    try {
      const blob = await request("/chat/adjunto?" + new URLSearchParams({id: file.id}), undefined, {download: true});
      const href = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = href;
      link.download = file.nombre;
      link.click();
      setTimeout(() => URL.revokeObjectURL(href), 1000);
    } catch (_) {
      status.textContent = "El archivo ya no está disponible.";
    } finally {
      download.disabled = false;
    }
  });
  return download;
}

async function refresh() {
  if (!token || reading || document.hidden) return;
  reading = true;
  try {
    const {mensajes} = await request("/chat/historial");
    const serialized = JSON.stringify(mensajes);
    if (serialized !== lastHistory) {
      lastHistory = serialized;
      list.replaceChildren(...mensajes.map(item => {
        const entry = document.createElement("li");
        if (item.cita?.mensaje) {
          const quote = document.createElement("blockquote");
          quote.textContent = item.cita.mensaje;
          entry.append(quote);
        }
        if (item.reenviado) {
          const forwarded = document.createElement("small");
          forwarded.textContent = "Mensaje reenviado · ";
          entry.append(forwarded);
        }
        entry.append((labels[item.autor] ?? "Momentum") + ": ");
        if (item.autor !== "asistente") {
          if (item.mensaje) entry.append(item.mensaje + (item.adjunto ? " " : ""));
          if (item.adjunto) {
            const file = item.adjunto;
            entry.append(attachmentButton(file));
            if (previewableAttachments.has(file.mime)) {
              entry.append(attachmentPreviewButton(file, () => request("/chat/adjunto?" + new URLSearchParams({id: file.id}),
                undefined, {download: true}), error => { status.textContent = error; }));
            }
          }
          return entry;
        }
        for (const part of item.mensaje.split(/(https?:\/\/[^\s]+)/g)) {
          const url = URL.canParse(part) ? new URL(part) : null;
          if (url && (url.protocol === "https:" || url.origin === location.origin)
              && !url.username && !url.password && ["/confirmar", "/catalogo"].includes(url.pathname)) {
            const link = document.createElement("a");
            link.href = url.href;
            link.textContent = url.pathname === "/confirmar" ? "Completar pedido" : "Ver catálogo";
            entry.append(link);
          } else {
            entry.append(part);
          }
        }
        return entry;
      }));
    }
  } catch (error) {
    status.textContent = error.message;
  } finally {
    reading = false;
  }
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  const message = field.value.trim();
  if (!message) return;
  button.disabled = true;
  if (pending?.mensaje !== message) pending = {id: crypto.randomUUID(), mensaje: message};
  try {
    await request("/chat/mensaje", pending);
    pending = null;
    field.value = "";
    status.textContent = "Mensaje recibido.";
    await refresh();
  } catch (error) {
    status.textContent = error.message + " Intentá enviar de nuevo.";
  } finally {
    button.disabled = false;
  }
});

async function openChat() {
  try {
    if (!token) {
      token = (await request("/chat/sesion", {})).sesion;
      sessionStorage.setItem("momentum-chat", token);
    }
    button.disabled = false;
    status.textContent = "";
    await refresh();
    setInterval(refresh, 1600);
  } catch (error) {
    status.textContent = error.message;
  }
}
openChat();
