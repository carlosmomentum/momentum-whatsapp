"""Read-only Shopify Admin GraphQL catalog connector."""
import json
import re
from decimal import Decimal, InvalidOperation
from time import time
from urllib.error import URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request

from .conversation import normalize

QUERY = """
query MomentumVariants($cursor: String) {
  shop { currencyCode }
  productVariants(first: 100, after: $cursor) {
    nodes {
      id sku price selectedOptions { name value }
      image { url }
      product { id status title productType onlineStoreUrl featuredImage { url } }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""


def _gid(value, kind):
    match = re.fullmatch(r"gid://shopify/" + kind + r"/([0-9]+)", value or "")
    if not match:
        raise ValueError("Identificador de Shopify inválido")
    return match[1]


def _store_link(url, host, variant):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != host or parsed.username is not None
            or parsed.port not in {None, 443} or "/products/" not in parsed.path):
        raise ValueError("Enlace de Shopify fuera de la tienda configurada")
    query = [(key, value) for key, value in parse_qsl(parsed.query) if key != "variant"]
    return parsed._replace(query=urlencode([*query, ("variant", variant)]), fragment="").geturl()


def _options(node):
    values = {normalize(option["name"]): normalize(option["value"]) for option in node["selectedOptions"]}
    color = values.get("color") or values.get("colour")
    size = values.get("talla") or values.get("size")
    if not color or not size:
        raise ValueError("Una variante publicada no tiene color y talla")
    return color, size


class ShopifyCatalog:
    def __init__(self, shop, api_version, token, storefront, opener):
        if (not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.myshopify\.com", shop)
                or not re.fullmatch(r"20[0-9]{2}-(?:01|04|07|10)", api_version)
                or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z]{2,}", storefront) or not token):
            raise ValueError("Configuración de Shopify incompleta")
        self.endpoint = f"https://{shop}/admin/api/{api_version}/graphql.json"
        self.token = token
        self.storefront = storefront
        self.opener = opener

    def snapshot(self):
        captured = int(time())
        cursor = None
        seen_cursors = set()
        items = []
        for _ in range(200):
            request = Request(self.endpoint, data=json.dumps({"query": QUERY, "variables": {"cursor": cursor}}).encode(),
                              headers={"Content-Type": "application/json", "X-Shopify-Access-Token": self.token})
            try:
                with self.opener.open(request, timeout=10) as response:
                    raw = response.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise ValueError("Página de Shopify demasiado grande")
                payload = json.loads(raw)
                if payload.get("errors"):
                    raise ValueError("Shopify devolvió errores en la consulta")
                data = payload["data"]
                if data["shop"]["currencyCode"] != "COP":
                    raise ValueError("La tienda debe proporcionar sus precios en COP")
                page = data["productVariants"]
                items.extend(self._variant(node) for node in page["nodes"]
                             if node["product"]["status"] == "ACTIVE" and node["product"]["onlineStoreUrl"])
                info = page["pageInfo"]
                if not info["hasNextPage"]:
                    return {"capturado_en": captured, "variantes": items}
                cursor = info["endCursor"]
                if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                    raise ValueError("Paginación de Shopify inválida")
                seen_cursors.add(cursor)
            except (KeyError, TypeError, AttributeError, URLError, OSError, InvalidOperation) as error:
                raise ValueError("No se pudo completar la exportación de Shopify") from error
        raise ValueError("La exportación de Shopify supera el límite de páginas de prueba")

    def _variant(self, node):
        product = node["product"]
        color, size = _options(node)
        price = Decimal(node["price"])
        if not price.is_finite() or price != price.to_integral_value() or not 0 < price <= 999999999:
            raise ValueError("Precio de Shopify en COP inválido")
        variant = _gid(node["id"], "ProductVariant")
        image = node.get("image") or product.get("featuredImage") or {}
        return {"sku": node["sku"], "referencia": "SHOP-" + _gid(product["id"], "Product"),
                "nombre": product["title"], "categoria": normalize(product["productType"] or "prenda"),
                "color": color, "talla": size, "detal_cop": int(price),
                "enlace": _store_link(product["onlineStoreUrl"], self.storefront, variant),
                "foto": image.get("url")}
