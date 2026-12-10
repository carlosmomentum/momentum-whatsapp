"""Guided checkout against the isolated Momentum panel."""
import re
import secrets
from dataclasses import asdict, replace

from .outreach import cart_activity
from .catalog import (CatalogFilter, STALE_MESSAGE, inventory_fresh, parse_filters, reserve,
                      search, source_managed, variant_description)

CATALOG_REQUEST = re.compile(r"\b(?:(?:quiero ver|enviame|mandame|pasame) (?:el )?(?:catalogo|catalolo)|quiero comprar)\b")
ACCEPT = {"si", "si las quiero", "si lo quiero", "si la quiero", "si la llevo", "si las llevo",
          "la llevo", "lo llevo", "las llevo", "si quiero comprar", "si quiero llevarla"}
DECLINE = {"no", "no gracias", "no la quiero", "cancelar", "cancela"}
VIEW_CART = {"ver carrito", "mi carrito", "total", "retomar mi carrito", "volver al carrito"}
ADD_MORE = {"agregar otra", "agregar otra prenda", "quiero otra", "seguir comprando"}
CLOSE_CART = {"finalizar compra", "cerrar compra", "terminar compra"}
REFRESH_PRICES = "actualizar precios"
RECOVER_CONFIRMATION = {"reenviar confirmacion", "reenviame el enlace de confirmacion", "perdi mi enlace de confirmacion"}
PRODUCT_CODE = re.compile(r"(sku|referencia) ([a-z0-9_-]{1,80})(?: (.+))?")
SIZE_OPTIONS = re.compile(r"(?:otras )?tallas (?:de|del) (sku|referencia) ([a-z0-9_-]{1,80})")
QUANTITY = re.compile(r"(?:si )?(?:quiero|llevo|agrega) ([0-9]{1,4})(?: unidades)?")
CART_QUANTITY = re.compile(r"cantidad ([a-z0-9_-]{1,80}) ([0-9]{1,4})")
SLOTS = ("category", "color", "size", "location")


def get_draft(db, tenant, sender):
    return db.execute("SELECT * FROM sale_drafts WHERE tenant=? AND sender=?", (tenant, sender)).fetchone()


def cart_lines(db, tenant, sender):
    return db.execute("""
        SELECT line.sku,line.location,line.description,line.quantity,line.price,
               product.category,product.color,product.size
        FROM sale_cart_lines line LEFT JOIN catalog_variants product USING (tenant,sku)
        WHERE line.tenant=? AND line.sender=? ORDER BY line.sku,line.location
    """, (tenant, sender)).fetchall()


def cart_summary(lines):
    if not lines:
        return "Tu carrito está vacío."
    def cop(value):
        return f"${value:,}".replace(",", ".") + " COP"

    items = [f"{line['quantity']} × {line['description']} · {cop(line['price'] * line['quantity'])}"
             for line in lines]
    total = sum(line["price"] * line["quantity"] for line in lines)
    return "\n".join([*items, f"Total de prendas: {cop(total)}. El flete se calcula en el panel."])


def cart_warnings(db, tenant, lines):
    if not lines:
        return []
    if not inventory_fresh(db, tenant):
        return [STALE_MESSAGE]
    warnings = []
    for line in lines:
        item = cart_variant(db, tenant, line)
        if item is None or item["available"] < line["quantity"]:
            warnings.append(f"Disponibilidad insuficiente: {line['description']}. Podés escribir «quitar {line['sku']}».")
        elif item["retail"] != line["price"]:
            warnings.append("El precio cambió: " + line["description"] + ". Escribí «actualizar precios» para cotizar de nuevo.")
    return warnings


def review_cart(db, tenant, lines):
    return "\n".join([cart_summary(lines), *cart_warnings(db, tenant, lines)])


def cart_variant(db, tenant, line):
    return next((row for row in search(db, tenant, CatalogFilter(location=line["location"]), sku=line["sku"])
                 if row["sku"] == line["sku"]), None)


def clear_draft(db, tenant, sender):
    db.execute("DELETE FROM sale_drafts WHERE tenant=? AND sender=?", (tenant, sender))
    db.execute("DELETE FROM sale_cart_lines WHERE tenant=? AND sender=?", (tenant, sender))
    db.execute("DELETE FROM sale_cart_followups WHERE tenant=? AND sender=?", (tenant, sender))


