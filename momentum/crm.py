"""Views of contact, conversation, and order records for the team workspace."""
from . import history, sales
from .store import now

CONTACT_SCOPE = """
    WITH identities AS (
        SELECT sender FROM chats WHERE tenant=:tenant
        UNION SELECT owner FROM bags WHERE tenant=:tenant AND owner IS NOT NULL AND owner<>''
        UNION SELECT sender FROM crm_orders WHERE tenant=:tenant
    ),
    visible AS (
        SELECT ids.sender FROM identities ids
        LEFT JOIN case_assignments a ON a.tenant=:tenant AND a.sender=ids.sender
        WHERE :role='supervisor' OR a.advisor=:user
    )
"""
MESSAGE_WATERMARK = "CASE WHEN h.seq IS NULL THEN '' ELSE printf('%012d:%020d',h.recorded,h.seq) END"
VISIBLE_ORDERS = CONTACT_SCOPE + """
    , orders AS (
        SELECT 'live:' || b.id AS clave,
               CASE WHEN b.id LIKE 'LIVE-%' THEN b.id ELSE 'LIVE ' || b.id END AS pedido,
               b.name AS cliente,b.owner AS remitente,b.item AS detalle,b.cop AS valor,
               CASE WHEN b.confirmed IS NULL THEN 'Por confirmar' ELSE 'Confirmado' END AS estado,
               b.confirmed AS fecha, 'LIVE' AS origen
        FROM bags b WHERE b.tenant=:tenant AND (:role='supervisor' OR b.owner IN (SELECT sender FROM visible))
        UNION ALL
        SELECT 'panel:' || o.order_id,'Panel #' || o.order_id,o.name,o.sender,o.items,o.amount,
            COALESCE((SELECT CASE WHEN p.kind='compra_pagada' THEN 'Pago verificado' ELSE 'Flete pagado' END
            FROM verified_panel_payments p WHERE p.tenant=o.tenant AND p.order_id=o.order_id
            ORDER BY p.day DESC LIMIT 1),'Creado en el panel'),o.recorded,'Chat'
        FROM crm_orders o WHERE o.tenant=:tenant AND o.sender IN (SELECT sender FROM visible)
    )
"""


def scope(tenant, identity, **params):
    return {"tenant": tenant, "role": identity["role"], "user": identity["username"], **params}


def record_order(db, tenant, sender, order_id, sale):
    lines = sale["lineas"]
    items = ", ".join(f"{line['cantidad']} × {line['sku']}" for line in lines)
    total = sum(line["cantidad"] * line["precio"] for line in lines)
    db.execute("INSERT OR IGNORE INTO crm_orders VALUES(?,?,?,?,?,?,?)",
               (tenant, order_id, sender, sale["nombre"], items, total, now()))


def orders_for(db, tenant, identity, *, sender=None, key=None):
    return [dict(row) for row in db.execute(VISIBLE_ORDERS + """
        SELECT * FROM orders
        WHERE (:sender IS NULL OR remitente=:sender) AND (:key IS NULL OR clave=:key)
        ORDER BY fecha DESC NULLS LAST,pedido LIMIT 200
    """, scope(tenant, identity, sender=sender, key=key))]


def order_detail(db, tenant, identity, key):
    if not isinstance(key, str) or not key or len(key) > 120:
        raise ValueError("Pedido inválido")
    matches = orders_for(db, tenant, identity, key=key)
    if not matches:
        return None
    order = matches[0]
    origin, identifier = key.split(":", 1)
    if origin == "live":
        address = db.execute("SELECT municipality FROM order_details WHERE tenant=? AND bag=?",
                             (tenant, identifier)).fetchone()
        order["municipio"] = address["municipality"] if address else None
    else:
        payment = db.execute("""
            SELECT day AS fecha,channel AS canal,location AS sede,goods AS prendas,
                   freight AS flete,cash_on_delivery AS recaudo
            FROM verified_panel_payments WHERE tenant=? AND order_id=? ORDER BY day DESC LIMIT 1
        """, (tenant, identifier)).fetchone()
        order["pago"] = dict(payment) if payment else None
    return order


