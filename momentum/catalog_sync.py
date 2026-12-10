"""Import the normalized Shopify/Effi test contract into the catalog."""
import csv
import io
import json
import re
from pathlib import Path
from time import time
from urllib.parse import urlsplit

from .catalog import LOCATIONS, update_stock
from .media import MEDIA_ID

CODE = re.compile(r"[A-Za-z0-9_-]{1,80}")
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024


def read_snapshot(path):
    with Path(path).open("rb") as stream:
        payload = stream.read(MAX_SNAPSHOT_BYTES + 1)
    if len(payload) > MAX_SNAPSHOT_BYTES:
        raise ValueError("La exportación de prueba es demasiado grande")
    return json.loads(payload)


def read_inventory(path):
    """Normalized Effi export in JSON or CSV form; reject partial mixed-date exports."""
    if Path(path).suffix.lower() != ".csv":
        return read_snapshot(path)
    with Path(path).open("rb") as stream:
        data = stream.read(MAX_SNAPSHOT_BYTES + 1)
    if len(data) > MAX_SNAPSHOT_BYTES:
        raise ValueError("La exportación de inventario es demasiado grande")
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")), strict=True)
    required = {"capturado_en", "sku", "sede", "cantidad"}
    if len(reader.fieldnames or []) != len(required) or set(reader.fieldnames or []) != required:
        raise ValueError("El CSV debe incluir capturado_en, sku, sede y cantidad")
    captured = set()
    stock = []
    try:
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError("Fila de inventario incompleta")
            captured.add(int(row["capturado_en"]))
            stock.append({"sku": row["sku"].strip(), "sede": row["sede"].strip().lower(),
                          "cantidad": int(row["cantidad"])})
    except csv.Error as error:
        raise ValueError("CSV de inventario inválido") from error
    if len(captured) != 1:
        raise ValueError("El CSV requiere una sola fecha de captura")
    return {"capturado_en": captured.pop(), "existencias": stock}


def _entries(snapshot, key, at):
    if not isinstance(snapshot, dict) or type(snapshot.get("capturado_en")) is not int:
        raise ValueError("La exportación requiere una fecha Unix de captura")
    captured = snapshot["capturado_en"]
    if not 0 < captured <= at:
        raise ValueError("Fecha de captura inválida")
    items = snapshot.get(key)
    if not isinstance(items, list) or not all(isinstance(entry, dict) for entry in items):
        raise ValueError("Estructura de exportación inválida")
    return captured, items


