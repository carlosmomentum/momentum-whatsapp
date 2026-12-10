const el = (id) => document.getElementById(id);
const TAB_SESSION_KEY = "momentum.team.tab-session";
let tabSession = "";
try {
  tabSession = sessionStorage.getItem(TAB_SESSION_KEY) || "";
} catch (_) {
  // The server cookie remains available when storage is disabled.
}
let sessionVersion = 0;
let inbox = null;
let crm = null;
let selectedContact = null;
let selectedOrder = null;
const navButtons = [...document.querySelectorAll("[data-nav]")];
let activeView = initialView();
let selectedChat = null;
let chatRequest = 0;
let chatPolling = false;
let chatAction = false;
let windowClosed = false;
let pendingReply = null;
let chatListKey = "";
let chatMessagesKey = "";
let chatLabelsKey = "";
let quickReplies = [];
let chatFolder = "activos";
let threadMessages = [];
let quoteDraft = null;
let forwardDraft = null;
let attachmentDraft = null;
let notesKey = "";
const messageAuthors = {cliente: "Cliente", asistente: "Asistente", asesor: "Equipo"};
const deliveryStates = {pending: "En cola", sending: "Enviando", sent: "Aceptada por Meta", delivered: "Entregada",
  read: "Leída", blocked: "Bloqueada", failed: "Fallida", uncertain: "Resultado incierto"};
const attachmentLimit = 5 * 1024 * 1024;

function rememberTabSession(value) {
  tabSession = value || "";
  try {
    if (tabSession) sessionStorage.setItem(TAB_SESSION_KEY, tabSession);
    else sessionStorage.removeItem(TAB_SESSION_KEY);
  } catch (_) {
    // The in-memory session still works until the page is reloaded.
  }
}

async function api(path, payload, {download = false, accessCode} = {}) {
  const requestedSession = sessionVersion;
  const headers = {};
  if (accessCode) headers.Authorization = "Bearer " + accessCode;
  if (tabSession) headers["X-Momentum-Tab-Session"] = tabSession;
  const options = {headers};
  if (payload) {
    headers["Content-Type"] = "application/json";
    options.method = "POST";
    options.body = JSON.stringify(payload);
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    const messages = {
      401: "La credencial ya no es válida. Volvé a entrar con una credencial activa.",
      403: "Tu cuenta no tiene permiso para esta operación.",
      413: "El archivo supera el límite de 5 MB de esta vista de prueba.",
      409: "El caso ya cambió de responsable o la cuenta de destino no está disponible."
    };
    if (response.status === 401) {
      const details = await response.json().catch(() => ({}));
      if (details.error !== "credencial_invalida") {
        throw new Error("La vista previa no respondió. Volvé a intentar la recarga.");
      }
    } else if ([400, 404, 409].includes(response.status)) {
      const details = await response.json().catch(() => ({}));
      const attachmentErrors = {
        adjunto_invalido: "Elegí un archivo JPG, PNG, WebP, PDF o MP4 de hasta 5 MB.",
        adjunto_no_disponible: "El archivo ya no está disponible en esta conversación.",
        adjunto_envio_no_disponible: "Este canal todavía admite texto para los envíos conectados.",
        adjunto_whatsapp_invalido: "En WhatsApp de prueba podés adjuntar JPG, PNG, PDF o MP4.",
        reenvio_adjunto_no_disponible: "Los adjuntos se envían desde el cuadro de respuesta."
      };
      if (attachmentErrors[details.error]) throw new Error(attachmentErrors[details.error]);
      if (details.error === "pedido_no_disponible") throw new Error("El pedido ya no está disponible para tu cuenta.");
      if (details.error === "mensaje_original_no_disponible") throw new Error("El mensaje original ya no está disponible.");
      if (details.error === "mensaje_de_pedido_privado") {
        throw new Error("Ese mensaje contiene un código o enlace privado de pedido. Podés responderlo en el chat original.");
      }
      if (details.error === "conversacion_no_disponible") {
        throw new Error("El chat cambió de responsable o hay un mensaje en proceso. Actualizá e intentá de nuevo.");
      }
      if (details.error === "envio_social_no_disponible") {
        throw new Error("El envío de prueba requiere el chat autorizado, la ventana de Meta abierta y el servicio reanudado.");
      }
    }
    const error = new Error(messages[response.status] || "No se pudo completar la operación.");
    error.status = response.status;
    if (error.status === 401 && requestedSession === sessionVersion && !accessCode) {
      signOut();
      if (requestedSession > 0) el("error-acceso").textContent = "La sesión terminó. Volvé a ingresar.";
    }
    throw error;
  }
  return download ? response.blob() : response.json();
}

function signOut() {
  rememberTabSession("");
  sessionVersion++;
  document.querySelectorAll(".attachment-viewer[open]").forEach(dialog => dialog.close());
  inbox = null;
  crm = null;
  selectedContact = null;
  selectedOrder = null;
  clearConversation();
  chatListKey = "";
  el("canal-chat").value = "";
  el("atencion-chat").value = "";
  el("etiqueta-chat").replaceChildren(new Option("Todas", ""));
  setChatFolder("activos");
  el("dialogo-rapidas").close();
  el("editor-rapidas").reset();
  el("lista-rapidas").replaceChildren();
  quickReplies = [];
  el("ficha-pedido").close();
  el("ficha-cliente").close();
  el("form-ficha").reset();
  ["kpis", "embudo", "actividad-crm", "conversaciones-crm", "clientes-crm", "pedidos-crm",
    "historial-ficha", "pedidos-ficha", "detalle-pedido"].forEach(id => el(id).replaceChildren());
  ["buscar-conversacion", "buscar-cliente", "buscar-pedido", "filtro-estado-pedido",
    "filtro-origen-pedido"].forEach(id => el(id).value = "");
  el("titulo-pedido").textContent = "Pedido";
  el("estado-ficha-pedido").textContent = "";
  ["detalle-nombre", "detalle-canal", "carrito-ficha", "estado-ficha"].forEach(id => el(id).textContent = "");
  activeView = initialView();
  el("pausa-asistente").hidden = true;
  el("filtro-canal").value = "";
  el("filtro-asignacion").value = "";
  el("filtro-prioridad").checked = false;
  el("filtro-seguimiento").checked = false;
  el("buscar-caso").value = "";
  el("casos").replaceChildren();
  el("filas-reporte").replaceChildren();
  el("filas-pagos").replaceChildren();
  el("caja-verificada").textContent = "";
  el("configuracion-piloto").textContent = "";
  el("reporte").hidden = true;
  el("cola-mensajeria").textContent = "";
  el("seguimiento-comercial").hidden = true;
  el("audiencia-comercial").textContent = "";
  el("estado-campana").textContent = "";
  el("campana").reset();
  el("campanas-recientes").replaceChildren();
  el("instagram").hidden = true;
  el("lista-comentarios").replaceChildren();
  el("bandeja").hidden = true;
  el("acceso").hidden = false;
}

function initialView() {
  const candidate = location.hash.slice(1);
  return navButtons.some(button => button.dataset.nav === candidate) ? candidate : "resumen";
}

