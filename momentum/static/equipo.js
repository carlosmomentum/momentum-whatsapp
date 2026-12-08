const el = (id) => document.getElementById(id);
let credential = "";

async function api(path, payload) {
  const headers = {Authorization: "Bearer " + credential};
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
      403: "Tu cuenta no tiene permiso para transferir este caso.",
      409: "El caso ya cambió de responsable o la cuenta de destino no está disponible."
    };
    if (response.status === 401) signOut();
    throw new Error(messages[response.status] || "No se pudo completar la operación.");
  }
  return response.json();
}

function signOut() {
  credential = "";
  el("casos").replaceChildren();
  el("bandeja").hidden = true;
  el("acceso").hidden = false;
}

function control(label) {
  const button = document.createElement("button");
  button.type = "submit";
  button.textContent = label;
  return button;
}

function caseRow(item, role) {
  const row = document.createElement("li");
  const reason = item.motivo ? item.motivo.replaceAll("_", " ") : "atención humana";
  row.textContent = item.remitente + " · " + reason + " · " + (item.asesor || "Sin asignar");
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
  if (form.children.length) row.append(form);
  return row;
}

async function changeCase(form, path, payload) {
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    const result = await api(path, payload);
    await refresh("Responsable: " + result.asesor + ".");
  } catch (error) {
    el("estado").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

async function refresh(message = "") {
  try {
    const requestedCredential = credential;
    const result = await api("/equipo/casos");
    if (credential !== requestedCredential) return;
    el("acceso").hidden = true;
    el("bandeja").hidden = false;
    el("usuario").textContent = result.usuario + " · " + result.rol;
    el("casos").replaceChildren(...result.casos.map((item) => caseRow(item, result.rol)));
    el("estado").textContent = message || (result.casos.length ? "" : "No hay casos disponibles.");
  } catch (error) {
    el("estado").textContent = error.message;
  }
}

el("acceso").addEventListener("submit", (event) => {
  event.preventDefault();
  credential = el("credencial").value;
  event.target.reset();
  refresh();
});
el("actualizar").addEventListener("click", () => refresh());
el("salir").addEventListener("click", () => {
  signOut();
  el("estado").textContent = "";
});