def asset_url(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 2048 or not value.isprintable():
        raise ValueError("Enlace de catálogo inválido")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        raise ValueError("El enlace de catálogo debe usar HTTPS")
    return value


def _inventory_rows(units, variants):
    stock = {}
    for unit in units:
        sku, location, quantity = (unit.get(key) for key in ("sku", "sede", "cantidad"))
        if (not isinstance(sku, str) or sku not in variants or not isinstance(location, str)
                or location not in LOCATIONS or type(quantity) is not int or quantity < 0
                or (sku, location) in stock):
            raise ValueError("Hay existencias inválidas, duplicadas o sin SKU de catálogo")
        stock[sku, location] = quantity
    return stock


def _replace_inventory(db, tenant, stock, captured):
    prior = db.execute("SELECT sku,location FROM catalog_inventory WHERE tenant=?", (tenant,)).fetchall()
    for row in prior:
        key = (row["sku"], row["location"])
        if key not in stock:
            db.execute("DELETE FROM catalog_inventory WHERE tenant=? AND sku=? AND location=?", (tenant, *key))
    for (sku, location), quantity in stock.items():
        update_stock(db, tenant, sku, location, quantity, at=captured)


def import_inventory(db, tenant, inventory, *, at=None):
    """Replace stock in an existing source-managed catalog without modifying its products or prices."""
    captured, units = _entries(inventory, "existencias", int(time()) if at is None else at)
    current = db.execute("SELECT inventory_at FROM catalog_sources WHERE tenant=?", (tenant,)).fetchone()
    if current is None or captured < current["inventory_at"]:
        raise ValueError("El inventario requiere un catálogo de origen y una captura vigente")
    variants = {row["sku"] for row in db.execute("SELECT sku FROM catalog_variants WHERE tenant=?", (tenant,))}
    stock = _inventory_rows(units, variants)
    if captured > current["inventory_at"]:
        _replace_inventory(db, tenant, stock, captured)
        db.execute("UPDATE catalog_sources SET inventory_at=? WHERE tenant=?", (captured, tenant))
    return {"variantes": len(variants), "existencias": len(stock)}


def import_snapshots(db, tenant, catalog, inventory, *, at=None):
    """Validate both files first, then apply in the caller's Store.transaction."""
    at = int(time()) if at is None else at
    catalog_at, products = _entries(catalog, "variantes", at)
    inventory_at, units = _entries(inventory, "existencias", at)
    variants = {}
    videos = {}
    for product in products:
        sku, reference, name, category, color, size, retail = (
            product.get(key) for key in ("sku", "referencia", "nombre", "categoria", "color", "talla", "detal_cop")
        )
        if (not all(isinstance(value, str) for value in (sku, reference, name, category, color, size))
                or not CODE.fullmatch(sku) or not CODE.fullmatch(reference) or sku in variants
                or not all(0 < len(value.strip()) <= 100 and value.isprintable() for value in (name, category, color, size))
                or type(retail) is not int or not 0 < retail <= 999999999):
            raise ValueError("Hay variantes inválidas o SKU duplicados")
        wholesale = product.get("mayor_cop")
        if wholesale is not None and (type(wholesale) is not int or not 0 < wholesale <= retail):
            raise ValueError("Precio mayorista inválido")
        video = product.get("video_meta_id")
        if video is not None:
            if not isinstance(video, str) or not MEDIA_ID.fullmatch(video):
                raise ValueError("Identificador de video de Meta inválido")
            key = reference.upper()
            if key in videos and videos[key] != video:
                raise ValueError("Una referencia no puede tener dos videos distintos")
            videos[key] = video
        variants[sku] = (reference, name.strip(), category.strip().lower(), color.strip().lower(),
                         size.strip().lower(), retail, wholesale, asset_url(product.get("enlace")), asset_url(product.get("foto")))
    stock = _inventory_rows(units, variants)

    current = db.execute("SELECT catalog_at,inventory_at FROM catalog_sources WHERE tenant=?", (tenant,)).fetchone()
    if current and (catalog_at < current["catalog_at"] or inventory_at < current["inventory_at"]):
        raise ValueError("La exportación es anterior a los datos ya importados")
    db.execute("DELETE FROM catalog_videos WHERE tenant=?", (tenant,))
    db.executemany("INSERT INTO catalog_videos VALUES(?,?,?)",
                   ((tenant, reference, video) for reference, video in videos.items()))
    for sku, (reference, name, category, color, size, retail, wholesale, link, photo) in variants.items():
        db.execute("""INSERT INTO catalog_variants VALUES(?,?,?,?,?,?)
            ON CONFLICT(tenant,sku) DO UPDATE SET product=excluded.product,category=excluded.category,
            color=excluded.color,size=excluded.size""", (tenant, sku, name, category, color, size))
        db.execute("""INSERT INTO catalog_prices VALUES(?,?,?,?)
            ON CONFLICT(tenant,sku) DO UPDATE SET retail=excluded.retail,wholesale=excluded.wholesale""",
                   (tenant, sku, retail, wholesale))
        db.execute("""INSERT INTO catalog_references VALUES(?,?,?)
            ON CONFLICT(tenant,sku) DO UPDATE SET reference=excluded.reference""", (tenant, sku, reference))

        db.execute("""INSERT INTO catalog_assets VALUES(?,?,?,?)
            ON CONFLICT(tenant,sku) DO UPDATE SET link=excluded.link,photo=excluded.photo""",
                   (tenant, sku, link, photo))

    if not current or inventory_at > current["inventory_at"]:
        _replace_inventory(db, tenant, stock, inventory_at)

    prior_variants = db.execute("SELECT sku FROM catalog_variants WHERE tenant=?", (tenant,)).fetchall()
    for row in prior_variants:
        if row["sku"] not in variants:
            for table in ("catalog_variants", "catalog_prices", "catalog_references", "catalog_changes", "catalog_assets", "catalog_inventory"):
                db.execute(f"DELETE FROM {table} WHERE tenant=? AND sku=?", (tenant, row["sku"]))
    db.execute("""INSERT INTO catalog_sources VALUES(?,?,?)
        ON CONFLICT(tenant) DO UPDATE SET catalog_at=excluded.catalog_at,inventory_at=excluded.inventory_at""",
               (tenant, catalog_at, inventory_at))
    return {"variantes": len(variants), "existencias": len(stock)}
