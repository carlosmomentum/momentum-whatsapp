const token = location.hash.slice(1);
if (token) {
  history.replaceState(null, "", location.pathname);
}
const button = document.querySelector("#confirmar");
const accessForm = document.querySelector("#acceso");
const detailsForm = document.querySelector("#datos");
const protectedOrder = token.startsWith("f.");
let code = "";
const status = document.querySelector("#estado");

async function check(action) {
  const buttons = document.querySelectorAll("button");
  buttons.forEach(control => { control.disabled = true; });
  try {
    const response = await fetch("/bolsa/" + action, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        acceso: token,
        ...(protectedOrder && {codigo: code}),
        ...(protectedOrder && action === "confirmar" && Object.fromEntries(new FormData(detailsForm)))
      })
    });
    if (response.status === 404) {
      status.textContent = protectedOrder
        ? "Revisá el código y el enlace. Si vencieron, pedí uno nuevo en el chat."
        : "Este enlace no está disponible. Pedí ayuda en el chat de Momentum.";
      accessForm.hidden = !protectedOrder;
      detailsForm.hidden = true;
      button.hidden = true;
      document.querySelector("#bolsa").hidden = true;
      return;
    }
    if (response.status === 400 && protectedOrder) {
      status.textContent = "Revisá los datos de entrega.";
      return;
    }
    if (!response.ok) throw new Error();
    const order = await response.json();
    document.querySelector("#referencia").textContent = order.bolsa;
    document.querySelector("#prendas").textContent = order.prendas;
    document.querySelector("#total").textContent = new Intl.NumberFormat("es-CO", {
      style: "currency", currency: "COP", maximumFractionDigits: 0
    }).format(order.cop);
    document.querySelector("#bolsa").hidden = false;
    status.textContent = order.confirmada ? "Tu bolsa quedó confirmada." : "Revisá las prendas antes de confirmar.";
    accessForm.hidden = true;
    detailsForm.hidden = !protectedOrder || order.confirmada;
    button.hidden = protectedOrder || order.confirmada;
  } catch {
    status.textContent = "No pudimos consultar la bolsa. Volvé a abrir el enlace desde el chat.";
  } finally {
    buttons.forEach(control => { control.disabled = false; });
  }
}
button.addEventListener("click", () => check("confirmar"));
accessForm.addEventListener("submit", event => {
  event.preventDefault();
  code = accessForm.elements.codigo.value;
  check("ver");
});
detailsForm.addEventListener("submit", event => {
  event.preventDefault();
  check("confirmar");
});
if (protectedOrder) {
  status.textContent = "Ingresá el código que recibiste junto con este enlace.";
  accessForm.hidden = false;
} else {
  check("ver");
}