def offer_variant(db, tenant, sender, item, set_stage):
    db.execute("""
        INSERT INTO sale_drafts(tenant,sender,category,color,size,location,sku,price)
        VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(tenant,sender) DO UPDATE SET category=excluded.category,color=excluded.color,
            size=excluded.size,location=excluded.location,sku=excluded.sku,price=excluded.price,checkout=NULL
    """, (tenant, sender, item["category"], item["color"], item["size"], item["location"],
          item["sku"], item["retail"]))
    set_stage("sale_offer")
    price = format(item["retail"], ",").replace(",", ".")
    return f"{variant_description(item)} · ${price} COP de detal. ¿Querés llevarla?"


def delivery_options(items, lines):
    if len({item["sku"] for item in items}) != 1:
        return items
    if lines:
        same_location = [item for item in items if item["location"] == lines[0]["location"]]
        return same_location or items
    return [max(items, key=lambda item: item["available"])]


def guide(db, tenant, sender, stage, msg, set_stage, catalog_url, *, test_catalog=True):
    sizes = SIZE_OPTIONS.fullmatch(msg)
    if sizes:
        if not inventory_fresh(db, tenant):
            return STALE_MESSAGE
        kind, code = sizes.groups()
        reference = code if kind == "referencia" else None
        if kind == "sku":
            mapped = db.execute("""
                SELECT reference FROM catalog_references WHERE tenant=? AND lower(sku)=? LIMIT 2
            """, (tenant, code)).fetchall()
            if len(mapped) == 1:
                reference = mapped[0]["reference"]
        items = search(db, tenant, CatalogFilter(), reference=reference, sku=code if reference is None else None)
        variants = {}
        for item in items:
            if item["available"] > 0:
                variants.setdefault(item["sku"], item)
        if not variants:
            return "No encontré tallas disponibles para ese código."
        lines = [f"Talla {item['size'].upper()} · SKU {item['sku']}" for item in list(variants.values())[:8]]
        return "Tallas disponibles:\n" + "\n".join(lines) + "\nEscribí el SKU de la variante que querés revisar."
    if stage == "sale_offer" and msg in {"no", "no gracias", "no la quiero"}:
        lines = cart_lines(db, tenant, sender)
        set_stage("sale_cart" if lines else "sale_select")
        return ("Esa prenda quedó fuera. Podés agregar otra o finalizar tu carrito."
                if lines else "Decime qué otra prenda querés ver.")
    if msg in DECLINE:
        clear_draft(db, tenant, sender)
        set_stage("idle")
        return "Listo. Si querés ver otras prendas, pedime el catálogo."
    lines = cart_lines(db, tenant, sender)
    if CATALOG_REQUEST.search(msg):
        categories = db.execute("""
            SELECT DISTINCT category FROM catalog_variants WHERE tenant=? ORDER BY category
        """, (tenant,)).fetchall()
        if not stage.startswith("sale_"):
            set_stage("sale_select")
        title = "Acá está el catálogo de prueba" if test_catalog else "Acá está el catálogo de Momentum"
        return (title + ": " + catalog_url + "\n"
                + ", ".join(row["category"] for row in categories) + ". ¿Qué prenda y en qué talla buscás?")
    draft = get_draft(db, tenant, sender)
    if msg in VIEW_CART:
        if lines and (stage == "sale_name" or not stage.startswith("sale_")):
            set_stage("sale_cart")
        cart_activity(db, tenant, sender)
        return review_cart(db, tenant, lines)
    if msg == REFRESH_PRICES:
        if not lines or not inventory_fresh(db, tenant):
            return review_cart(db, tenant, lines)
        quoted = [cart_variant(db, tenant, line) for line in lines]
        if any(item is None or item["available"] < line["quantity"] for item, line in zip(quoted, lines)):
            return review_cart(db, tenant, lines)
        db.executemany("""
            UPDATE sale_cart_lines SET price=?,description=? WHERE tenant=? AND sender=? AND sku=? AND location=?
        """, [(item["retail"], variant_description(item), tenant, sender, item["sku"], item["location"])
              for item in quoted])
        cart_activity(db, tenant, sender)
        set_stage("sale_cart")
        return "Precios del carrito actualizados.\n" + cart_summary(cart_lines(db, tenant, sender))
    change = CART_QUANTITY.fullmatch(msg)
    if change:
        sku, digits = change.groups()
        quantity = int(digits)
        line = next((item for item in lines if item["sku"].lower() == sku), None)
        if line is None:
            return "Ese SKU no está en tu carrito."
        if not 1 <= quantity <= 10:
            return "Indicá una cantidad entre 1 y 10. Para quitar la prenda, escribí «quitar " + line["sku"] + "»."
        if not inventory_fresh(db, tenant):
            return STALE_MESSAGE
        item = cart_variant(db, tenant, line)
        if item is None or item["available"] < quantity:
            return "No hay suficientes unidades disponibles para esa cantidad."
        if item["retail"] != line["price"]:
            return review_cart(db, tenant, lines)
        db.execute("UPDATE sale_cart_lines SET quantity=? WHERE tenant=? AND sender=? AND sku=? AND location=?",
                   (quantity, tenant, sender, line["sku"], line["location"]))
        cart_activity(db, tenant, sender)
        set_stage("sale_cart")
        return cart_summary(cart_lines(db, tenant, sender))
    if msg.startswith("quitar "):
        partial = re.fullmatch(r"quitar ([0-9]{1,3}) (?:unidad(?:es)? )?de (.+)", msg)
        target = partial[2] if partial else msg[7:]
        filters = {key: value for key, value in asdict(parse_filters(target)).items() if value}
        matches = [line for line in lines if target == line["sku"].lower()
                   or filters and all(line[key] == value for key, value in filters.items())]
        if len(matches) != 1:
            return "Decime qué prenda, color y talla querés quitar para identificarla."
        item = matches[0]
        quantity = int(partial[1]) if partial else item["quantity"]
        if not 1 <= quantity <= item["quantity"]:
            return f"Podés quitar entre 1 y {item['quantity']} unidades de esa línea."
        key = (tenant, sender, item["sku"], item["location"])
        if quantity == item["quantity"]:
            db.execute("DELETE FROM sale_cart_lines WHERE tenant=? AND sender=? AND sku=? AND location=?", key)
        else:
            db.execute("UPDATE sale_cart_lines SET quantity=quantity-? WHERE tenant=? AND sender=? AND sku=? AND location=?",
                       (quantity, *key))
        remaining = cart_lines(db, tenant, sender)
        if not remaining:
            db.execute("DELETE FROM sale_cart_followups WHERE tenant=? AND sender=?", (tenant, sender))
        else:
            cart_activity(db, tenant, sender)
        set_stage("sale_cart" if remaining else "sale_select")
        return cart_summary(remaining)
    if msg in ADD_MORE:
        db.execute("""UPDATE sale_drafts SET category=NULL,color=NULL,size=NULL,location=NULL,
            sku=NULL,price=NULL WHERE tenant=? AND sender=?""", (tenant, sender))
        set_stage("sale_select")
        return "¿Qué otra prenda y en qué talla buscás?"
    if msg in CLOSE_CART and lines:
        warnings = cart_warnings(db, tenant, lines)
        if warnings:
            set_stage("sale_cart")
            return "\n".join([cart_summary(lines), *warnings])
        set_stage("sale_name")
        return cart_summary(lines) + "\n¿A nombre de quién queda el pedido?"
    if not inventory_fresh(db, tenant):
        return STALE_MESSAGE
    code = PRODUCT_CODE.fullmatch(msg)
    if code:
        items = search(db, tenant, parse_filters(code[3] or ""),
                       sku=code[2] if code[1] == "sku" else None,
                       reference=code[2] if code[1] == "referencia" else None)
        available = delivery_options([item for item in items if item["available"] > 0], lines)
        if not available:
            return "No encontré existencias para ese código con los datos indicados."
        if len(available) > 1:
            options = "\n".join(f"SKU {item['sku']} · {variant_description(item)}" for item in available[:5])
            return "Encontré estas opciones. Escribí el SKU de la que querés:\n" + options
        return offer_variant(db, tenant, sender, available[0], set_stage)
    requested = QUANTITY.fullmatch(msg)
    if stage == "sale_offer" and (msg in ACCEPT or requested):
        if source_managed(db, tenant):
            return "El equipo debe verificar esta prenda en el inventario de origen antes de apartarla."
        quantity = int(requested[1]) if requested else 1
        item = search(db, tenant, CatalogFilter(draft["category"], draft["color"], draft["size"], draft["location"]))
        item = next((row for row in item if row["sku"] == draft["sku"]), None)
        if not item or item["retail"] != draft["price"]:
            set_stage("sale_select")
            return "El precio o la disponibilidad cambió. Pedime la variante para cotizarla de nuevo."
        if lines and lines[0]["location"] != item["location"]:
            return "En esta prueba las prendas de un pedido deben salir de la misma sede."
        prior = next((line for line in lines if line["sku"] == item["sku"]), None)
        total = quantity + (prior["quantity"] if prior else 0)
        if quantity < 1 or total > 10:
            return "El carrito de prueba admite hasta diez unidades por variante."
        if prior and prior["price"] != item["retail"]:
            return "El precio de esa variante cambió. Cancelá este carrito para cotizarla de nuevo."
        if item["available"] < total:
            return "No hay suficientes unidades para esa cantidad."
        if not prior and len(lines) >= 3:
            return "El carrito de prueba admite hasta tres variantes. Podés finalizar la compra."
        description = variant_description(item)
        db.execute("""
            INSERT INTO sale_cart_lines VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(tenant,sender,sku,location) DO UPDATE SET quantity=excluded.quantity
        """, (tenant,sender,item["sku"],item["location"],description,total,item["retail"]))
        cart_activity(db, tenant, sender)
        set_stage("sale_cart")
        return cart_summary(cart_lines(db, tenant, sender)) + "\n¿Querés «agregar otra» o «finalizar compra»?"
    if stage == "sale_cart":
        return cart_summary(lines) + "\nPodés escribir «agregar otra» o «finalizar compra»."
    if stage == "sale_name":
        return "Escribime el nombre completo para registrar el pedido."
    if stage == "sale_offer" and not any(asdict(parse_filters(msg)).values()):
        return "¿Querés llevar esa prenda? Respondé «sí» o decime qué variante preferís."
    previous = CatalogFilter(**{slot: draft[slot] for slot in SLOTS}) if draft else CatalogFilter()
    filters = replace(previous, **{k: v for k, v in asdict(parse_filters(msg)).items() if v})
    db.execute("""
        INSERT INTO sale_drafts(tenant,sender,category,color,size,location) VALUES(?,?,?,?,?,?)
        ON CONFLICT(tenant,sender) DO UPDATE SET category=excluded.category,color=excluded.color,
            size=excluded.size,location=excluded.location,sku=NULL,price=NULL,checkout=NULL
    """, (tenant, sender, *(getattr(filters, slot) for slot in SLOTS)))
    set_stage("sale_select")
    if not filters.category or not filters.size:
        return "¿Qué prenda y en qué talla buscás?"
    items = [item for item in search(db, tenant, filters) if item["available"] > 0]
    items = delivery_options(items, lines)
    if not items:
        return "No encontré existencias de esa variante. ¿Querés probar otro color, talla o sede?"
    if len(items) != 1:
        options = "\n".join(variant_description(item) for item in items[:5])
        return "Encontré estas opciones:\n" + options + "\n¿Cuál color y sede preferís?"
    return offer_variant(db, tenant, sender, items[0], set_stage)


