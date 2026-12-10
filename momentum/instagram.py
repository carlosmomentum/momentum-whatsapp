"""Signed Instagram webhook ingestion for the isolated simulation."""
import re

from .conversation import message_words
from .social_delivery import WINDOW, scoped_sender
from .store import now

ACCOUNT_ID = re.compile(r"[0-9]{1,32}")
EVENT_ID = re.compile(r"[A-Za-z0-9_.:-]{1,180}")
SENDER = re.compile(r"(?:ig|fb):[a-f0-9]{64}")
RETENTION = 7 * 86400


def _objects(value):
    return (item for item in value if isinstance(item, dict)) if isinstance(value, list) else ()


def _subdict(obj, field):
    child = obj.get(field)
    return child if isinstance(child, dict) else {}


def ingest(store, tenant, account, payload, *, platform="instagram", test_recipient=None):
    prefix = "ig" if platform == "instagram" else "fb"
    if not isinstance(payload, dict) or payload.get("object") != ("instagram" if prefix == "ig" else "page"):
        return 0
    received = 0
    with store.transaction() as db:
        for entry in _objects(payload.get("entry")):
            if entry.get("id") != account:
                continue
            for item in _objects(entry.get("messaging")):
                origin = _subdict(item, "sender").get("id")
                if (_subdict(item, "recipient").get("id") != account or origin == account
                        or not isinstance(origin, str) or not ACCOUNT_ID.fullmatch(origin)):
                    continue
                current = now()
                timestamp = item.get("timestamp")
                valid_time = type(timestamp) is int and (current-WINDOW)*1000 < timestamp <= current*1000+999
                if test_recipient and (origin != test_recipient or not valid_time):
                    continue
                message = _subdict(item, "message")
                mid, text = message.get("mid"), message.get("text")
                if (message.get("is_echo") or not isinstance(mid, str) or not EVENT_ID.fullmatch(mid)
                        or not isinstance(text, str) or not text.strip()):
                    continue
                sender = scoped_sender(store.secret, tenant, platform, account, origin)
                inserted = db.execute("""
                    INSERT OR IGNORE INTO events(tenant,key,sender,body,kind,state)
                    VALUES(?,?,?,?,?,'queued')
                """, (tenant, f"{prefix}:{account}:{mid}", sender, text.strip()[:1000], platform)).rowcount
                received += inserted
                if inserted and valid_time:
                    db.execute("""
                        INSERT INTO social_reply_windows VALUES(?,?,?)
                        ON CONFLICT(tenant,sender) DO UPDATE SET received_at=MAX(received_at,excluded.received_at)
                    """, (tenant, sender, timestamp // 1000))

            if prefix != "ig":
                continue
            db.execute("DELETE FROM instagram_comment_drafts WHERE tenant=? AND recorded<?",
                       (tenant, now() - RETENTION))
            for change in _objects(entry.get("changes")):
                if change.get("field") != "comments":
                    continue
                value = _subdict(change, "value")
                comment = value.get("id")
                text = value.get("text")
                if (_subdict(value, "from").get("id") == account
                        or not isinstance(comment, str) or not EVENT_ID.fullmatch(comment)
                        or not isinstance(text, str) or not text.strip()):
                    continue
                if not db.execute("""
                    INSERT OR IGNORE INTO events(tenant,key,kind,state)
                    VALUES(?,?,'instagram_comment','done')
                """, (tenant, f"ig-comment:{account}:{comment}")).rowcount:
                    continue
                text = text.strip()[:1000]
                received += db.execute("""
                    INSERT OR IGNORE INTO instagram_comment_drafts
                    (tenant,comment,original,draft,state,recorded) VALUES(?,?,?,?,'pendiente',?)
                """, (tenant, f"{account}:{comment}", text, draft_reply(text), now())).rowcount
    return received


def draft_reply(text):
    words = message_words(text)
    if re.search(r"\b(?:pedido|envio|pago|guia|reclamo|devolucion)\b", words):
        return "Escríbenos por mensaje directo y revisamos tu caso por privado."
    if re.search(r"\b(?:precio|precios|talla|tallas|catalogo|disponible)\b", words):
        return "Escríbenos por mensaje directo y te ayudamos con precios, tallas y disponibilidad."
    return "Gracias por escribirnos. Si tienes alguna pregunta, podemos ayudarte por mensaje directo."


def comments(db, tenant):
    return [dict(row) for row in db.execute("""
        SELECT comment AS comentario, original, draft AS borrador, state AS estado, reviewed_by AS revisado_por
        FROM instagram_comment_drafts WHERE tenant=? AND recorded>=?
        ORDER BY CASE WHEN state='pendiente' THEN 0 ELSE 1 END, recorded DESC, comment LIMIT 50
    """, (tenant, now() - RETENTION))]


def review(db, tenant, comment, decision, draft, actor):
    return db.execute("""
        UPDATE instagram_comment_drafts SET state=?,draft=?,reviewed_by=?
        WHERE tenant=? AND comment=? AND state='pendiente' AND recorded>=?
    """, (decision, draft, actor, tenant, comment, now() - RETENTION)).rowcount == 1