function navigate(view) {
  const button = navButtons.find(item => item.dataset.nav === view);
  if (!button || button.hidden) return;
  activeView = view;
  const url = new URL(location.href);
  url.hash = view === "resumen" ? "" : view;
  if (url.href !== location.href) window.history.replaceState(null, "", url);
  if (view === "casos" && inbox) renderCases();
  document.querySelectorAll("[data-view]").forEach(item => item.hidden = item.dataset.view !== view);
  document.querySelectorAll("[data-nav]").forEach(item => {
    if (item === button) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
  el("seccion-actual").textContent = button.textContent.trim().split(/\s+/).slice(1).join(" ");
}

function channel(sender) {
  return ({ig: "Instagram", fb: "Messenger", web: "Chat web"})[sender.split(":")[0]] ?? "WhatsApp";
}

function contactName(item) {
  return item.nombre || (channel(item.remitente) === "WhatsApp"
    ? item.remitente : channel(item.remitente) + " · " + item.remitente.slice(-6));
}

function contactStage(item) {
  if (item.estado === "team") return "Atención humana";
  if (item.carrito) return "Carrito abierto";
  if (crm.pedidos.some(order => order.remitente === item.remitente)) return "Con pedido";
  return "En conversación";
}

function tableRow(values) {
  const row = document.createElement("tr");
  for (const value of values) {
    const cell = document.createElement("td");
    cell.append(value);
    row.append(cell);
  }
  return row;
}

function contactButton(item, label) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.addEventListener("click", () => openContact(item));
  return button;
}

function activityRow(item, status = "") {
  const row = document.createElement("li");
  const button = document.createElement("button");
  button.type = "button";
  button.addEventListener("click", () => openConversation(item.remitente));
  button.className = "activity-link";
  if (item.remitente === selectedChat && status) button.setAttribute("aria-current", "true");
  const avatar = document.createElement("span");
  avatar.className = "avatar";
  avatar.setAttribute("aria-hidden", "true");
  avatar.textContent = contactName(item).split(/\s+/).slice(0, 2).map(word => word[0]).join("").toUpperCase();
  const subject = document.createElement("span");
  const title = document.createElement("strong");
  title.textContent = contactName(item);
  const preview = document.createElement("small");
  preview.textContent = item.mensaje || "Abrir conversación";
  subject.append(title, preview);
  if (status) {
    const owner = document.createElement("small");
    owner.textContent = status;
    owner.className = "chat-owner";
    subject.append(owner);
    if (item.etiquetas?.length) {
      const tags = document.createElement("small");
      tags.textContent = item.etiquetas.join(" · ");
      subject.append(tags);
    }
    const indicators = document.createElement("span");
    indicators.className = "inbox-badges";
    for (const [display, text, style] of [[item.fijada, "Fijado", ""], [item.no_leida, "No leído", "unread"]]) {
      if (!display) continue;
      const label = document.createElement("span");
      label.className = "badge " + style;
      label.textContent = text;
      indicators.append(label);
    }
    if (indicators.childElementCount) subject.append(indicators);
  }
  const tag = document.createElement("span");
  tag.className = "badge";
  tag.textContent = channel(item.remitente);
  button.append(avatar, subject, tag);
  row.append(button);
  return row;
}

function renderWorkspace() {
  if (!crm) return;
  const totals = [
    ["Clientes", crm.total_clientes, "clientes"],
    ["Carritos abiertos", crm.total_carritos, "clientes"],
    ["Pedidos registrados", crm.total_pedidos, "pedidos"],
    ["Casos abiertos", inbox.casos.length, "casos"],
  ];
  el("kpis").replaceChildren(...totals.map(([label, value, view]) => {
    const tile = document.createElement("button");
    tile.className = "kpi";
    const amount = document.createElement("strong");
    amount.textContent = value;
    tile.append(label, amount);
    tile.addEventListener("click", () => navigate(view));
    return tile;
  }));
  const stages = ["En conversación", "Carrito abierto", "Con pedido", "Atención humana"];
  const counts = stages.map(label => crm.clientes.filter(item => contactStage(item) === label).length);
  el("embudo").replaceChildren(...stages.map((label, index) => {
    const row = document.createElement("div");
    const name = document.createElement("span");
    name.textContent = label;
    const value = document.createElement("strong");
    value.textContent = counts[index];
    const bar = document.createElement("progress");
    bar.max = Math.max(...counts, 1);
    bar.value = counts[index];
    bar.setAttribute("aria-label", label);
    row.append(name, value, bar);
    return row;
  }));
  const recent = crm.clientes.filter(item => item.actividad);
  const matches = (value, query) => searchText(value).includes(searchText(query.trim()));
  function setActivity(id, items, empty) {
    const placeholder = document.createElement("li");
    placeholder.textContent = empty;
    el(id).replaceChildren(...(items.length ? items.map(activityRow) : [placeholder]));
  }
  setActivity("actividad-crm", recent.slice(0, 5), "Todavía no hay mensajes recientes.");
  renderConversationList();
  const people = crm.clientes.filter(item => matches([item.remitente, contactName(item), ...(item.etiquetas || [])].join(" "),
                                                      el("buscar-cliente").value));
  el("clientes-crm").replaceChildren(...people.map(item => tableRow([
    contactName(item), channel(item.remitente), item.etiquetas?.join(" · ") || "—", contactStage(item), contactButton(item, "Abrir ficha")
  ])));
  el("estado-clientes").textContent = people.length ? "" : "No hay clientes que coincidan.";
  renderOrders();
}

function orderButton(order) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = order.pedido;
  button.addEventListener("click", () => openOrder(order));
  return button;
}

function renderOrders() {
  if (!crm) return;
  const filter = el("filtro-estado-pedido");
  const previous = filter.value;
  const states = [...new Set(crm.pedidos.map(order => order.estado))].sort();
  filter.replaceChildren(new Option("Todos", ""), ...states.map(state => new Option(state)));
  if (states.includes(previous)) filter.value = previous;
  const origin = el("filtro-origen-pedido").value;
  const query = searchText(el("buscar-pedido").value.trim());
  const orders = crm.pedidos.filter(order => (!filter.value || order.estado === filter.value)
    && (!origin || order.origen === origin)
    && searchText([order.pedido, order.cliente, order.detalle].join(" ")).includes(query));
  el("pedidos-crm").replaceChildren(...orders.map(item => {
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = item.estado;
    return tableRow([orderButton(item), item.cliente, item.detalle, cop.format(item.valor), badge, item.origen]);
  }));
  el("estado-pedidos").textContent = orders.length
    ? `${orders.length} de ${crm.total_pedidos} pedidos` : "No hay pedidos que coincidan.";
}

async function openOrder(item) {
  const request = {sender: null};
  const dialog = el("ficha-pedido");
  selectedOrder = request;
  el("titulo-pedido").textContent = item.pedido;
  el("estado-ficha-pedido").textContent = "Cargando pedido…";
  el("detalle-pedido").replaceChildren();
  el("chat-pedido").hidden = true;
  if (!dialog.open) dialog.showModal();
  try {
    const order = await api("/equipo/crm/pedido", {clave: item.clave});
    if (selectedOrder !== request || !dialog.open) return;
    const fields = [
      ["Cliente", order.cliente], ["Origen", order.origen], ["Estado", order.estado],
      ["Prendas", order.detalle], ["Valor del pedido", cop.format(order.valor)],
      ["Municipio", order.municipio],
    ];
    if (order.fecha) {
      const date = new Intl.DateTimeFormat("es-CO", {dateStyle: "medium", timeZone: "America/Bogota"});
      fields.push([order.origen === "LIVE" ? "Confirmado el" : "Creado el", date.format(order.fecha * 1000)]);
    }
    if (order.pago) {
      const payment = order.pago;
      fields.push(["Registro de pago", payment.fecha], ["Canal de venta", payment.canal],
        ["Sede", payment.sede], ["Prendas cobradas", cop.format(payment.prendas)],
        ["Flete pagado", cop.format(payment.flete)], ["Recaudo pendiente", cop.format(payment.recaudo)]);
    }
    el("detalle-pedido").replaceChildren(...fields.filter(([, value]) => value).flatMap(([label, value]) => {
      const term = document.createElement("dt");
      const detail = document.createElement("dd");
      term.textContent = label;
      detail.textContent = value;
      return [term, detail];
    }));
    request.sender = order.remitente;
    el("chat-pedido").hidden = !request.sender || !conversations().has(request.sender);
    el("estado-ficha-pedido").textContent = "";
  } catch (error) {
    if (selectedOrder === request && dialog.open) el("estado-ficha-pedido").textContent = error.message;
  }
}

async function openContact(item) {
  const current = sessionVersion;
  selectedContact = item;
  el("detalle-nombre").textContent = contactName(item);
  el("detalle-canal").textContent = channel(item.remitente);
  el("nombre-ficha").value = item.nombre || "";
  el("etiqueta-ficha").value = item.etiqueta;
  el("estado-ficha").textContent = "Cargando conversación…";
  el("historial-ficha").replaceChildren();
  el("pedidos-ficha").replaceChildren();
  el("carrito-ficha").textContent = "";
  if (!el("ficha-cliente").open) el("ficha-cliente").showModal();
  try {
    const {mensajes, carrito, pedidos} = await api("/equipo/crm/cliente",
      {remitente: item.remitente, incluir_pedidos: true});
    if (current !== sessionVersion || item !== selectedContact) return;
    el("historial-ficha").replaceChildren(...mensajes.map(message => {
      const row = document.createElement("li");
      row.textContent = message.autor + ": " + message.mensaje;
      return row;
    }));
    el("estado-ficha").textContent = mensajes.length ? "" : "Sin mensajes recientes.";
    el("carrito-ficha").textContent = carrito || "";
    if (pedidos.length) {
      el("pedidos-ficha").replaceChildren(...pedidos.map(order => {
        const row = document.createElement("li");
        row.append(orderButton(order), " · " + order.estado);
        return row;
      }));
    } else {
      const placeholder = document.createElement("li");
      placeholder.textContent = "Sin pedidos registrados.";
      el("pedidos-ficha").append(placeholder);
    }
  } catch (error) {
    if (current === sessionVersion && selectedContact === item) el("estado-ficha").textContent = error.message;
  }
}

function control(label) {
  const button = document.createElement("button");
  button.type = "submit";
  button.textContent = label;
  return button;
}

const postSale = {
  posventa: "Posventa",
  posventa_seguimiento: "Seguimiento de envío",
  posventa_entrega: "Pedido sin entregar",
  posventa_cambio_talla: "Cambio de talla",
  posventa_devolucion: "Devolución",
  posventa_reclamo: "Reclamo",
};
const caseReasons = {
  ...postSale,
  intervencion_manual: "Intervención manual",
  procesamiento_fallido: "Error al procesar mensaje",
  meta_failed: "Envío fallido",
  meta_uncertain: "Envío de resultado incierto",
  meta_blocked: "Envío bloqueado",
  meta_envio_interrumpido: "Envío interrumpido",
};
const assistantReturnReasons = new Set(["derivada_por_pausa", "asesor_solicitado", "asesor_solicitado_por_audio", "intervencion_manual"]);

function conversations() {
  const items = new Map(crm.clientes.filter(item => item.actividad || item.estado === "team")
    .map(item => [item.remitente, item]));
  for (const item of inbox.casos) {
    items.set(item.remitente, {...items.get(item.remitente), ...item, estado: "team"});
  }
  return items;
}

