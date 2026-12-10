"""Consulta de pedidos existentes en el panel de prueba."""
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

LOOKUP_PATH = "/api/integrations/momentum/whatsapp-order"
SALE_PATH = "/api/integrations/momentum/whatsapp-sale-test"


class SaleTemporarilyUnavailable(Exception):
    """The same checkout can be retried after a transport error."""


class PanelOrders:
    def __init__(self, origin, secret, opener, sale_secret=""):
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment or len(secret) < 32):
            raise ValueError("Configuración incompleta del panel de prueba")
        self.origin = origin.rstrip("/")
        self.secret = secret
        self.opener = opener
        if sale_secret and len(sale_secret) < 32:
            raise ValueError("Configuración incompleta de ventas de prueba")
        self.sale_secret = sale_secret

    def lookup(self, data, path=LOOKUP_PATH, secret=None, *, limit=8192, retry_sale=False):
        request = Request(self.origin + path,
                          data=json.dumps(data).encode(),
                          headers={"Authorization": "Bearer " + (secret or self.secret),
                                   "Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=3) as response:
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    return {}
                result = json.loads(raw)
        except HTTPError as error:
            if retry_sale and (error.code == 429 or 500 <= error.code < 600):
                raise SaleTemporarilyUnavailable from error
            return {}
        except (URLError, OSError) as error:
            if retry_sale:
                raise SaleTemporarilyUnavailable from error
            return {}
        except ValueError:
            return {}
        return result if isinstance(result, dict) else {}

    def candidate(self, name):
        result = self.lookup({"nombre": name})
        candidate = result.get("candidato")
        if result.get("resultado") == "revisar_con_equipo" and type(candidate) is int and candidate > 0:
            return candidate
        return None

    def status(self, sender):
        if re.fullmatch(r"(?:ig|fb|web):[a-f0-9]{64}", sender) and self.sale_secret:
            result = self.lookup({"canal_cliente": sender, "consulta": "estado"}, SALE_PATH, self.sale_secret)
        elif re.fullmatch(r"573[0-9]{9}", sender):
            result = self.lookup({"whatsapp": sender, "consulta": "estado"})
        else:
            return ""
        if result.get("resultado") != "estado":
            return ""
        messages = {
            "confirmacion_pendiente": "Tu pedido está pendiente de confirmación.",
            "pago_pendiente": "Tu pedido está confirmado y el pago sigue pendiente de registro.",
            "preparacion": "Tu pedido está en preparación.",
            "despachado": "Tu pedido ya fue despachado.",
            "en_ruta": "Tu pedido está en ruta.",
            "en_reparto": "Tu pedido salió a reparto.",
            "entregado": "Effi registró tu pedido como entregado.",
        }
        state = result.get("estado")
        return messages.get(state, "") if isinstance(state, str) else ""

    def invitation(self, sender, *, expected_order=None):
        if not re.fullmatch(r"573[0-9]{9}", sender):
            return None
        result = self.lookup({"whatsapp": sender})
        if result.get("resultado") == "pedir_nombre":
            return None
        if (result.get("resultado") != "encontrado"
                or (expected_order is not None and result.get("pedido") != expected_order)):
            return ""
        link = result.get("enlace")
        code = result.get("codigo")
        if (link != "/confirmar" or not isinstance(code, str)
                or not re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{4}(?:-[0-9A-HJKMNP-TV-Z]{4}){2}", code)):
            return ""
        return f"Revisá tu pedido del LIVE y completá tus datos acá: {self.origin}{link}\nCódigo: {code}"

    def create_sale(self, sale):
        confirmation, _ = self.create_sale_record(sale)
        return confirmation

    def create_sale_record(self, sale):
        if not self.sale_secret:
            return "", None
        result = self.lookup(sale, SALE_PATH, self.sale_secret, retry_sale=True)
        confirmation = self.sale_confirmation(result)
        order = result.get("pedido")
        if not confirmation:
            return "", None
        return "Tu pedido quedó creado. " + confirmation, order if type(order) is int and order > 0 else None

    def recover_confirmation(self, sender):
        if not self.sale_secret:
            return None, ""
        identity = "canal_cliente" if sender.startswith(("ig:", "fb:", "web:")) else "whatsapp"
        result = self.lookup({identity: sender, "consulta": "confirmacion"}, SALE_PATH, self.sale_secret)
        return result.get("resultado"), self.sale_confirmation(result)

    def sale_confirmation(self, result):
        code = result.get("codigo")
        if (result.get("resultado") != "encontrado" or result.get("enlace") != "/confirmar"
                or not isinstance(code, str)
                or not re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{4}(?:-[0-9A-HJKMNP-TV-Z]{4}){2}", code)):
            return ""
        return f"Completá tus datos acá: {self.origin}/confirmar\nCódigo: {code}"


    def verified_payments(self, day, secret):
        if len(secret) < 32:
            raise ValueError("Falta la credencial separada de reportes del panel")
        result = self.lookup({"fecha": day}, "/api/integrations/momentum/payment-report-test", secret, limit=262144)
        if result.get("fecha") != day or not isinstance(result.get("pagos"), list):
            raise ValueError("El panel no devolvió un reporte válido")
        return result["pagos"]
