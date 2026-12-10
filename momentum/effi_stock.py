"""Read complete, normalized catalogue and stock snapshots from the Effi integration."""
import json
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from time import monotonic, time
from urllib.parse import urlencode, urlsplit
from urllib.request import Request

from .catalog import LOCATIONS, STALE_MESSAGE
from .catalog_sync import CODE, MAX_SNAPSHOT_BYTES, import_inventory, import_snapshots, read_snapshot
from .conversation import normalize

ARTICLE_URL = "https://effi.com.co/api/articulo"
COTIZADOR_PATH = "/api/integrations/momentum/inventory"
PAGE_SIZE = 100
MAX_PAGES = 100


def _read_json(opener, url, token, *, timeout=4):
    request = Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    with opener.open(request, timeout=timeout) as response:
        raw = response.read(MAX_SNAPSHOT_BYTES + 1)
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise ValueError("Respuesta de inventario demasiado grande")
    return json.loads(raw)


def _valid_token(token):
    return len(token) >= 20 and token.isascii() and token.isprintable() and not any(c.isspace() for c in token)


def _number(value):
    if not (type(value) is int or isinstance(value, str) and value.isascii() and value.isdecimal()):
        raise ValueError("Número de paginación inválido en Effi")
    return int(value)


class EffiStockFeed:
    def __init__(self, url, token, opener):
        target = urlsplit(url)
        if (target.scheme != "https" or not target.hostname or target.username is not None
                or target.query or target.fragment or target.path in {"", "/"}
                or not _valid_token(token)):
            raise ValueError("Configuración incompleta del inventario de Effi")
        self.url = url
        self.token = token
        self.opener = opener

    def refresh(self, store, tenant):
        data = _read_json(self.opener, self.url, self.token)
        if not isinstance(data, dict) or not isinstance(data.get("catalogo"), dict) or not data["catalogo"].get("variantes"):
            raise ValueError("Falta el catálogo completo en la respuesta de inventario")
        with store.transaction() as db:
            return import_snapshots(db, tenant, data["catalogo"], data.get("inventario"))