function conversationOwner(item) {
  if (item.asesor === inbox.usuario) return "A tu cargo";
  if (item.asesor) return "Asesor: " + item.asesor;
  if (item.estado === "team") return "Sin asignar";
  return inbox.pausado ? "Asistente pausado" : "Atiende el asistente";
}

function renderConversationList() {
  const query = searchText(el("buscar-conversacion").value.trim());
  const network = el("canal-chat").value;
  const filter = el("atencion-chat").value;
  const conversationsList = [...conversations().values()];
  const labelSelector = el("etiqueta-chat");
  const label = labelSelector.value;
  const labels = [...new Set(conversationsList.flatMap(item => item.etiquetas || []))].sort((a, b) => a.localeCompare(b, "es"));
  if (JSON.stringify([...labelSelector.options].slice(1).map(option => option.value)) !== JSON.stringify(labels)) {
    labelSelector.replaceChildren(new Option("Todas", ""), ...labels.map(value => new Option(value, value)));
    if (labels.includes(label)) labelSelector.value = label;
  }
  const items = conversationsList.filter(item => {
    if (Boolean(item.archivada) !== (chatFolder === "archivados")) return false;
    if (chatFolder === "no-leidos" && !item.no_leida) return false;
    if (network && network !== channel(item.remitente)) return false;
    if (labelSelector.value && !item.etiquetas?.includes(labelSelector.value)) return false;
    const status = {bot: item.estado !== "team", team: item.estado === "team",
      mine: item.asesor === inbox.usuario, waiting: item.estado === "team" && !item.asesor};
    return (!filter || status[filter]) && searchText([contactName(item), item.remitente, item.mensaje,
      ...(item.etiquetas || [])].join(" ")).includes(query);
  });
  const key = JSON.stringify([chatFolder, selectedChat, items, items.map(conversationOwner)]);
  if (key === chatListKey) return;
  chatListKey = key;
  const rows = items.map(item => activityRow(item, conversationOwner(item)));
  if (rows.length === 0) {
    const empty = document.createElement("li");
    empty.textContent = "No hay conversaciones que coincidan.";
    rows.push(empty);
  }
  el("conversaciones-crm").replaceChildren(...rows);
}

function setChatFolder(folder) {
  chatFolder = folder;
  document.querySelectorAll("[data-folder]").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.folder === folder));
  });
  if (inbox && crm) renderConversationList();
}

function clearConversation() {
  selectedChat = null;
  pendingReply = null;
  setAttachmentDraft();
  renderReplyWindow(null);
  setQuoteDraft();
  forwardDraft = null;
  el("dialogo-reenvio").close();
  el("mensaje-reenvio").textContent = "";
  el("destino-reenvio").replaceChildren();
  chatMessagesKey = "";
  threadMessages = [];
  chatLabelsKey = "";
  chatRequest++;
  el("chat-vacio").hidden = false;
  el("chat-detalle").hidden = true;
  el("buzon-chats").classList.remove("chat-open");
  el("chat-respuesta").reset();
  el("chat-etiqueta-form").reset();
  el("chat-etiquetas").open = false;
  el("solo-destacados").setAttribute("aria-pressed", "false");
  el("notas-hilo").open = false;
  el("notas-hilo-form").reset();
  el("notas-hilo-lista").replaceChildren();
  el("notas-hilo-estado").textContent = "";
  notesKey = "";
  el("chat-opciones").open = false;
  el("buscador-hilo").open = false;
  el("buscar-en-hilo").value = "";
  el("conteo-busqueda-hilo").textContent = "";
  el("chat-etiquetas-lista").replaceChildren();
  showEmojis(false);
  el("chat-mensajes").replaceChildren();
  for (const id of ["chat-nombre", "chat-responsable", "chat-entrega", "chat-estado"]) el(id).textContent = "";
}

function threadAction(item) {
  if (item.estado !== "team" && item.estado !== "panel_resume" && inbox.rol === "supervisor") {
    return ["Tomar conversación", "/equipo/intervenir"];
  }
  if (item.estado === "team" && !item.asesor) return ["Tomar conversación", "/equipo/tomar"];
  if (mayReply(item) && assistantReturnReasons.has(item.motivo) && !inbox.pausado) {
    return ["Devolver al asistente", "/equipo/devolver-asistente"];
  }
  return [];
}

function mayReply(item) {
  return item.estado === "team" && Boolean(item.asesor) && (item.asesor === inbox.usuario || inbox.rol === "supervisor");
}

