import hashlib
import hmac
import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .conversation import CODE, CONFIRM, GREETING, NAME, ORDER, SALE, normalize, respond
from .store import now


PHONE = re.compile(r"[1-9][0-9]{6,14}")
STATUSES = {"sent", "delivered", "read", "failed", "deleted"}


def signature(secret, raw):
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def events(payload, waba, number):
    if payload.get("object") != "whatsapp_business_account":
        return
    for entry in payload.get("entry", []):
        if entry.get("id") != waba:
            continue
        for change in entry.get("changes", []):
            if change.get("field") != "messages":
                continue
            value = change["value"]
            if value.get("metadata", {}).get("phone_number_id") != number:
                continue
            for message in value.get("messages", []):
                if message.get("type") != "text" or not PHONE.fullmatch(message.get("from", "")):
                    continue
                key, body = message["id"], message["text"]["body"]
                if isinstance(key, str) and 0 < len(key) <= 256 and isinstance(body, str) and body.strip():
                    yield ("message:" + key, message["from"], body[:2048], "message", "queued")
            for status in value.get("statuses", []):
                key, state = status["id"], status["status"]
                if isinstance(key, str) and 0 < len(key) <= 256 and state in STATUSES:
                    yield ("status:" + key + ":" + state, None, None, state, "done")


def enqueue(store, tenant, batch):
    with store.transaction() as db:
        db.executemany("""
            INSERT OR IGNORE INTO events(tenant,key,sender,body,kind,state) VALUES(?,?,?,?,?,?)
        """, [(tenant, *event) for event in batch])


def next_event(db, tenant):
    return db.execute("""
        SELECT * FROM events WHERE tenant=? AND state='queued' AND due<=?
        AND sender NOT IN (
            SELECT older.sender FROM events older
            WHERE older.tenant=events.tenant AND older.state='queued' AND older.seq<events.seq
        ) ORDER BY seq LIMIT 1
    """, (tenant, now())).fetchone()


def classify_event(store, tenant, event, classifier):
    text = normalize(event["body"])
    if (len(text) > 280 or any(char.isdigit() for char in text)
            or CODE.search(text) or NAME.search(text) or ORDER.search(text)
            or SALE.search(text) or CONFIRM.fullmatch(text) or text in GREETING):
        return None
    with store.transaction() as db:
        paused = db.execute("SELECT 1 FROM settings WHERE tenant=? AND paused=1", (tenant,)).fetchone()
        chat = db.execute("SELECT stage FROM chats WHERE tenant=? AND sender=?",
                          (tenant, event["sender"])).fetchone()
    if paused or (chat and chat["stage"] != "idle"):
        return None
    return classifier.classify(event["body"])


def process_one(store, tenant, simulated, classifier=None):
    # El servicio tiene un solo trabajador. La consulta externa queda fuera de la transacción.
    with store.transaction() as db:
        event = next_event(db, tenant)
    if event is None:
        return False
    hint = classify_event(store, tenant, event, classifier) if classifier else None
    with store.transaction() as db:
        db.execute("SAVEPOINT conversation")
        try:
            answer = respond(store, db, tenant, event["sender"], event["body"], hint)
        except Exception:
            db.execute("ROLLBACK TO conversation")
            attempts = event["attempts"] + 1
            if attempts >= 3:
                db.execute("""
                    UPDATE events SET state='failed',body=NULL,sender=NULL,attempts=? WHERE seq=?
                """, (attempts, event["seq"]))
                db.execute("""
                    INSERT INTO chats(tenant,sender,stage) VALUES(?,?,'team')
                    ON CONFLICT(tenant,sender) DO UPDATE SET stage='team',shared=NULL,candidate=NULL
                """, (tenant, event["sender"]))
                store.record(db, tenant, "procesamiento_fallido")
            else:
                db.execute("UPDATE events SET attempts=?,due=? WHERE seq=?",
                           (attempts, now() + 2 ** attempts, event["seq"]))
                store.record(db, tenant, "reintento_procesamiento")
            return True
        if answer:
            db.execute("INSERT INTO outbound(event,tenant,sender,body,state) VALUES(?,?,?,?,?)",
                       (event["seq"], tenant, event["sender"], answer, "fake" if simulated else "pending"))
        db.execute("UPDATE events SET state='done',body=NULL,sender=NULL WHERE seq=?", (event["seq"],))
        return True


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