def workspace(db, tenant, identity):
    contacts = [dict(row) for row in db.execute(CONTACT_SCOPE + f"""
        SELECT v.sender AS remitente,
            COALESCE(p.name,
              (SELECT o.name FROM crm_orders o WHERE o.tenant=:tenant AND o.sender=v.sender
                ORDER BY o.recorded DESC,o.order_id DESC LIMIT 1),
              (SELECT b.name FROM bags b WHERE b.tenant=:tenant AND b.owner=v.sender ORDER BY b.id LIMIT 1)
            ) AS nombre,
            COALESCE(p.label,'') AS etiqueta, COALESCE(c.stage,'idle') AS estado,
            h.recorded AS actividad, h.body AS mensaje,
            COALESCE(i.pinned,0) AS fijada,
            COALESCE(i.archived_through >= ({MESSAGE_WATERMARK}),0) AS archivada,
            COALESCE(i.marked_unread,0) OR ({MESSAGE_WATERMARK}) > COALESCE(i.read_through,'') AS no_leida,
            EXISTS(SELECT 1 FROM sale_cart_lines l WHERE l.tenant=:tenant AND l.sender=v.sender) AS carrito
        FROM visible v LEFT JOIN crm_profiles p ON p.tenant=:tenant AND p.sender=v.sender
        LEFT JOIN chats c ON c.tenant=:tenant AND c.sender=v.sender
        LEFT JOIN staff_inbox_preferences i ON i.tenant=:tenant AND i.sender=v.sender AND i.username=:user
        LEFT JOIN conversation_history h ON h.seq=(
            SELECT seq FROM conversation_history WHERE tenant=:tenant AND sender=v.sender
              AND author='cliente' AND recorded>=:cutoff ORDER BY seq DESC LIMIT 1
        )
        ORDER BY fijada DESC,actividad DESC NULLS LAST,nombre,v.sender LIMIT 200
    """, scope(tenant, identity, cutoff=now()-history.RETENTION))]
    contacts_by_sender = {item["remitente"]: item for item in contacts}
    for item in contacts:
        item["etiquetas"] = [item["etiqueta"]] if item["etiqueta"] else []
    for row in db.execute(CONTACT_SCOPE + """
        SELECT sender,label FROM crm_contact_labels JOIN visible USING (sender)
        WHERE tenant=:tenant ORDER BY label COLLATE NOCASE
    """, scope(tenant, identity)):
        item = contacts_by_sender.get(row["sender"])
        if item and row["label"].casefold() != item["etiqueta"].casefold():
            item["etiquetas"].append(row["label"])
    return {
        "clientes": contacts, "pedidos": orders_for(db, tenant, identity),
        "total_clientes": db.execute(CONTACT_SCOPE + "SELECT count(*) FROM visible", scope(tenant, identity)).fetchone()[0],
        "total_carritos": db.execute(CONTACT_SCOPE + """
            SELECT count(*) FROM visible WHERE EXISTS (
                SELECT 1 FROM sale_cart_lines WHERE tenant=:tenant AND sale_cart_lines.sender=visible.sender)
        """, scope(tenant, identity)).fetchone()[0],
        "total_pedidos": db.execute(VISIBLE_ORDERS + "SELECT count(*) FROM orders", scope(tenant, identity)).fetchone()[0],
    }


def contact_access(db, tenant, identity, sender):
    return db.execute(CONTACT_SCOPE + "SELECT 1 FROM visible WHERE sender=:sender",
                      scope(tenant, identity, sender=sender)).fetchone() is not None


def contact_detail(db, tenant, sender):
    lines = sales.cart_lines(db, tenant, sender)
    return {"mensajes": history.messages(db, tenant, sender),
            "carrito": sales.review_cart(db, tenant, lines) if lines else None}


def change_inbox_preference(db, tenant, username, sender, action):
    changes = {
        "fijar": "pinned=1", "desfijar": "pinned=0", "archivar": "archived_through=:watermark",
        "desarchivar": "archived_through=NULL", "no_leida": "marked_unread=1",
        "leida": "read_through=:watermark, marked_unread=0",
    }
    if not isinstance(action, str) or action not in changes:
        raise ValueError("Acción de bandeja inválida")
    params = {"tenant": tenant, "username": username, "sender": sender}
    if action in {"archivar", "leida"}:
        last = db.execute(f"""SELECT {MESSAGE_WATERMARK} FROM conversation_history h
            WHERE tenant=? AND sender=? AND author='cliente' AND recorded>=? ORDER BY seq DESC LIMIT 1
        """, (tenant, sender, now() - history.RETENTION)).fetchone()
        params["watermark"] = last[0] if last else ""
    db.execute("""
        INSERT OR IGNORE INTO staff_inbox_preferences(tenant,username,sender) VALUES(:tenant,:username,:sender)
    """, params)
    db.execute(f"""UPDATE staff_inbox_preferences SET {changes[action]}
        WHERE tenant=:tenant AND username=:username AND sender=:sender
    """, params)


def save_profile(db, tenant, sender, name, label):
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 80
            or not isinstance(label, str) or len(label.strip()) > 40
            or not name.strip().isprintable() or (label.strip() and not label.strip().isprintable())):
        raise ValueError("Ficha de cliente inválida")
    db.execute("""
        INSERT INTO crm_profiles VALUES(?,?,?,?)
        ON CONFLICT(tenant,sender) DO UPDATE SET name=excluded.name,label=excluded.label
    """, (tenant, sender, name.strip(), label.strip()))


def change_contact_label(db, tenant, sender, label, action):
    if not isinstance(label, str) or not 1 <= len(label.strip()) <= 40 or not label.strip().isprintable():
        raise ValueError("Etiqueta inválida")
    label = label.strip()
    profile = db.execute("SELECT label FROM crm_profiles WHERE tenant=? AND sender=?", (tenant, sender)).fetchone()
    matches_profile = profile and profile["label"].casefold() == label.casefold()
    existing = [row["label"] for row in db.execute("SELECT label FROM crm_contact_labels WHERE tenant=? AND sender=?",
                                                    (tenant, sender)) if row["label"].casefold() == label.casefold()]
    if action == "agregar":
        if not matches_profile and not existing:
            db.execute("INSERT INTO crm_contact_labels VALUES(?,?,?)", (tenant, sender, label))
    elif action == "quitar":
        if matches_profile:
            db.execute("UPDATE crm_profiles SET label='' WHERE tenant=? AND sender=?", (tenant, sender))
        db.executemany("DELETE FROM crm_contact_labels WHERE tenant=? AND sender=? AND label=?",
                       ((tenant, sender, value) for value in existing))
    else:
        raise ValueError("Acción de etiqueta inválida")
