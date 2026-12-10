"""Historial acotado para el entorno de atención ficticio."""
import re

from .store import now

WEB_SENDER = re.compile(r"web:[a-f0-9]{64}")
RETENTION = 7 * 86400
LIMIT = 40
MESSAGE_ID = re.compile(r"[0-9]{1,19}:[0-9]{1,19}")
PRIVATE_ORDER = re.compile(r"/confirmar[#/?]|\bMOM-[A-Z0-9]{4}-[A-Z0-9]{8}\b|\b(?:[A-Z0-9]{4}-){2}[A-Z0-9]{4}\b", re.I)
FORWARDED = "reenviado"
DELIVERY_STATE = """CASE WHEN o.state='sent' AND o.provider IS NOT NULL THEN
    CASE
        WHEN EXISTS (SELECT 1 FROM events WHERE tenant=o.tenant AND key='status:' || o.provider || ':read') THEN 'read'
        WHEN EXISTS (SELECT 1 FROM events WHERE tenant=o.tenant AND key='status:' || o.provider || ':delivered') THEN 'delivered'
        WHEN EXISTS (SELECT 1 FROM events WHERE tenant=o.tenant AND key='status:' || o.provider || ':failed') THEN 'failed'
        ELSE 'sent'
    END ELSE o.state END"""


def append(db, tenant, sender, author, body, reference=None, attachment=None, provider_id=None, delivery_event=None):
    current = now()
    cutoff = current - RETENTION
    for table in ("conversation_history", "chat_attachments", "staff_message_stars"):
        db.execute(f"DELETE FROM {table} WHERE tenant=? AND recorded<?", (tenant, cutoff))
    db.execute("""INSERT INTO conversation_history(tenant,sender,author,body,recorded,reference,attachment,provider_id,delivery_event)
        VALUES(?,?,?,?,?,?,?,?,?)""", (tenant, sender, author, body, current, reference, attachment, provider_id, delivery_event))
    db.execute("""
        DELETE FROM conversation_history WHERE tenant=? AND sender=? AND seq NOT IN
        (SELECT seq FROM conversation_history WHERE tenant=? AND sender=? ORDER BY seq DESC LIMIT ?)
    """, (tenant, sender, tenant, sender, LIMIT))
    db.execute("""DELETE FROM chat_attachments WHERE tenant=? AND sender=? AND id NOT IN (
        SELECT attachment FROM conversation_history WHERE tenant=? AND sender=? AND attachment IS NOT NULL
        UNION ALL SELECT attachment FROM outbound WHERE tenant=? AND sender=? AND attachment IS NOT NULL
                  AND state IN ('pending','sending'))
    """, (tenant, sender, tenant, sender, tenant, sender))
    db.execute("""DELETE FROM staff_message_stars WHERE tenant=? AND sender=? AND message_id NOT IN (
        SELECT printf('%d:%d',recorded,seq) FROM conversation_history WHERE tenant=? AND sender=?)
    """, (tenant, sender, tenant, sender))


def messages(db, tenant, sender):
    entries = [dict(row) for row in db.execute(f"""
        SELECT printf('%d:%d',h.recorded,h.seq) AS id, h.author AS autor, h.body AS mensaje,
               h.recorded AS fecha, h.reference, a.id AS file_id, a.name AS file_name,
               a.mime AS file_mime, length(a.content) AS file_size, ({DELIVERY_STATE}) AS delivery_state
        FROM conversation_history h LEFT JOIN chat_attachments a ON a.tenant=h.tenant AND a.id=h.attachment
        LEFT JOIN outbound o ON o.tenant=h.tenant AND o.sender=h.sender AND o.event=h.delivery_event
        WHERE h.tenant=? AND h.sender=? AND h.recorded>=? ORDER BY h.seq
    """, (tenant, sender, now() - RETENTION))]
    by_id = {entry["id"]: entry for entry in entries}
    for entry in entries:
        state = entry.pop("delivery_state")
        if state:
            entry["entrega"] = state
        identifier, name, mime, size = (entry.pop("file_" + field) for field in ("id", "name", "mime", "size"))
        if identifier:
            entry["adjunto"] = {"id": identifier, "nombre": name, "mime": mime, "bytes": size}
    for entry in entries:
        reference = entry.pop("reference")
        if reference == FORWARDED:
            entry["reenviado"] = True
        elif reference:
            original = by_id.get(reference)
            entry["cita"] = {"id": reference}
            if original:
                text = original["mensaje"] or original.get("adjunto", {}).get("nombre", "")
                entry["cita"].update(autor=original["autor"], mensaje=excerpt(text))
    return entries


def find_message(db, tenant, sender, reference):
    if not isinstance(reference, str) or not MESSAGE_ID.fullmatch(reference):
        raise ValueError("Mensaje inválido")
    recorded, seq = reference.split(":")
    return db.execute("""
        SELECT author,body,attachment,recorded,provider_id FROM conversation_history
        WHERE tenant=? AND sender=? AND recorded=? AND seq=? AND recorded>=?
    """, (tenant, sender, recorded, seq, now() - RETENTION)).fetchone()


def starred(db, tenant, username, sender):
    return {row[0] for row in db.execute("""SELECT message_id FROM staff_message_stars
        WHERE tenant=? AND username=? AND sender=? AND recorded>=?
    """, (tenant, username, sender, now() - RETENTION))}


def change_star(db, tenant, username, sender, reference, value):
    if type(value) is not bool:
        raise ValueError("Valor inválido")
    original = find_message(db, tenant, sender, reference)
    if original is None:
        return False
    key = (tenant, username, sender, reference)
    if value:
        db.execute("INSERT OR IGNORE INTO staff_message_stars VALUES(?,?,?,?,?)", (*key, original["recorded"]))
    else:
        db.execute("DELETE FROM staff_message_stars WHERE tenant=? AND username=? AND sender=? AND message_id=?", key)
    return True


def excerpt(body, limit=200):
    return body if len(body) <= limit else body[:limit-1].rstrip() + "…"