def prepare(db, tenant, sender, body):
    draft = get_draft(db, tenant, sender)
    lines = cart_lines(db, tenant, sender)
    if not draft or not lines:
        return None
    name = re.sub(r"^(?:a nombre de|mi nombre es|me llamo|soy)\s+", "", " ".join(body.split()), flags=re.I)
    if (not 2 <= len(name) <= 100 or len(name.split()) < 2
            or not all(c.isalpha() or c in " .'-" for c in name)):
        return None
    checkout = draft["checkout"] or secrets.token_hex(16)
    for line in lines:
        price = db.execute("SELECT retail FROM catalog_prices WHERE tenant=? AND sku=?",
                           (tenant, line["sku"])).fetchone()
        if line["category"] is None or price is None or price["retail"] != line["price"]:
            return {}
    db.execute("SAVEPOINT sale_stock")
    for index, line in enumerate(lines):
        if not reserve(db, tenant, f"{checkout}:{index}", line["sku"], line["location"], line["quantity"]):
            db.execute("ROLLBACK TO sale_stock")
            db.execute("RELEASE sale_stock")
            return {}
    db.execute("RELEASE sale_stock")
    db.execute("UPDATE sale_drafts SET checkout=? WHERE tenant=? AND sender=?", (checkout, tenant, sender))
    identity = "canal_cliente" if sender.startswith(("ig:", "fb:", "web:")) else "whatsapp"
    return {identity: sender, "nombre": name, "checkout": checkout,
            "lineas": [{"sku": line["sku"], "sede": line["location"], "cantidad": line["quantity"],
                        "precio": line["price"]} for line in lines]}


def finish(db, tenant, sender):
    draft = get_draft(db, tenant, sender)
    if draft and draft["checkout"]:
        for index, line in enumerate(cart_lines(db, tenant, sender)):
            db.execute("""
                UPDATE catalog_inventory SET quantity=MAX(0,quantity-?)
                WHERE tenant=? AND sku=? AND location=?
            """, (line["quantity"], tenant, line["sku"], line["location"]))
            db.execute("DELETE FROM catalog_reservations WHERE tenant=? AND reference=?",
                       (tenant, f"{draft['checkout']}:{index}"))
    clear_draft(db, tenant, sender)