async function updateChatPreference(action, button) {
  const current = sessionVersion;
  const sender = selectedChat;
  button.disabled = true;
  try {
    await api("/equipo/crm/bandeja", {remitente: sender, accion: action});
    if (current !== sessionVersion) return;
    const text = {fijar: "Chat fijado.", desfijar: "Chat desfijado.", archivar: "Chat archivado.",
      desarchivar: "Chat desarchivado.", no_leida: "Chat marcado como no leído."};
    if (sender === selectedChat && ["archivar", "desarchivar", "no_leida"].includes(action)) clearConversation();
    await updateConversations();
    el("estado").textContent = text[action];
  } catch (error) {
    if (current === sessionVersion && sender === selectedChat) el("chat-estado").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function renderThreadLabels(item) {
  const allowed = inbox.rol === "supervisor" || item.asesor === inbox.usuario;
  const labels = item.etiquetas || [];
  el("chat-etiquetas").hidden = !allowed;
  const key = JSON.stringify([item.remitente, allowed, labels]);
  if (key === chatLabelsKey) return;
  chatLabelsKey = key;
  el("chat-etiquetas-resumen").textContent = labels.join(" · ");
  el("chat-etiquetas-lista").replaceChildren(...labels.map(label => {
    const row = document.createElement("li");
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "badge";
    remove.textContent = label + " ×";
    remove.setAttribute("aria-label", "Quitar etiqueta " + label);
    remove.addEventListener("click", () => changeThreadLabel(label, "quitar", remove));
    row.append(remove);
    return row;
  }));
}

async function changeThreadLabel(label, action, button) {
  const sender = selectedChat;
  const current = sessionVersion;
  button.disabled = true;
  try {
    await api("/equipo/crm/etiqueta", {remitente: sender, etiqueta: label, accion: action});
    if (sessionVersion !== current) return;
    if (selectedChat === sender && action === "agregar") el("chat-etiqueta-form").reset();
    await updateConversations();
    if (selectedChat === sender) el("chat-estado").textContent = action === "agregar" ? "Etiqueta guardada." : "Etiqueta quitada.";
  } catch (error) {
    if (sessionVersion === current && selectedChat === sender) el("chat-estado").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function insertInComposer(value, {append = false} = {}) {
  const field = el("chat-texto");
  const start = append ? field.value.length : field.selectionStart;
  const end = append ? start : field.selectionEnd;
  const text = append && field.value.trim() ? "\n" + value : value;
  if (field.value.length - (end - start) + text.length > field.maxLength) {
    el("chat-estado").textContent = "El mensaje admite hasta 1000 caracteres.";
    return;
  }
  field.setRangeText(text, start, end, "end");
  field.focus();
}

function showEmojis(show) {
  el("chat-emojis").hidden = !show;
  el("abrir-emojis").setAttribute("aria-expanded", String(show));
}

function renderQuickReplies() {
  const query = searchText(el("buscar-rapidas").value.trim().replace(/^\//, ""));
  const results = quickReplies.filter(item => searchText(item.atajo + " " + item.mensaje).includes(query));
  el("lista-rapidas").replaceChildren(...results.map(item => {
    const row = document.createElement("li");
    const use = document.createElement("button");
    use.type = "button";
    use.className = "use-reply";
    use.textContent = "/" + item.atajo;
    const preview = document.createElement("span");
    preview.textContent = item.mensaje;
    use.append(preview);
    use.addEventListener("click", () => {
      el("dialogo-rapidas").close();
      insertInComposer(item.mensaje, {append: true});
    });
    row.append(use);
    if (inbox.rol === "supervisor") {
      const edit = document.createElement("button");
      edit.type = "button";
      edit.textContent = "Editar";
      edit.setAttribute("aria-label", "Editar /" + item.atajo);
      edit.addEventListener("click", () => editQuickReply(item));
      row.append(edit);
    }
    return row;
  }));
  if (!results.length) {
    const empty = document.createElement("li");
    empty.textContent = "No hay respuestas que coincidan.";
    el("lista-rapidas").append(empty);
  }
}

function editQuickReply(item = null) {
  el("estado-rapidas").textContent = "";
  el("atajo-rapida").value = item?.atajo || "";
  el("atajo-rapida").readOnly = Boolean(item);
  el("mensaje-rapida").value = item?.mensaje || "";
  el("nueva-rapida").hidden = !item;
  el("borrar-rapida").hidden = !item;
  if (item) {
    el("gestionar-rapidas").open = true;
    el("mensaje-rapida").focus();
  }
}

async function openQuickReplies() {
  const current = sessionVersion;
  el("buscar-rapidas").value = "";
  el("gestionar-rapidas").hidden = inbox.rol !== "supervisor";
  el("gestionar-rapidas").open = false;
  editQuickReply();
  showEmojis(false);
  el("dialogo-rapidas").showModal();
  el("buscar-rapidas").focus();
  el("lista-rapidas").replaceChildren();
  el("estado-rapidas").textContent = "Cargando respuestas…";
  try {
    const {respuestas} = await api("/equipo/respuestas-rapidas");
    if (current !== sessionVersion) return;
    quickReplies = respuestas;
    renderQuickReplies();
    el("estado-rapidas").textContent = "";
  } catch (error) {
    if (current === sessionVersion) el("estado-rapidas").textContent = error.message;
  }
}

async function saveQuickReply(body, button) {
  const current = sessionVersion;
  const shortcut = el("atajo-rapida").value.trim().toLowerCase();
  button.disabled = true;
  try {
    const {respuestas} = await api("/equipo/respuestas-rapidas", {atajo: shortcut, mensaje: body});
    if (current !== sessionVersion) return;
    quickReplies = respuestas;
    renderQuickReplies();
    editQuickReply();
    el("estado-rapidas").textContent = body === null ? "Respuesta eliminada." : "Respuesta guardada.";
  } catch (error) {
    if (current === sessionVersion) el("estado-rapidas").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function drawMessages(messages) {
  threadMessages = messages;
  const query = searchText(el("buscar-en-hilo").value.trim());
  const onlyStarred = el("solo-destacados").getAttribute("aria-pressed") === "true";
  const visible = messages.filter(message => (!onlyStarred || message.destacado)
    && (!query || searchText([message.mensaje, message.adjunto?.nombre].join(" ")).includes(query)));
  const key = JSON.stringify([query, onlyStarred, visible]);
  if (key === chatMessagesKey) return;
  chatMessagesKey = key;
  const list = el("chat-mensajes");
  const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
  const clock = new Intl.DateTimeFormat("es-CO", {hour: "2-digit", minute: "2-digit", timeZone: "America/Bogota"});
  el("conteo-busqueda-hilo").textContent = query
    ? (visible.length === 1 ? "1 coincidencia" : `${visible.length} coincidencias`) : "";
  const rows = visible.map(message => {
    const row = document.createElement("li");
    row.className = message.autor === "cliente" ? "incoming" : "outgoing";
    const meta = document.createElement("div");
    meta.className = "message-meta";
    const author = document.createElement("strong");
    author.textContent = messageAuthors[message.autor] || message.autor;
    const time = document.createElement("time");
    time.textContent = clock.format(message.fecha * 1000);
    meta.append(author, time);
    if (message.destacado) {
      const star = document.createElement("span");
      star.className = "message-star";
      star.textContent = "★";
      star.setAttribute("aria-label", "Destacado");
      meta.append(star);
    }
    if (message.id) meta.append(messageMenu(message));
    row.append(meta);
    if (message.reenviado) {
      const forwarded = document.createElement("small");
      forwarded.className = "forward-label";
      forwarded.textContent = "↪ Reenviado";
      row.append(forwarded);
    }
    if (message.cita) {
      const quote = document.createElement("blockquote");
      quote.className = "quote-preview";
      const quotedAuthor = document.createElement("strong");
      const quotedText = document.createElement("p");
      quotedAuthor.textContent = messageAuthors[message.cita.autor] || "Cita";
      quotedText.textContent = message.cita.mensaje || "Mensaje original ya no disponible.";
      quote.append(quotedAuthor, quotedText);
      row.append(quote);
    }
    if (message.mensaje) {
      const body = document.createElement("p");
      body.textContent = message.mensaje;
      row.append(body);
    }
    if (message.adjunto) {
      const attachment = document.createElement("button");
      attachment.type = "button";
      attachment.className = "message-attachment";
      attachment.textContent = "Descargar " + message.adjunto.nombre + " · " + fileSize(message.adjunto.bytes);
      const sender = selectedChat;
      attachment.addEventListener("click", () => downloadAttachment(sender, message.adjunto, attachment));
      row.append(attachment);
      if (previewableAttachments.has(message.adjunto.mime)) {
        const current = sessionVersion;
        row.append(attachmentPreviewButton(message.adjunto, async () => {
          const blob = await loadAttachment(sender, message.adjunto);
          return current === sessionVersion ? blob : null;
        }, error => {
          if (current === sessionVersion && sender === selectedChat) el("chat-estado").textContent = error;
        }));
      }
    }
    if (deliveryStates[message.entrega]) {
      const receipt = document.createElement("small");
      receipt.className = "message-delivery";
      receipt.dataset.state = message.entrega;
      receipt.textContent = deliveryStates[message.entrega];
      row.append(receipt);
    }
    return row;
  });
  if (!rows.length) {
    const empty = document.createElement("li");
    empty.textContent = query ? "No hay mensajes que coincidan."
      : onlyStarred ? "Todavía no hay mensajes destacados en este chat." : "No hay mensajes recientes en este hilo.";
    rows.push(empty);
  }
  list.replaceChildren(...rows);
  if (atEnd) list.scrollTop = list.scrollHeight;
}

function messageMenu(message) {
  const menu = document.createElement("details");
  menu.className = "message-menu";
  const trigger = document.createElement("summary");
  trigger.textContent = "⋯";
  trigger.setAttribute("aria-label", "Acciones del mensaje");
  trigger.title = "Acciones del mensaje";
  const actions = document.createElement("div");
  const choices = [["Responder", setQuoteDraft],
    [message.destacado ? "Quitar de destacados" : "Destacar", updateMessageStar]];
  if (!message.adjunto) choices.splice(1, 0, ["Reenviar", openForward]);
  for (const [label, use] of choices) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.addEventListener("click", () => {
      menu.open = false;
      use(message);
    });
    actions.append(button);
  }
  menu.append(trigger, actions);
  return menu;
}

function setQuoteDraft(message = null) {
  quoteDraft = message;
  el("borrador-cita").hidden = !message;
  el("cita-autor").textContent = message ? "Responder a " + (messageAuthors[message.autor] || message.autor) : "";
  el("cita-mensaje").textContent = message?.mensaje || message?.adjunto?.nombre || "";
  if (!message) return;
  if (!el("chat-respuesta").hidden) {
    el("chat-texto").focus();
    return;
  }
  el("chat-estado").textContent = "Tomá la conversación para enviar la respuesta citada.";
  el("chat-control").focus();
}

async function updateMessageStar(message) {
  const sender = selectedChat;
  const current = sessionVersion;
  try {
    await api("/equipo/crm/destacar", {remitente: sender, id: message.id, destacado: !message.destacado});
    if (sender === selectedChat && current === sessionVersion) await loadConversation();
  } catch (error) {
    if (sender === selectedChat && current === sessionVersion) el("chat-estado").textContent = error.message;
  }
}

function fileSize(bytes) {
  return bytes >= 1024 * 1024 ? (bytes / 1048576).toLocaleString("es-CO", {maximumFractionDigits: 1}) + " MB"
    : Math.max(1, Math.ceil(bytes / 1024)) + " KB";
}

function setAttachmentDraft(file = null) {
  attachmentDraft = file;
  el("archivo-chat").value = "";
  el("borrador-adjunto").hidden = !file;
  el("adjunto-nombre").textContent = file?.name || "";
  el("adjunto-tamano").textContent = file ? fileSize(file.size) : "";
}

function readAttachment(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener("load", () => resolve({nombre: file.name, base64: reader.result.split(",", 2)[1]}));
    reader.addEventListener("error", () => reject(new Error("No se pudo leer el archivo. Elegilo de nuevo.")));
    reader.readAsDataURL(file);
  });
}

async function downloadAttachment(sender, file, button) {
  const current = sessionVersion;
  button.disabled = true;
  try {
    const blob = await loadAttachment(sender, file);
    if (current !== sessionVersion) return;
    downloadFile(blob, file.nombre);
  } catch (error) {
    if (current === sessionVersion && sender === selectedChat) el("chat-estado").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function loadAttachment(sender, file) {
  const query = new URLSearchParams({remitente: sender, id: file.id});
  return api("/equipo/adjunto?" + query, undefined, {download: true});
}

function downloadFile(blob, name) {
  const href = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = href;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
}

function renderThreadNotes(notes) {
  const key = JSON.stringify(notes);
  if (notesKey === key) return;
  notesKey = key;
  el("notas-hilo-lista").replaceChildren(...notes.map(note => {
    const row = document.createElement("li");
    const author = document.createElement("strong");
    author.textContent = note.autor;
    const text = document.createElement("p");
    text.textContent = note.nota;
    row.append(author, text);
    return row;
  }));
}

function openForward(message) {
  const options = [...conversations().values()].filter(item => item.remitente !== selectedChat);
  forwardDraft = {origin: selectedChat, message: message.id, id: crypto.randomUUID()};
  el("mensaje-reenvio").textContent = message.mensaje;
  el("destino-reenvio").replaceChildren(new Option("Elegí una conversación", ""), ...options.map(item =>
    new Option(contactName(item) + " · " + channel(item.remitente), item.remitente)));
  el("dialogo-reenvio").showModal();
  updateForwardControls();
  el("destino-reenvio").focus();
}

function updateForwardControls() {
  if (!forwardDraft) return;
  const item = conversations().get(el("destino-reenvio").value);
  const canSend = item && mayReply(item);
  const path = item ? threadAction(item)[1] : null;
  const canTake = path === "/equipo/tomar" || path === "/equipo/intervenir";
  el("enviar-reenvio").disabled = !canSend;
  el("tomar-destino").hidden = !canTake;
  el("tomar-destino").dataset.path = canTake ? path : "";
  el("estado-reenvio").textContent = item && !canSend
    ? (canTake ? "Tomá el chat de destino para poder reenviar." : "El destino debe estar disponible para atención manual.") : "";
}

async function loadConversation({markRead = false} = {}) {
  if (!selectedChat || !inbox || !crm) return;
  const sender = selectedChat;
  const item = conversations().get(sender);
  const request = ++chatRequest;
  if (!item) {
    clearConversation();
    renderConversationList();
    return;
  }
  el("chat-vacio").hidden = true;
  el("chat-detalle").hidden = false;
  el("buzon-chats").classList.add("chat-open");
  el("chat-nombre").textContent = contactName(item);
  el("chat-responsable").textContent = channel(sender) + " · " + conversationOwner(item);
  const [label] = threadAction(item);
  el("chat-control").hidden = !label;
  el("chat-control").textContent = label || "";
  el("chat-respuesta").hidden = !mayReply(item);
  el("notas-hilo").hidden = !mayReply(item);
  el("chat-opciones").hidden = inbox.rol !== "supervisor" && item.asesor !== inbox.usuario;
  el("chat-fijar").textContent = item.fijada ? "Desfijar chat" : "Fijar chat";
  el("chat-fijar").dataset.action = item.fijada ? "desfijar" : "fijar";
  el("chat-archivar").textContent = item.archivada ? "Desarchivar chat" : "Archivar chat";
  el("chat-archivar").dataset.action = item.archivada ? "desarchivar" : "archivar";
  renderThreadLabels(item);
  if (!item.asesor && item.estado === "team" && inbox.rol !== "supervisor") {
    el("buscador-hilo").hidden = true;
    el("solo-destacados").hidden = true;
    el("chat-mensajes").replaceChildren();
    el("chat-estado").textContent = "Tomá la conversación para ver el historial y responder.";
    return;
  }
  el("buscador-hilo").hidden = false;
  el("solo-destacados").hidden = false;
  try {
    const {mensajes, envios, notas, ventana_whatsapp} = await api("/equipo/crm/cliente", {remitente: sender, marcar_leida: markRead});
    if (request !== chatRequest) return;
    drawMessages(mensajes);
    renderThreadNotes(notas || []);
    renderReplyWindow(ventana_whatsapp);
    if (markRead) {
      const contact = crm.clientes.find(entry => entry.remitente === sender);
      if (contact) contact.no_leida = 0;
      renderConversationList();
    }
    el("chat-entrega").textContent = !mensajes.some(item => item.entrega) && envios?.length
      ? "Último envío del equipo · " + deliveryStates[envios[0]] : "";
  } catch (error) {
    if (request !== chatRequest) return;
    if (activeView === "conversaciones") el("chat-estado").textContent = error.message;
  }
}

function renderReplyWindow(window) {
  const banner = el("ventana-whatsapp");
  banner.hidden = !window;
  windowClosed = Boolean(window && (!window.abierta || inbox?.pausado));
  el("chat-enviar").disabled = chatAction || windowClosed;
  if (!window) {
    banner.textContent = "";
    return;
  }
  banner.dataset.open = String(!windowClosed);
  const local = new Intl.DateTimeFormat("es-CO", {
    day: "numeric", month: "short", hour: "numeric", minute: "2-digit", timeZone: "America/Bogota"
  });
  if (inbox?.pausado) {
    banner.textContent = "El envío de respuestas está pausado.";
  } else if (window.abierta) {
    banner.textContent = "Respuestas disponibles hasta el " + local.format(window.vence * 1000) + " (Colombia).";
  } else {
    banner.textContent = "El cliente debe enviar un mensaje por WhatsApp para abrir la ventana de respuesta.";
  }
}

function openConversation(sender) {
  if (selectedChat !== sender) clearConversation();
  selectedChat = sender;
  navigate("conversaciones");
  renderConversationList();
  return loadConversation({markRead: true});
}

async function updateConversations() {
  const current = sessionVersion;
  const [cases, workspace] = await Promise.all([api("/equipo/casos"), api("/equipo/crm")]);
  if (sessionVersion !== current) return;
  inbox = cases;
  crm = workspace;
  renderConversationList();
  await loadConversation();
}

function caseRow(item, role) {
  const row = document.createElement("li");
  const reason = caseReasons[item.motivo] ?? (item.motivo ? item.motivo.replaceAll("_", " ") : "atención humana");
  row.textContent = item.canal + " · " + (item.canal !== "WhatsApp" ? "Chat " + item.remitente.slice(-8) : item.remitente) + " · " + reason + " · " + (item.asesor || "Sin asignar");
  if (item.referencia_visual) row.append(" · Referencia visual por verificar: " + item.referencia_visual);
  if (item.pedido_panel) row.append(" · Pedido por verificar: " + item.pedido_panel);
  if (item.prioridad === "alta") row.append(" · Prioridad alta");
  if (item.seguimiento) row.append(" · Seguimiento: " + item.seguimiento + (item.seguimiento_pendiente ? " · Por atender" : ""));
  if (item.ultimo_mensaje) {
    const preview = document.createElement("p");
    preview.textContent = "Último mensaje: " + item.ultimo_mensaje;
    row.append(preview);
  }
  const open = document.createElement("button");
  open.type = "button";
  open.textContent = "Abrir en Conversaciones";
  open.addEventListener("click", () => openConversation(item.remitente));
  row.append(" ", open);
  if (item.pedido_panel && item.asesor) {
    const resume = document.createElement("form");
    resume.append(control("Retomar después de vincular WhatsApp"));
    resume.addEventListener("submit", event => {
      event.preventDefault();
      changeCase(resume, "/equipo/retomar-pedido", {remitente: item.remitente});
    });
    row.append(resume);
  }
  const form = document.createElement("form");
  if (!item.asesor) {
    form.append(control("Tomar caso"));
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      changeCase(form, "/equipo/tomar", {remitente: item.remitente});
    });
  } else if (role === "supervisor") {
    const label = document.createElement("label");
    const target = document.createElement("input");
    target.required = true;
    target.maxLength = 40;
    label.append("Alias del nuevo responsable ", target);
    form.append(label, control("Transferir"));
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      changeCase(form, "/equipo/transferir", {
        remitente: item.remitente, desde: item.asesor, hacia: target.value.trim()
      });
    });
  }
  if (item.asesor) {
    const priority = item.prioridad === "alta" ? "normal" : "alta";
    const priorityForm = document.createElement("form");
    priorityForm.append(control(priority === "alta" ? "Marcar prioridad alta" : "Volver a prioridad normal"));
    priorityForm.addEventListener("submit", event => {
      event.preventDefault();
      changeCase(priorityForm, "/equipo/prioridad", {remitente: item.remitente, prioridad: priority});
    });
    row.append(priorityForm);
    const followup = document.createElement("form");
    const day = document.createElement("input");
    day.type = "date";
    day.value = item.seguimiento || "";
    const followupLabel = document.createElement("label");
    followupLabel.append("Fecha de seguimiento ", day);
    followup.append(followupLabel, control("Guardar fecha"));
    followup.addEventListener("submit", event => {
      event.preventDefault();
      changeCase(followup, "/equipo/seguimiento", {remitente: item.remitente, fecha: day.value || null});
    });
    row.append(followup);
    const historyForm = document.createElement("form");
    const historyList = document.createElement("ol");
    const notesList = document.createElement("ul");
    const deliveries = document.createElement("p");
    const cart = document.createElement("p");
    historyForm.append(control("Ver conversación"));
    historyForm.addEventListener("submit", async event => {
      event.preventDefault();
      try {
        const {mensajes, notas, envios, carrito} = await api("/equipo/historial", {remitente: item.remitente});
        cart.textContent = carrito ? "Carrito del cliente: " + carrito : "";
        const states = {pending: "en cola", sending: "enviando", sent: "aceptado por Meta", delivered: "entregado", read: "leído",
          blocked: "bloqueado", failed: "fallido", uncertain: "incierto"};
        deliveries.textContent = envios.length
          ? "Últimos envíos de asesores: " + envios.map(state => states[state]).join(", ") : "";
        historyList.replaceChildren(...mensajes.map(message => {
          const entry = document.createElement("li");
          entry.textContent = message.autor + ": " + message.mensaje;
          return entry;
        }));
        if (!mensajes.length) historyList.append("Sin mensajes disponibles.");
        notesList.replaceChildren(...notas.map(note => {
          const entry = document.createElement("li");
          entry.textContent = note.autor + ": " + note.nota;
          return entry;
        }));
      } catch (error) {
        historyList.replaceChildren();
        notesList.replaceChildren();
        deliveries.textContent = "";
        cart.textContent = "";
        el("estado").textContent = error.message;
      }
    });
    const noteForm = document.createElement("form");
    const noteLabel = document.createElement("label");
    const noteField = document.createElement("textarea");
    noteField.required = true;
    noteField.maxLength = 500;
    noteLabel.append("Nota interna ", noteField);
    const saveNote = control("Guardar nota");
    noteForm.append(noteLabel, saveNote);
    noteForm.addEventListener("submit", async event => {
      event.preventDefault();
      saveNote.disabled = true;
      try {
        await api("/equipo/nota", {remitente: item.remitente, nota: noteField.value.trim()});
        noteField.value = "";
        historyForm.requestSubmit();
      } catch (error) {
        el("estado").textContent = error.message;
      } finally {
        saveNote.disabled = false;
      }
    });
    row.append(historyForm, historyList, cart, deliveries, noteForm, notesList);
    const release = document.createElement("form");
    release.append(control("Dejar sin asignar"));
    release.addEventListener("submit", event => {
      event.preventDefault();
      changeCase(release, "/equipo/liberar-caso", {remitente: item.remitente});
    });
    row.append(release);
    if (Object.hasOwn(postSale, item.motivo)) {
      const close = document.createElement("form");
      close.append(control("Cerrar caso de posventa"));
      close.addEventListener("submit", event => {
        event.preventDefault();
        changeCase(close, "/equipo/cerrar-posventa", {remitente: item.remitente});
      });
      row.append(close);
    }
    if (assistantReturnReasons.has(item.motivo) && !inbox.pausado) {
      const resume = document.createElement("form");
      resume.append(control("Devolver al asistente"));
      resume.addEventListener("submit", event => {
        event.preventDefault();
        changeCase(resume, "/equipo/devolver-asistente", {remitente: item.remitente});
      });
      row.append(resume);
    }
    if (item.canal !== "WhatsApp") {
      const reply = document.createElement("form");
      const label = document.createElement("label");
      const field = document.createElement("input");
      field.required = true;
      field.maxLength = 1000;
      label.append("Respuesta por " + item.canal + " ", field);
      reply.append(label, control("Responder"));
      let pending = null;
      reply.addEventListener("submit", async event => {
        event.preventDefault();
        const button = reply.querySelector("button");
        button.disabled = true;
        try {
          const message = field.value.trim();
          if (pending?.mensaje !== message) pending = {mensaje: message, id: crypto.randomUUID()};
          const result = await api("/equipo/responder", {remitente: item.remitente, ...pending});
          pending = null;
          field.value = "";
          if (result.encolado) el("estado").textContent = "Respuesta en cola de envío.";
          historyForm.requestSubmit();
        } catch (error) {
          el("estado").textContent = error.message;
        } finally {
          button.disabled = false;
        }
      });
      row.append(reply);
    }
  }
  if (form.children.length) row.append(form);
  return row;
}

async function changeCase(form, path, payload) {
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    const result = await api(path, payload);
    const message = result.cerrado ? "Caso de posventa cerrado."
      : result.asistente ? "El asistente atenderá los próximos mensajes de este chat."
      : result.liberado ? "Caso disponible para otro asesor."
      : result.prioridad ? "Prioridad actualizada a " + result.prioridad + "."
      : result.seguimiento_actualizado ? "Seguimiento actualizado."
      : "Responsable: " + result.asesor + ".";
    await refresh(message);
  } catch (error) {
    el("estado").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

const indicators = {
  ...postSale,
  interesado: "Interesados en finalizar",
  pedido_creado: "Pedidos creados",
  derivado: "Casos derivados",
  recordatorio_simulado: "Recordatorios simulados",
  recordatorio_encolado: "Recordatorios encolados",
  promocion_simulada: "Promociones simuladas"
};
const cop = new Intl.NumberFormat("es-CO", {style: "currency", currency: "COP", maximumFractionDigits: 0});

async function loadReport() {
  const requestedSession = sessionVersion;
  const day = el("fecha-reporte").value;
  try {
    const result = await api("/equipo/reporte" + (day ? "?fecha=" + encodeURIComponent(day) : ""));
    if (sessionVersion !== requestedSession) return;
    el("fecha-reporte").value = result.fecha;
    const pilot = result.piloto;
    let inventory = pilot.inventario_importado_en !== null
      ? (pilot.inventario_vigente ? "Inventario importado vigente" : "Inventario importado vencido")
      : (pilot.catalogo_disponible ? "Catálogo de prueba sin inventario importado" : "Catálogo pendiente");
    if (pilot.inventario_effi === "vigente") inventory = "Inventario de Effi actualizado";
    if (pilot.inventario_effi === "pendiente") inventory = "Effi sin existencias verificadas";
    const channels = pilot.envio_social_configurado.map(channel => channel === "instagram" ? "Instagram" : "Messenger");
    el("configuracion-piloto").textContent = [
      inventory, pilot.panel_ventas_configurado ? "Panel de ventas configurado" : "Panel de ventas pendiente",
      channels.length ? "Envío social configurado en " + channels.join(", ") : "Envío social pendiente",
    ].join(" · ");
    const queue = result.cola_actual;
    el("cola-mensajeria").textContent = "Cola actual · Entrantes: " + queue.entrantes_pendientes
      + " · Salientes: " + queue.salientes_pendientes + " · En envío: " + queue.en_envio
      + " · Inciertos: " + queue.envios_inciertos + " · Fallos: " + queue.fallos;
    el("filas-reporte").replaceChildren(...result.indicadores.map(item => {
      const row = document.createElement("tr");
      const values = [({web: "Web", instagram: "Instagram", facebook: "Facebook"})[item.canal] || "WhatsApp", item.sede || "—",
        indicators[item.indicador] || item.indicador, item.cantidad,
        item.indicador === "pedido_creado" ? cop.format(item.valor_pedidos_cop) : "—"];
      for (const value of values) {
        const cell = document.createElement("td");
        cell.textContent = value;
        row.append(cell);
      }
      return row;
    }));
    const refunds = result.devoluciones.map(item => ({
      ...item, tipo: "devolucion_mercancia", prendas_cop: -item.mercancia_cop
    }));
    el("filas-pagos").replaceChildren(...[...result.pagos, ...refunds].map(item => {
      const row = document.createElement("tr");
      const channel = ({panel: "Panel", whatsapp: "WhatsApp", instagram: "Instagram", facebook: "Facebook", web: "Web"})[item.canal];
      const label = ({compra_pagada: "Compra pagada", solo_flete_pagado: "Solo flete pagado",
        devolucion_mercancia: "Devolución de mercancía"})[item.tipo];
      const values = [channel, item.sede || "—", label, item.cantidad, cop.format(item.prendas_cop),
        item.flete_cop === undefined ? "—" : cop.format(item.flete_cop),
        item.recaudo_pendiente_cop === undefined ? "—" : cop.format(item.recaudo_pendiente_cop)];
      for (const value of values) {
        const cell = document.createElement("td");
        cell.textContent = value;
        row.append(cell);
      }
      return row;
    }));
    el("caja-verificada").textContent = result.pagos.length || refunds.length
      ? "Caja neta verificada del día: " + cop.format(result.caja_neta_cop) : "";
    el("estado-reporte").textContent = result.indicadores.length || result.pagos.length || refunds.length
      ? "" : "Sin actividad registrada para esta fecha.";
  } catch (error) {
    if (sessionVersion === requestedSession) {
      el("cola-mensajeria").textContent = "";
      el("configuracion-piloto").textContent = "";
      el("filas-reporte").replaceChildren();
      el("filas-pagos").replaceChildren();
      el("caja-verificada").textContent = "";
      el("estado-reporte").textContent = error.message;
    }
  }
}

async function loadComments() {
  const requestedSession = sessionVersion;
  try {
    const {comentarios} = await api("/equipo/comentarios");
    if (requestedSession !== sessionVersion) return;
    el("lista-comentarios").replaceChildren(...comentarios.map(item => {
      const row = document.createElement("li");
      const original = document.createElement("p");
      original.textContent = item.original;
      row.append(original);
      if (item.estado !== "pendiente") {
        row.append(item.estado + (item.revisado_por ? " por " + item.revisado_por : "") + " · " + item.borrador);
        return row;
      }
      const form = document.createElement("form");
      const label = document.createElement("label");
      const draft = document.createElement("textarea");
      draft.value = item.borrador;
      draft.required = true;
      draft.maxLength = 600;
      label.append("Borrador ", draft);
      const approve = control("Guardar como revisado");
      approve.value = "revisado";
      const discard = control("Descartar");
      discard.value = "descartado";
      form.append(label, approve, discard);
      form.addEventListener("submit", async event => {
        event.preventDefault();
        const state = event.submitter?.value;
        if (!state) return;
        approve.disabled = discard.disabled = true;
        try {
          await api("/equipo/comentarios/revisar", {
            comentario: item.comentario, estado: state, borrador: draft.value
          });
          await loadComments();
        } catch (error) {
          el("estado-comentarios").textContent = error.message;
        } finally {
          approve.disabled = discard.disabled = false;
        }
      });
      row.append(form);
      return row;
    }));
    el("estado-comentarios").textContent = comentarios.length ? "" : "Todavía no hay comentarios de prueba.";
  } catch (error) {
    if (requestedSession === sessionVersion) el("estado-comentarios").textContent = error.message;
  }
}

async function loadOutreach() {
  const requestedSession = sessionVersion;
  try {
    const summary = await api("/equipo/seguimiento-comercial");
    if (sessionVersion !== requestedSession) return;
    el("audiencia-comercial").textContent =
      "Permisos de promociones: " + summary.permisos_promociones
      + " · Audiencia disponible: " + summary.audiencia_disponible
      + " · Carritos listos para recordatorio: " + summary.carritos_por_recordar;
    el("campanas-recientes").replaceChildren(...summary.campanas_recientes.map(campaign => {
      const item = document.createElement("li");
      item.textContent = campaign.campana + " · " + campaign.simulados + " mensajes simulados";
      return item;
    }));
  } catch (error) {
    if (sessionVersion === requestedSession) el("estado-campana").textContent = error.message;
  }
}

function searchText(value) {
  return value.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase().replaceAll("_", " ");
}

function renderCases() {
  if (!inbox) return;
  const channel = el("filtro-canal").value;
  const assignment = el("filtro-asignacion").value;
  const highPriority = el("filtro-prioridad").checked;
  const due = el("filtro-seguimiento").checked;
  const words = searchText(el("buscar-caso").value.trim()).split(/\s+/);
  const visible = inbox.casos.filter(item => (!channel || item.canal === channel)
    && (!highPriority || item.prioridad === "alta")
    && (!due || item.seguimiento_pendiente)
    && (!assignment || (assignment === "mios" ? item.asesor === inbox.usuario : !item.asesor))
    && words.every(word => searchText([
      item.canal, item.canal === "WhatsApp" ? item.remitente : item.remitente.slice(-8),
      caseReasons[item.motivo] ?? item.motivo, item.asesor, item.pedido_panel, item.referencia_visual,
    ].join(" ")).includes(word)));
  el("casos").replaceChildren(...visible.map(item => caseRow(item, inbox.rol)));
  el("conteo-casos").textContent = visible.length + " de " + inbox.casos.length + " casos";
}

async function refresh(message = "", {restore = false} = {}) {
  const requestedSession = sessionVersion;
  try {
    const [result, workspace] = await Promise.all([api("/equipo/casos"), api("/equipo/crm")]);
    if (sessionVersion !== requestedSession) return;
    el("acceso").hidden = true;
    el("bandeja").hidden = false;
    el("usuario").textContent = result.usuario + " · " + result.rol;
    inbox = result;
    crm = workspace;
    el("pausa-asistente").hidden = result.rol !== "supervisor";
    el("pausa-asistente").textContent = result.pausado ? "Reanudar asistente" : "Pausar asistente";
    renderCases();
    el("reporte").hidden = result.rol !== "supervisor";
    el("seguimiento-comercial").hidden = result.rol !== "supervisor";
    if (result.rol === "supervisor") {
      loadReport();
      loadOutreach();
    }
    el("instagram").hidden = !result.instagram || result.rol !== "supervisor";
    if (!el("instagram").hidden) loadComments();
    document.querySelector('[data-nav="comentarios"]').hidden = el("instagram").hidden;
    document.querySelector('[data-nav="campanas"]').hidden = result.rol !== "supervisor";
    document.querySelector('[data-nav="reportes"]').hidden = result.rol !== "supervisor";
    renderWorkspace();
    const currentNav = navButtons.find(item => item.dataset.nav === activeView);
    navigate(currentNav?.hidden ? "resumen" : activeView);
    if (activeView === "conversaciones") loadConversation();
    el("error-acceso").textContent = "";
    el("estado").textContent = message;
  } catch (error) {
    if (requestedSession !== sessionVersion || (restore && error.status === 401)) return;
    el("estado").textContent = error.message;
    if (el("bandeja").hidden) el("error-acceso").textContent = error.message;
  }
}

document.querySelectorAll("[data-nav],[data-go]").forEach(button => {
  button.addEventListener("click", () => navigate(button.dataset.nav || button.dataset.go));
});
window.addEventListener("hashchange", () => {
  activeView = initialView();
  if (crm && inbox) navigate(activeView);
});
for (const filter of ["buscar-conversacion", "buscar-cliente"]) {
  el(filter).addEventListener("input", renderWorkspace);
}
el("buscar-pedido").addEventListener("input", renderOrders);
for (const filter of ["filtro-estado-pedido", "filtro-origen-pedido"]) {
  el(filter).addEventListener("change", renderOrders);
}
for (const filter of ["canal-chat", "atencion-chat", "etiqueta-chat"]) {
  el(filter).addEventListener("change", renderConversationList);
}
document.querySelectorAll("[data-folder]").forEach(button => {
  button.addEventListener("click", () => setChatFolder(button.dataset.folder));
});
for (const id of ["chat-fijar", "chat-archivar"]) {
  el(id).addEventListener("click", event => updateChatPreference(event.currentTarget.dataset.action, event.currentTarget));
}
el("chat-no-leido").addEventListener("click", event => updateChatPreference("no_leida", event.currentTarget));
el("buscar-en-hilo").addEventListener("input", () => drawMessages(threadMessages));
el("solo-destacados").addEventListener("click", event => {
  const button = event.currentTarget;
  button.setAttribute("aria-pressed", String(button.getAttribute("aria-pressed") !== "true"));
  drawMessages(threadMessages);
});
el("adjuntar-chat").addEventListener("click", () => el("archivo-chat").click());
el("archivo-chat").addEventListener("change", event => {
  const file = event.currentTarget.files[0];
  if (!file) return;
  if (file.size === 0 || file.size > attachmentLimit || !/\.(jpe?g|png|webp|pdf|mp4)$/i.test(file.name)) {
    event.currentTarget.value = "";
    el("chat-estado").textContent = "Elegí un archivo JPG, PNG, WebP, PDF o MP4 de hasta 5 MB.";
    return;
  }
  setAttachmentDraft(file);
  el("chat-estado").textContent = "";
});
el("quitar-adjunto").addEventListener("click", () => setAttachmentDraft());
el("notas-hilo-form").addEventListener("submit", async event => {
  event.preventDefault();
  const sender = selectedChat;
  const current = sessionVersion;
  const button = event.submitter;
  const field = el("notas-hilo-texto");
  const note = field.value.trim();
  if (!sender || !note || button.disabled) return;
  button.disabled = true;
  try {
    await api("/equipo/nota", {remitente: sender, nota: note});
    if (sender !== selectedChat || current !== sessionVersion) return;
    if (field.value.trim() === note) field.value = "";
    el("notas-hilo-estado").textContent = "Nota guardada.";
    await loadConversation();
  } catch (error) {
    if (sender === selectedChat && current === sessionVersion) el("notas-hilo-estado").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});
el("buscador-hilo").addEventListener("toggle", () => {
  if (el("buscador-hilo").open || !el("buscar-en-hilo").value) return;
  el("buscar-en-hilo").value = "";
  drawMessages(threadMessages);
});
el("chat-etiqueta-form").addEventListener("submit", event => {
  event.preventDefault();
  changeThreadLabel(el("chat-etiqueta-texto").value, "agregar", event.submitter);
});
const emojis = [
  ["😊", "Sonrisa"], ["😀", "Cara sonriente"], ["😄", "Cara alegre"], ["😂", "Risa"], ["😉", "Guiño"],
  ["😍", "Ojos de corazón"], ["🤩", "Estrellas"], ["😅", "Sonrisa nerviosa"], ["🤔", "Pensando"], ["🥰", "Cariño"],
  ["👍", "Me gusta"], ["🙌", "Celebración"], ["🙏", "Gracias"], ["👏", "Aplausos"], ["👋", "Saludo"],
  ["❤️", "Corazón rojo"], ["💙", "Corazón azul"], ["✨", "Brillo"], ["🎉", "Fiesta"], ["🎁", "Regalo"],
  ["🛍️", "Bolsas de compras"], ["👕", "Camiseta"], ["👖", "Pantalón"], ["📏", "Medidas"], ["📸", "Foto"],
  ["📦", "Paquete"], ["🚚", "Camión"], ["📍", "Ubicación"], ["💳", "Pago"], ["✅", "Confirmado"],
  ["⏳", "En espera"], ["📅", "Calendario"], ["🔗", "Enlace"], ["💬", "Mensaje"], ["ℹ️", "Información"]
];
el("chat-emojis").append(...emojis.map(([emoji, label]) => {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = emoji;
  button.title = label;
  button.setAttribute("aria-label", label);
  button.addEventListener("click", () => insertInComposer(emoji));
  return button;
}));
el("abrir-emojis").addEventListener("click", () => showEmojis(el("chat-emojis").hidden));
el("abrir-rapidas").addEventListener("click", openQuickReplies);
el("chat-texto").addEventListener("keydown", event => {
  if (event.key === "/" && !event.currentTarget.value && !event.isComposing) {
    event.preventDefault();
    openQuickReplies();
  }
});
el("cerrar-rapidas").addEventListener("click", () => el("dialogo-rapidas").close());
el("buscar-rapidas").addEventListener("input", renderQuickReplies);
el("nueva-rapida").addEventListener("click", () => {
  editQuickReply();
  el("atajo-rapida").focus();
});
el("editor-rapidas").addEventListener("submit", event => {
  event.preventDefault();
  saveQuickReply(el("mensaje-rapida").value, event.submitter);
});
el("borrar-rapida").addEventListener("click", event => saveQuickReply(null, event.currentTarget));
el("chat-volver").addEventListener("click", () => {
  clearConversation();
  renderConversationList();
  el("buscar-conversacion").focus();
});
el("chat-control").addEventListener("click", async event => {
  if (chatAction || !selectedChat) return;
  const sender = selectedChat;
  const current = sessionVersion;
  const [, path] = threadAction(conversations().get(sender));
  if (!path) return;
  const button = event.currentTarget;
  chatAction = button.disabled = true;
  try {
    const result = await api(path, {remitente: sender});
    if (sessionVersion !== current) return;
    await updateConversations();
    if (selectedChat !== sender) return;
    el("chat-estado").textContent = result.asistente ? "El asistente atenderá los próximos mensajes."
      : "La conversación está a tu cargo.";
    if (!result.asistente) el("chat-texto").focus();
  } catch (error) {
    if (sessionVersion === current && selectedChat === sender) el("chat-estado").textContent = error.message;
  } finally {
    chatAction = button.disabled = false;
  }
});
el("chat-respuesta").addEventListener("submit", async event => {
  event.preventDefault();
  if (chatAction || windowClosed || !selectedChat) return;
  const sender = selectedChat;
  const current = sessionVersion;
  const text = el("chat-texto");
  const message = text.value.trim();
  const citar = quoteDraft?.id;
  const file = attachmentDraft;
  if (!message && !file) return;
  if (pendingReply?.mensaje !== message || pendingReply?.citar !== citar || pendingReply?.file !== file) {
    pendingReply = {mensaje: message, citar, file, id: crypto.randomUUID()};
  }
  const request = pendingReply;
  chatAction = el("chat-enviar").disabled = true;
  try {
    if (file && !request.adjunto) request.adjunto = await readAttachment(file);
    if (sessionVersion !== current || selectedChat !== sender) return;
    const result = await api("/equipo/responder", {remitente: sender, mensaje: message, citar, id: request.id,
      adjunto: request.adjunto});
    if (sessionVersion !== current || selectedChat !== sender) return;
    pendingReply = null;
    if (text.value.trim() === message) text.value = "";
    if (quoteDraft?.id === citar) setQuoteDraft();
    if (attachmentDraft === file) setAttachmentDraft();
    showEmojis(false);
    el("chat-estado").textContent = result.encolado ? "Respuesta en cola de envío."
      : channel(sender) === "Chat web" ? "Respuesta enviada al chat web." : "Respuesta registrada en la simulación.";
    await loadConversation();
    text.focus();
  } catch (error) {
    if (sessionVersion === current && selectedChat === sender) el("chat-estado").textContent = error.message;
  } finally {
    chatAction = false;
    el("chat-enviar").disabled = windowClosed;
  }
});
el("quitar-cita").addEventListener("click", () => setQuoteDraft());
el("cerrar-reenvio").addEventListener("click", () => el("dialogo-reenvio").close());
el("dialogo-reenvio").addEventListener("close", () => {
  if (!el("dialogo-reenvio").open) forwardDraft = null;
});
el("destino-reenvio").addEventListener("change", updateForwardControls);
el("tomar-destino").addEventListener("click", async event => {
  const button = event.currentTarget;
  const sender = el("destino-reenvio").value;
  const draft = forwardDraft;
  if (!draft || !button.dataset.path) return;
  button.disabled = el("destino-reenvio").disabled = true;
  try {
    await api(button.dataset.path, {remitente: sender});
    if (forwardDraft !== draft) return;
    await updateConversations();
    updateForwardControls();
  } catch (error) {
    if (forwardDraft === draft) el("estado-reenvio").textContent = error.message;
  } finally {
    button.disabled = el("destino-reenvio").disabled = false;
  }
});
el("form-reenvio").addEventListener("submit", async event => {
  event.preventDefault();
  const draft = forwardDraft;
  const sender = el("destino-reenvio").value;
  if (!draft || !sender || el("enviar-reenvio").disabled) return;
  el("enviar-reenvio").disabled = el("destino-reenvio").disabled = true;
  let accepted = false;
  try {
    const result = await api("/equipo/responder", {remitente: sender, id: draft.id,
      reenviar: {remitente: draft.origin, id: draft.message}});
    if (forwardDraft !== draft) return;
    accepted = true;
    el("dialogo-reenvio").close();
    await openConversation(sender);
    el("chat-estado").textContent = result.encolado ? "Reenvío en cola de envío."
      : channel(sender) === "Chat web" ? "Mensaje reenviado." : "Reenvío registrado en la simulación.";
  } catch (error) {
    if (forwardDraft === draft) el("estado-reenvio").textContent = error.message;
  } finally {
    el("destino-reenvio").disabled = false;
    if (!accepted && forwardDraft === draft) el("enviar-reenvio").disabled = false;
  }
});
setInterval(async () => {
  if (!inbox || !crm || activeView !== "conversaciones" || document.hidden || chatPolling || chatAction) return;
  chatPolling = true;
  try {
    await updateConversations();
  } catch (error) {
    if (inbox && activeView === "conversaciones") el("estado").textContent = error.message;
  } finally {
    chatPolling = false;
  }
}, 8000);
el("cerrar-ficha").addEventListener("click", () => el("ficha-cliente").close());
el("ficha-cliente").addEventListener("close", () => { selectedContact = null; });
el("chat-ficha-cliente").addEventListener("click", () => {
  const item = conversations().get(selectedChat);
  if (item) openContact(item);
});
el("cerrar-pedido").addEventListener("click", () => el("ficha-pedido").close());
el("ficha-pedido").addEventListener("close", () => { selectedOrder = null; });
el("chat-pedido").addEventListener("click", () => {
  const sender = selectedOrder?.sender;
  if (!sender) return;
  el("ficha-pedido").close();
  el("ficha-cliente").close();
  openConversation(sender);
});
el("form-ficha").addEventListener("submit", async event => {
  event.preventDefault();
  const item = selectedContact;
  if (!item) return;
  const current = sessionVersion;
  const payload = {remitente: item.remitente, nombre: el("nombre-ficha").value, etiqueta: el("etiqueta-ficha").value};
  const button = event.submitter;
  button.disabled = true;
  try {
    await api("/equipo/crm/ficha", payload);
    if (current !== sessionVersion || item !== selectedContact) return;
    el("detalle-nombre").textContent = payload.nombre.trim();
    el("estado-ficha").textContent = "Ficha guardada.";
    await refresh();
  } catch (error) {
    if (current === sessionVersion && item === selectedContact) el("estado-ficha").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

el("acceso").addEventListener("submit", async event => {
  event.preventDefault();
  const button = event.submitter;
  if (button.disabled) return;
  button.disabled = true;
  sessionVersion++;
  try {
    const {pestana} = await api("/equipo/sesion", {}, {accessCode: el("credencial").value});
    rememberTabSession(pestana);
    event.target.reset();
    await refresh();
  } catch (error) {
    el("error-acceso").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});
el("actualizar").addEventListener("click", () => refresh());
el("pausa-asistente").addEventListener("click", async event => {
  if (!inbox) return;
  const button = event.currentTarget;
  const requestedSession = sessionVersion;
  button.disabled = true;
  try {
    const result = await api("/equipo/pausa", {pausado: !inbox.pausado});
    if (sessionVersion === requestedSession) {
      await refresh(result.pausado ? "Asistente pausado." : "Asistente reanudado.");
    }
  } catch (error) {
    if (sessionVersion === requestedSession) el("estado").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});
el("filtro-canal").addEventListener("change", renderCases);
el("filtro-asignacion").addEventListener("change", renderCases);
el("filtro-prioridad").addEventListener("change", renderCases);
el("filtro-seguimiento").addEventListener("change", renderCases);
el("buscar-caso").addEventListener("input", renderCases);
el("salir").addEventListener("click", async event => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    await api("/equipo/salir", {});
    signOut();
    el("estado").textContent = "";
    el("error-acceso").textContent = "";
  } catch (error) {
    el("estado").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

el("filtro-reporte").addEventListener("submit", event => {
  event.preventDefault();
  loadReport();
});

el("descargar-reporte").addEventListener("click", async event => {
  const button = event.currentTarget;
  const requestedSession = sessionVersion;
  const day = el("fecha-reporte").value;
  const query = new URLSearchParams({formato: "csv"});
  if (day) query.set("fecha", day);
  button.disabled = true;
  try {
    const file = await api("/equipo/reporte?" + query, undefined, {download: true});
    if (sessionVersion !== requestedSession) return;
    downloadFile(file, "momentum-actividad" + (day ? "-" + day : "") + ".csv");
  } catch (error) {
    if (sessionVersion === requestedSession) el("estado-reporte").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

el("campana").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector("button");
  const payload = Object.fromEntries(new FormData(form));
  const requestedSession = sessionVersion;
  button.disabled = true;
  try {
    const result = await api("/equipo/simular-campana", payload);
    if (sessionVersion !== requestedSession) return;
    el("estado-campana").textContent = "Mensajes simulados: " + result.simulados + ".";
    loadOutreach();
    loadReport();
  } catch (error) {
    if (sessionVersion === requestedSession) el("estado-campana").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

refresh("", {restore: true}).finally(() => {
  el("restaurando-sesion").hidden = true;
  el("acceso").hidden = Boolean(inbox);
});
