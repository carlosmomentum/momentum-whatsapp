const token = location.hash.slice(1);
if (token) {
  history.replaceState(null, "", location.pathname);
}
const button = document.querySelector("#confirmar");
const status = document.querySelector("#estado");

async function check(action) {
  button.disabled = true;
  try {
    const response = await fetch("/bolsa/" + action, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({acceso: token})
    });
    if (response.status === 404) {
      status.textContent = "Este enlace no está disponible. Pedí ayuda en el chat de Momentum.";
      button.hidden = true;
      document.querySelector("#bolsa").hidden = true;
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
    button.hidden = order.confirmada;
  } catch {
    status.textContent = "No pudimos consultar la bolsa. Volvé a abrir el enlace desde el chat.";
  } finally {
    button.disabled = false;
  }
}
button.addEventListener("click", () => check("confirmar"));
check("ver");