class MetaTestSender:
    def __init__(self, version, number, access_token, recipients):
        self.url = f"https://graph.facebook.com/{version}/{number}/messages"
        self.token = access_token
        self.recipients = recipients

    def send(self, sender, body):
        if sender not in self.recipients:
            return "blocked", None
        # Los enlaces son de un solo propósito. Evitar que el proveedor los previsualice.
        payload = {"messaging_product": "whatsapp", "to": sender, "type": "text",
                   "text": {"body": body, "preview_url": False}}
        request = Request(self.url, data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json",
                                   "Authorization": "Bearer " + self.token})
        try:
            with build_opener(NoRedirect).open(request, timeout=8) as response:
                identifier = json.load(response)["messages"][0]["id"]
                return ("sent", identifier) if isinstance(identifier, str) and identifier else ("uncertain", None)
        except HTTPError as error:
            if error.code == 429:
                return "retry", None
            return ("failed" if 400 <= error.code < 500 else "uncertain"), None
        except (URLError, OSError, ValueError, TypeError, KeyError, IndexError):
            return "uncertain", None


def send_one(store, tenant, sender):
    with store.transaction() as db:
        job = db.execute("""
            SELECT outbound.*,COALESCE(settings.paused,0) AS paused FROM outbound
            LEFT JOIN settings USING(tenant)
            WHERE outbound.tenant=? AND state='pending' AND due<=?
            AND NOT EXISTS (
                SELECT 1 FROM outbound older WHERE older.tenant=outbound.tenant
                  AND older.sender=outbound.sender AND older.state IN ('pending','sending')
                  AND older.event<outbound.event
            ) ORDER BY event LIMIT 1
        """, (tenant, now())).fetchone()
        if job is None:
            return False
        if job["paused"]:
            db.execute("UPDATE outbound SET state='blocked',body='' WHERE event=?", (job["event"],))
            store.record(db, tenant, "salida_pausada")
            return True
        db.execute("UPDATE outbound SET state='sending',attempts=attempts+1 WHERE event=?", (job["event"],))
    state, provider = sender.send(job["sender"], job["body"])
    with store.transaction() as db:
        attempt = job["attempts"] + 1
        if state == "retry" and attempt < 3:
            db.execute("UPDATE outbound SET state='pending',due=? WHERE event=?",
                       (now() + 15 * 2 ** attempt, job["event"]))
        else:
            state = "failed" if state == "retry" else state
            db.execute("UPDATE outbound SET state=?,provider=?,body='' WHERE event=?",
                       (state, provider, job["event"]))
        store.record(db, tenant, "meta_" + state)
        if state in {"failed", "uncertain", "blocked"}:
            db.execute("""
                UPDATE chats SET stage='team',candidate=NULL,shared=NULL WHERE tenant=? AND sender=?
            """, (tenant, job["sender"]))
            db.execute("""
                UPDATE outbound SET state='blocked',body=''
                WHERE tenant=? AND sender=? AND state='pending'
            """, (tenant, job["sender"]))
    return True


def recover_outbound(store, tenant):
    with store.transaction() as db:
        ambiguous = db.execute("SELECT sender FROM outbound WHERE tenant=? AND state='sending'",
                               (tenant,)).fetchall()
        for job in ambiguous:
            db.execute("UPDATE outbound SET state='uncertain',body='' WHERE tenant=? AND sender=? AND state='sending'",
                       (tenant, job["sender"]))
            db.execute("UPDATE outbound SET state='blocked',body='' WHERE tenant=? AND sender=? AND state='pending'",
                       (tenant, job["sender"]))
            db.execute("UPDATE chats SET stage='team',candidate=NULL,shared=NULL WHERE tenant=? AND sender=?",
                       (tenant, job["sender"]))
            store.record(db, tenant, "meta_envio_interrumpido")