class EffiArticleInventory:
    def __init__(self, token, opener, *, principal="Principal", la_14="La 14", catalog_path=None, cotizador=None):
        self.branches = {normalize(principal): "principal", normalize(la_14): "la 14"}
        if (not _valid_token(token) or len(token) < 32 or (cotizador is None and len(token) > 40)
                or "" in self.branches or len(self.branches) != 2):
            raise ValueError("Configuración incompleta para consultar artículos de Effi")
        self.url = ARTICLE_URL
        self.via_cotizador = cotizador is not None
        if self.via_cotizador:
            target = urlsplit(cotizador)
            if (target.scheme != "https" or not target.hostname or target.username is not None
                    or target.path not in {"", "/"} or target.query or target.fragment):
                raise ValueError("El cotizador debe configurarse con su origen HTTPS")
            self.url = cotizador.rstrip("/") + COTIZADOR_PATH
        self.token = token
        self.opener = opener
        self.catalog_path = catalog_path

    def articles(self, *, reference=None, article_id=None):
        deadline = monotonic() + 25
        seen_ids = set()
        expected = None
        for page in range(1, MAX_PAGES + 1):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ValueError("La consulta de artículos de Effi no terminó a tiempo")
            parameters = {"pagina": page, "por_pagina": PAGE_SIZE}
            if reference is not None:
                parameters["referencia"] = reference
            if article_id is not None:
                parameters["id"] = article_id
            query = urlencode(parameters)
            payload = _read_json(self.opener, self.url + "?" + query, self.token, timeout=min(5, remaining))
            if not isinstance(payload, dict) or payload.get("ok") is not True:
                raise ValueError("Effi no confirmó la consulta de artículos")
            pagination, rows = payload.get("paginacion"), payload.get("data")
            if not isinstance(pagination, dict) or not isinstance(rows, list):
                raise ValueError("Página de artículos de Effi incompleta")
            total, pages = (_number(pagination.get(field)) for field in ("total", "total_paginas"))
            if (reference is not None or article_id is not None) and page == 1 and total == 0 and pages in {0, 1} and not rows:
                return
            if expected is None:
                expected = (total, pages)
            if ((total, pages) != expected or total < 1 or not 1 <= pages <= MAX_PAGES
                    or pages != (total + PAGE_SIZE - 1) // PAGE_SIZE
                    or _number(pagination.get("pagina")) != page or _number(pagination.get("por_pagina")) != PAGE_SIZE
                    or len(rows) != min(PAGE_SIZE, total - (page - 1) * PAGE_SIZE)):
                raise ValueError("El catálogo de Effi cambió durante la consulta o excede el límite")
            for row in rows:
                identifier = _number(row.get("id") if isinstance(row, dict) else None)
                if identifier in seen_ids:
                    raise ValueError("Una página de Effi repitió un artículo")
                seen_ids.add(identifier)
                yield row
            if page == pages:
                return

    def _stock(self, item):
        can_read_stock = (item.get("stock_verified") is True if self.via_cotizador
                          else item.get("stock_empresa") is not None)
        if not can_read_stock:
            raise ValueError("Falta el permiso de stock disponible en Effi")
        totals = dict.fromkeys(self.branches.values(), Decimal(0))
        seen_warehouses = set()
        for warehouse in item["lista_stock_bodegas"]:
            branch = warehouse.get("nombre_sucursal")
            location = self.branches.get(normalize(branch)) if isinstance(branch, str) else None
            if location is None:
                continue
            key = (location, _number(warehouse.get("bodega")))
            if key in seen_warehouses:
                raise ValueError("Effi devolvió una bodega duplicada")
            seen_warehouses.add(key)
            try:
                quantity = Decimal(str(warehouse.get("stock")))
            except InvalidOperation as error:
                raise ValueError("Existencias de Effi inválidas") from error
            if not quantity.is_finite() or abs(quantity) > 999999999:
                raise ValueError("Existencias de Effi inválidas")
            totals[location] += quantity
        return {location: max(0, int(quantity)) for location, quantity in totals.items()}

    def lookup_reply(self, code, *, by_id=False):
        if not CODE.fullmatch(code) or (by_id and not code.isdecimal()):
            return STALE_MESSAGE
        label = f"el artículo {code}" if by_id else f"el SKU {code.upper()}"
        try:
            if by_id:
                matches = [item for item in self.articles(article_id=code) if str(item["id"]) == code]
            else:
                matches = [item for item in self.articles(reference=code)
                           if str(item.get("referencia") or "").strip().casefold() == code.casefold()]
            if not matches:
                return f"No encontré {label} en Effi para las sedes consultadas."
            if len(matches) != 1:
                return STALE_MESSAGE
            stock = self._stock(matches[0])
        except (OSError, ValueError, KeyError, TypeError, AttributeError, HTTPException):
            return STALE_MESSAGE
        summary = " · ".join(f"{LOCATIONS[location]}: {quantity}" for location, quantity in stock.items())
        return f"Existencias en Effi para {label}: {summary}. El equipo puede ayudarte a apartar la prenda."

    def inventory(self, skus, captured):
        matched = set()
        observed_branches = set()
        stock = []
        for item in self.articles():
            reference = item.get("referencia")
            sku = reference.strip() if isinstance(reference, str) else None
            warehouses = item.get("lista_stock_bodegas")
            if not isinstance(warehouses, list) or not all(isinstance(row, dict) for row in warehouses):
                raise ValueError("Effi no devolvió las existencias por bodega")
            for warehouse in warehouses:
                branch = warehouse.get("nombre_sucursal")
                if isinstance(branch, str) and normalize(branch) in self.branches:
                    observed_branches.add(self.branches[normalize(branch)])
            if sku not in skus:
                continue
            if sku in matched:
                raise ValueError("Referencia duplicada en Effi")
            matched.add(sku)
            stock.extend({"sku": sku, "sede": location, "cantidad": quantity}
                         for location, quantity in self._stock(item).items())
        if not matched or observed_branches != set(self.branches.values()):
            raise ValueError("Verifica el cruce de SKU y los nombres de las dos sucursales en Effi")
        return {"capturado_en": captured, "existencias": stock}

    def refresh(self, store, tenant):
        captured = int(time())
        catalog = read_snapshot(self.catalog_path) if self.catalog_path else None
        if self.catalog_path:
            variants = catalog.get("variantes") if isinstance(catalog, dict) else None
            if not isinstance(variants, list) or not all(isinstance(row, dict) and isinstance(row.get("sku"), str)
                                                           for row in variants):
                raise ValueError("Catálogo de variantes inválido para Effi")
            skus = {row["sku"] for row in variants}
        else:
            with store.transaction() as db:
                if not db.execute("SELECT 1 FROM catalog_sources WHERE tenant=?", (tenant,)).fetchone():
                    raise ValueError("Falta el catálogo de variantes para cruzar referencias de Effi")
                skus = {row["sku"] for row in db.execute("SELECT sku FROM catalog_variants WHERE tenant=?", (tenant,))}
        if not skus:
            raise ValueError("El catálogo requiere SKU de variantes para consultar Effi")
        inventory = self.inventory(skus, captured)
        with store.transaction() as db:
            if catalog is not None:
                return import_snapshots(db, tenant, catalog, inventory)
            return import_inventory(db, tenant, inventory)
