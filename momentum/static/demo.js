const $ = (selector) => document.querySelector(selector);
const scenario = $("#cliente");
const chats = new Map();
const hints = {
  habitual: "Probá con «Hola, hice un pedido». También podés escribir «Hola» y después «Sí».",
  primera: "Probá con «Hice una compra en el LIVE», «Ana Pérez» y el código ficticio MOM-DEMO-Q7K2P9F4.",
  duplicado: "Probá con «Soy Camila Torres y busco mi pedido» y después «No tengo el código».",
  distinto: "Probá con «Soy Laura Ríos y busco mi pedido» desde este otro número.",
  venta: "Probá con «¿Qué precios tienen?»."
};
let paused = false;

async function request(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)
  });
  if (!response.ok) throw new Error();
  return response.json();
}

function render() {
  $("#pista").textContent = hints[scenario.value];
  $("#chat").replaceChildren();
  for (const [type, message] of chats.get(scenario.value) || []) {
    const bubble = document.createElement("p");
    bubble.className = type;
    const link = type === "reply" && message.match(/https?:\/\/[^ ]+\/confirmar#[A-Za-z0-9_-]{43}$/);
    if (link) {
      bubble.textContent = message.slice(0, link.index);
      const anchor = document.createElement("a");
      anchor.href = link[0];
      anchor.target = "_blank";
      anchor.rel = "noopener noreferrer";
      anchor.textContent = "Abrir mi bolsa";
      bubble.append(anchor);
    } else {
      bubble.textContent = message;
    }
    $("#chat").append(bubble);
  }
  $("#chat").scrollTop = $("#chat").scrollHeight;
}

function add(client, type, message) {
  const lines = chats.get(client) || [];
  lines.push([type, message]);
  chats.set(client, lines);
  render();
}

function showList(target, values) {
  $(target).replaceChildren(...values.map(value => {
    const row = document.createElement("li");
    row.textContent = value;
    return row;
  }));
}

const confirmationDate = new Intl.DateTimeFormat("es-CO", {
  dateStyle: "medium", timeStyle: "short", timeZone: "America/Bogota"
});

function bagSummary(bag) {
  if (!bag.confirmada) return bag.id + " · Pendiente";
  const source = {chat: "chat", enlace: "enlace"}[bag.origen_confirmacion] || "origen sin registrar";
  const date = confirmationDate.format(new Date(bag.confirmada_en * 1000));
  return bag.id + " · Confirmada · " + source + " · " + date;
}

function showCases(cases) {
  const list = $("#casos");
  const snapshot = JSON.stringify(cases);
  if (list.dataset.snapshot === snapshot) return;
  list.dataset.snapshot = snapshot;
  list.replaceChildren();
  if (!cases.length) {
    const item = document.createElement("li");
    item.textContent = "No hay casos derivados.";
    list.append(item);
  }
  for (const item of cases) {
    const row = document.createElement("li");
    const label = [...scenario.options].find(option => option.value === item.cliente);
    row.textContent = label.textContent + " · " + (item.asesor || "Sin asignar");
    if (!item.asesor) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "Tomar caso";
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          const result = await request("/demo/asignar", {cliente: item.cliente, asesor: $("#asesor").value});
          $("#estado-casos").textContent = "Caso asignado a " + result.asesor + ".";
        } catch {
          $("#estado-casos").textContent = "No se pudo tomar el caso. Revisá si ya tiene responsable.";
        }
        await team();
        button.disabled = false;
      });
      row.append(" ", button);
    }
    list.append(row);
  }
}

async function team() {
  try {
    const result = await request("/demo/equipo");
    paused = result.pausado;
    $("#estado").textContent = (paused ? "Automatización pausada" : "Automatización activa") +
      " · Casos con el equipo: " + result.casos_en_atencion;
    $("#pausa").textContent = paused ? "Reanudar automatización" : "Pausar automatización";
    showCases(result.casos);
    showList("#bolsas", result.bolsas.map(bagSummary));
    showList("#auditoria", result.auditoria.map(event => event.action.replaceAll("_", " ") + (event.bag ? " · " + event.bag : "")));
  } catch {
    $("#estado").textContent = "No pudimos consultar el estado del equipo.";
  }
}

$("#pausa").addEventListener("click", async () => {
  try {
    await request("/demo/pausa", {pausado: !paused});
    await team();
  } catch {
    $("#estado").textContent = "No pudimos cambiar la pausa.";
  }
});
scenario.addEventListener("change", render);
$("#chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const client = scenario.value;
  const message = $("#mensaje").value.trim();
  if (!message) return;
  const button = $("#chat-form button");
  button.disabled = true;
  $("#mensaje").value = "";
  add(client, "mine", message);
  try {
    const job = await request("/demo/mensaje", {cliente: client, mensaje: message});
    for (let attempt = 0; attempt < 50; attempt++) {
      const result = await request("/demo/respuesta?evento=" + encodeURIComponent(job.evento));
      if (result.state !== "queued") {
        add(client, "reply", result.body || "Simulador: mensaje registrado para atención del equipo.");
        await team();
        return;
      }
      await new Promise(resolve => setTimeout(resolve, 200));
    }
    add(client, "reply", "Simulador: mensaje todavía en cola.");
  } catch {
    add(client, "reply", "Simulador: no pudimos consultar la respuesta.");
  } finally {
    button.disabled = false;
  }
});
render();
team();
setInterval(team, 3000);
