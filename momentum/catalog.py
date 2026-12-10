"""Catálogo e inventario del simulador, aislados por empresa y sede."""
from dataclasses import dataclass
import re
import secrets

from time import time


SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog_variants (
    tenant TEXT NOT NULL, sku TEXT NOT NULL, product TEXT NOT NULL,
    category TEXT NOT NULL, color TEXT NOT NULL, size TEXT NOT NULL,
    PRIMARY KEY (tenant, sku)
);
CREATE TABLE IF NOT EXISTS catalog_inventory (
    tenant TEXT NOT NULL, sku TEXT NOT NULL, location TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity >= 0),
    PRIMARY KEY (tenant, sku, location)
);
CREATE TABLE IF NOT EXISTS catalog_changes (
    tenant TEXT NOT NULL, sku TEXT NOT NULL, location TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('nuevo','reposicion')), happened_at INTEGER NOT NULL,
    PRIMARY KEY (tenant, sku, location, kind)
);
CREATE TABLE IF NOT EXISTS catalog_sources (
    tenant TEXT PRIMARY KEY, catalog_at INTEGER NOT NULL, inventory_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog_references (
    tenant TEXT NOT NULL, sku TEXT NOT NULL, reference TEXT NOT NULL,
    PRIMARY KEY (tenant,sku)
);
CREATE TABLE IF NOT EXISTS catalog_assets (
    tenant TEXT NOT NULL, sku TEXT NOT NULL, link TEXT, photo TEXT,
    PRIMARY KEY (tenant,sku)
);
CREATE TABLE IF NOT EXISTS catalog_videos (
    tenant TEXT NOT NULL, reference TEXT NOT NULL, media_id TEXT NOT NULL,
    PRIMARY KEY (tenant, reference)
);
CREATE TABLE IF NOT EXISTS catalog_prices (
    tenant TEXT NOT NULL, sku TEXT NOT NULL,
    retail INTEGER NOT NULL CHECK (retail > 0), wholesale INTEGER CHECK (wholesale > 0),
    PRIMARY KEY (tenant, sku)
);
CREATE TABLE IF NOT EXISTS catalog_size_ranges (
    tenant TEXT NOT NULL, category TEXT NOT NULL, size TEXT NOT NULL,
    minimum_cm INTEGER NOT NULL, maximum_cm INTEGER NOT NULL CHECK (maximum_cm >= minimum_cm),
    PRIMARY KEY (tenant, category, size)
);
CREATE TABLE IF NOT EXISTS approved_fit_sizes (
    tenant TEXT NOT NULL, fit TEXT NOT NULL, reference TEXT NOT NULL, size TEXT NOT NULL, width TEXT NOT NULL,
    PRIMARY KEY (tenant,fit,reference,size)
);
CREATE TABLE IF NOT EXISTS approved_fit_source (
    tenant TEXT PRIMARY KEY, file_sha256 TEXT NOT NULL, approval TEXT NOT NULL, tolerance TEXT NOT NULL,
    approved_at INTEGER NOT NULL, original BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog_reservations (
    tenant TEXT NOT NULL, reference TEXT NOT NULL, sku TEXT NOT NULL, location TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0), expires INTEGER NOT NULL,
    PRIMARY KEY (tenant, reference)
);
CREATE TABLE IF NOT EXISTS catalog_chat_reservations (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, reference TEXT NOT NULL,
    PRIMARY KEY (tenant, sender),
    FOREIGN KEY (tenant, reference) REFERENCES catalog_reservations(tenant, reference)
);
"""

AVAILABILITY = """
inventory.quantity - COALESCE((
    SELECT sum(reservation.quantity) FROM catalog_reservations reservation
    WHERE reservation.tenant=inventory.tenant AND reservation.sku=inventory.sku
      AND reservation.location=inventory.location AND reservation.expires>?
), 0)
"""


LOCATIONS = {"principal": "Principal", "la 14": "La 14"}
SNAPSHOT_TTL = 15 * 60
EFFI_STOCK_TTL = 3 * 60
STALE_MESSAGE = "Las existencias no están actualizadas. El equipo puede verificar la disponibilidad."


def source_managed(db, tenant):
    return db.execute("SELECT 1 FROM catalog_sources WHERE tenant=?", (tenant,)).fetchone() is not None


def inventory_fresh(db, tenant, at=None, *, max_age=SNAPSHOT_TTL):
    at = int(time()) if at is None else at
    source = db.execute("SELECT inventory_at FROM catalog_sources WHERE tenant=?", (tenant,)).fetchone()
    return not source or 0 <= at - source["inventory_at"] <= max_age


@dataclass(frozen=True)
class CatalogFilter:
    category: str | None = None
    color: str | None = None
    size: str | None = None
    location: str | None = None


def parse_filters(text):
    values = {}
    for field, pattern in (
        ("category", r"\b(oversize|sudadera|jean|bermuda|camiseta)s?\b"),
        ("color", r"\b(negr[oa]s?|blanc[oa]s?|azul(?:es)?|gris(?:es)?|beige)\b"),
        ("size", r"\btalla\s+(xxl|xl|xs|s|m|l|[0-9]{2})\b"),
        ("location", r"\b(principal|la 14)\b"),
    ):
        match = re.search(pattern, text)
        if match:
            values[field] = match[1]
    if re.search(r"\boversizes?\b", text):
        values["category"] = "oversize"
    color = values.get("color", "")
    if color.startswith(("negr", "blanc")):
        values["color"] = color.rstrip("s")[:-1] + "o"
    elif color in {"azules", "grises"}:
        values["color"] = color[:-2]
    return CatalogFilter(**values)


def search(db, tenant, filters, *, at=None, reference=None, sku=None):
    at = int(time()) if at is None else at
    if not inventory_fresh(db, tenant, at):
        return []
    return db.execute(f"""
        SELECT v.sku, v.product, v.category, v.color, v.size, inventory.location, price.retail, asset.link, asset.photo,
               ref.reference AS reference, video.reference AS video_reference, {AVAILABILITY} AS available
        FROM catalog_variants v
        JOIN catalog_inventory inventory USING (tenant,sku)
        JOIN catalog_prices price USING (tenant,sku)
        LEFT JOIN catalog_assets asset USING (tenant,sku)
        LEFT JOIN catalog_references ref USING (tenant,sku)
        LEFT JOIN catalog_videos video ON video.tenant=v.tenant AND video.reference=upper(ref.reference)
        WHERE v.tenant=? AND (v.category=? OR ? IS NULL) AND (v.color=? OR ? IS NULL)
          AND (v.size=? OR ? IS NULL) AND (inventory.location=? OR ? IS NULL)
          AND (? IS NULL OR lower(ref.reference)=lower(?))
          AND (? IS NULL OR lower(v.sku)=lower(?))
        ORDER BY v.product,v.sku,inventory.location
    """, (at, tenant, filters.category, filters.category, filters.color, filters.color,
          filters.size, filters.size, filters.location, filters.location, reference, reference, sku, sku)).fetchall()


def reserve(db, tenant, reference, sku, location, quantity, *, ttl=900, at=None):
    """Call inside Store.transaction to serialize competing reservations."""
    if type(quantity) is not int or quantity < 1 or type(ttl) is not int or ttl < 1:
        raise ValueError("Cantidad o vigencia inválida")
    at = int(time()) if at is None else at
    if source_managed(db, tenant):
        return False
    existing = db.execute("""
        SELECT sku,location,quantity,expires FROM catalog_reservations WHERE tenant=? AND reference=?
    """, (tenant, reference)).fetchone()
    if existing:
        return existing["expires"] > at and tuple(existing)[:3] == (sku, location, quantity)
    available = db.execute(f"""
        SELECT {AVAILABILITY} FROM catalog_inventory inventory
        WHERE tenant=? AND sku=? AND location=?
    """, (at, tenant, sku, location)).fetchone()
    if not available or available[0] < quantity:
        return False
    db.execute("INSERT INTO catalog_reservations VALUES(?,?,?,?,?,?)",
               (tenant, reference, sku, location, quantity, at + ttl))
    return True


def update_stock(db, tenant, sku, location, quantity, *, at=None):
    if type(quantity) is not int or quantity < 0 or location not in {"principal", "la 14"}:
        raise ValueError("Sede o cantidad inválida")
    if not db.execute("SELECT 1 FROM catalog_variants WHERE tenant=? AND sku=?", (tenant, sku)).fetchone():
        raise ValueError("Referencia inexistente")
    previous = db.execute("SELECT quantity FROM catalog_inventory WHERE tenant=? AND sku=? AND location=?",
                          (tenant, sku, location)).fetchone()
    db.execute("""
        INSERT INTO catalog_inventory VALUES(?,?,?,?)
        ON CONFLICT(tenant,sku,location) DO UPDATE SET quantity=excluded.quantity
    """, (tenant, sku, location, quantity))
    if quantity and (previous is None or not previous["quantity"]):
        kind = "nuevo" if previous is None else "reposicion"
        db.execute("""
            INSERT INTO catalog_changes VALUES(?,?,?,?,?)
            ON CONFLICT(tenant,sku,location,kind) DO UPDATE SET happened_at=excluded.happened_at
        """, (tenant, sku, location, kind, int(time()) if at is None else at))


def seed_catalog(db, tenant):
    db.executemany("INSERT OR IGNORE INTO catalog_variants VALUES(?,?,?,?,?,?)", [
        (tenant, "DEMO-OS-N-M", "Camiseta oversize", "oversize", "negro", "m"),
        (tenant, "DEMO-OS-N-L", "Camiseta oversize", "oversize", "negro", "l"),
        (tenant, "DEMO-SD-G-M", "Sudadera", "sudadera", "gris", "m"),
    ])
    for sku, location, quantity in [
        ("DEMO-OS-N-M", "principal", 2),
        ("DEMO-OS-N-M", "la 14", 0),
        ("DEMO-OS-N-L", "la 14", 1),
        ("DEMO-SD-G-M", "la 14", 3),
    ]:
        if not db.execute("SELECT 1 FROM catalog_inventory WHERE tenant=? AND sku=? AND location=?",
                          (tenant, sku, location)).fetchone():
            update_stock(db, tenant, sku, location, quantity)
    db.executemany("INSERT OR IGNORE INTO catalog_size_ranges VALUES(?,?,?,?,?)", [
        (tenant, "oversize", "m", 51, 55), (tenant, "oversize", "l", 56, 60),
    ])
    db.executemany("INSERT OR IGNORE INTO catalog_prices VALUES(?,?,?,?)", [
        (tenant, "DEMO-OS-N-M", 65000, None),
        (tenant, "DEMO-OS-N-L", 65000, None),
        (tenant, "DEMO-SD-G-M", 83000, None),
    ])


SIZE_QUESTION = re.compile(r"\b(?:que talla|recomiendas talla|recomendas talla|tabla de (?:medidas|tallas))\b")
MEASUREMENT = re.compile(r"(?<![\d.,])(\d{1,4}(?:[.,]\d{1,3})?)\s*(cm|mm)\b")


def sizing_reply(db, tenant, category, width):
    ranges = db.execute("""
        SELECT size,minimum_cm,maximum_cm FROM catalog_size_ranges WHERE tenant=? AND category=?
    """, (tenant, category)).fetchall()
    if not ranges:
        return "El equipo puede ayudarte a revisar la tabla de medidas de esa prenda."
    if width is None:
        return "Decime el ancho en centímetros de una prenda similar que te quede bien, medida en plano de axila a axila."
    matches = [row["size"] for row in ranges if row["minimum_cm"] <= width <= row["maximum_cm"]]
    if len(matches) != 1:
        return "Con esa medida no puedo sugerirte una talla con seguridad. El equipo puede ayudarte."
    return f"Según la tabla de prueba, podrías revisar la talla {matches[0].upper()}. El ajuste puede variar."


def catalog_ready(db, tenant):
    return db.execute("SELECT 1 FROM catalog_variants WHERE tenant=? LIMIT 1", (tenant,)).fetchone() is not None


def variant_description(item):
    location = LOCATIONS[item["location"]]
    return f"{item['product']} · {item['color']} · talla {item['size'].upper()} · {location}"


CATALOG_UPDATES = re.compile(r"\b(?:novedades|prendas nuevas|reposiciones|volvio a llegar|volvieron a llegar)\b")


def recent_changes(db, tenant, rows, text, at):
    kind = "reposicion" if re.search(r"\b(?:reposiciones|volvio|volvieron)\b", text) else "nuevo"
    changed = {(row["sku"], row["location"]) for row in db.execute("""
        SELECT sku,location FROM catalog_changes
        WHERE tenant=? AND kind=? AND happened_at BETWEEN ? AND ?
    """, (tenant, kind, at - 7 * 86400, at))}
    return [row for row in rows if (row["sku"], row["location"]) in changed]


def catalog_reply(db, tenant, text, *, test=True):
    if not catalog_ready(db, tenant):
        return None
    if re.search(r"\b(?:al por mayor|mayorista|precio de mayor|precio mayor)\b", text):
        return None
    filters = parse_filters(text)
    at = int(time())
    if not inventory_fresh(db, tenant, at):
        return STALE_MESSAGE
    rows = [row for row in search(db, tenant, filters, at=at) if row["available"] > 0]
    if CATALOG_UPDATES.search(text):
        rows = recent_changes(db, tenant, rows, text, at)
    rows = rows[:5]
    if not rows:
        return "No encontré prendas disponibles con esos filtros."
    lines = ["Prendas disponibles en el catálogo de prueba:" if test else "Prendas disponibles:"]
    for row in rows:
        price = f"{row['retail']:,}".replace(",", ".")
        detail = f"{variant_description(row)} · ${price} COP"
        if row["video_reference"]:
            detail += f" · Video disponible para la referencia {row['video_reference']}"
        lines.append(detail + ("\n" + row["link"] if len(rows) == 1 and row["link"] else ""))
    return "\n".join(lines)


RESERVE_REQUEST = re.compile(r"\b(?:apartame|reservame|aparta|reserva|quiero (?:apartar|reservar))(?:\s+(\d+)\b)?")
CANCEL_RESERVATION = re.compile(r"\b(?:cancela(?:r)?|libera(?:r)?) (?:mi |la )?reserva\b")


def active_reservation(db, tenant, sender, at):
    return db.execute("""
        SELECT hold.reference, hold.sku, hold.location, hold.quantity
        FROM catalog_chat_reservations chat
        JOIN catalog_reservations hold USING (tenant,reference)
        WHERE chat.tenant=? AND chat.sender=? AND hold.expires>?
    """, (tenant, sender, at)).fetchone()


def reservation_reply(db, tenant, sender, text):
    cancel = CANCEL_RESERVATION.search(text)
    requested = RESERVE_REQUEST.search(text[cancel.end():] if cancel else text)
    if re.search(r"\bno (?:me )?(?:apartes|reserves|canceles|liberes)\b"
                 r"|\bno (?:quiero )?(?:apartar|reservar|cancelar|liberar)\b", text):
        return None
    if cancel and requested:
        return "Decime si querés cancelar la reserva actual o apartar una prenda."
    if not (cancel or requested):
        return None
    at = int(time())
    active = active_reservation(db, tenant, sender, at)
    if cancel:
        if not active:
            return "No tenés una reserva vigente en el catálogo de prueba."
        db.execute("UPDATE catalog_reservations SET expires=? WHERE tenant=? AND reference=?",
                   (at, tenant, active["reference"]))
        return "Tu reserva de prueba quedó cancelada. Las unidades vuelven a estar disponibles."

    if not inventory_fresh(db, tenant, at):
        return STALE_MESSAGE
    if source_managed(db, tenant):
        return "El equipo puede verificar y apartar esta prenda en el inventario de origen."
    filters = parse_filters(text)
    if not all((filters.category, filters.color, filters.size, filters.location)):
        return "Para reservar, escribime la prenda, el color, la talla, la sede y, si querés más de una, la cantidad."
    digits = requested[1] or "1"
    if len(digits) > 3 or not int(digits):
        return "Indícame una cantidad entre 1 y 999 para la reserva de prueba."
    quantity = int(digits)
    matches = search(db, tenant, filters, at=at)
    if len(matches) != 1:
        return ("Hay varias referencias con esos filtros. El equipo puede ayudarte a escoger."
                if matches else "No encontré una variante con esos datos.")
    item = matches[0]
    if active:
        if (active["sku"], active["location"], active["quantity"]) == (item["sku"], item["location"], quantity):
            return "Ya tenés esa reserva de prueba. Sigue vigente hasta su vencimiento original."
        return "Ya tenés una reserva de prueba activa. Escribí «cancela mi reserva» si querés cambiarla."
    reference = "chat-" + secrets.token_hex(16)
    if not reserve(db, tenant, reference, item["sku"], item["location"], quantity, at=at):
        return "No hay suficientes unidades disponibles para esa reserva."
    db.execute("""
        INSERT INTO catalog_chat_reservations VALUES(?,?,?)
        ON CONFLICT(tenant,sender) DO UPDATE SET reference=excluded.reference
    """, (tenant, sender, reference))
    return f"Reserva de prueba por 15 minutos: {quantity} × {variant_description(item)}."
