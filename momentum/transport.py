import hashlib
import hmac
import json
import re
import secrets
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .conversation import (ADVISOR, CODE, CONFIRM, GREETING, NAME, ORDER, POST_SALE, SALE, TRACKING, VIDEO_CAPTION,
                           message_words, normalize, requests_order, respond)
from . import attachments, history, outreach, reports, sales
from .catalog import parse_filters, source_managed
from .crm import record_order
from .media import GarmentReference, MEDIA_ID, TYPES as MEDIA_TYPES
from .panel import SaleTemporarilyUnavailable
from .social_delivery import WINDOW, window_deadline, window_open
from .store import now


PHONE = re.compile(r"[1-9][0-9]{6,14}")
STATUSES = {"sent", "delivered", "read", "failed", "deleted"}
REFERENCE_VIDEO = re.compile(
    r"(?:quiero ver|enviame|mandame) el video de (?:la referencia )?([a-z0-9_-]{1,80})", re.ASCII
)


def requested_video(db, tenant, event, general_video):
    if event["kind"] != "message":
        return None, None
    words = normalize(event["body"]).strip(" .!?¿¡")
    if message_words(event["body"]) in {"quiero ver el video", "enviame el video", "mandame el video"}:
        return (general_video, VIDEO_CAPTION) if general_video else (None, "Por ahora no tengo un video general disponible.")
    match = REFERENCE_VIDEO.fullmatch(words)
    if match:
        reference = match[1]
    elif message_words(event["body"]) in {"video de esta prenda", "enviame el video de esta prenda",
                                        "quiero ver el video de esa prenda"}:
        context = db.execute("""
            SELECT CASE WHEN chats.stage='media_reference' THEN chats.candidate ELSE ref.reference END AS reference
            FROM chats LEFT JOIN sale_drafts draft USING(tenant,sender)
            LEFT JOIN catalog_references ref ON ref.tenant=chats.tenant AND ref.sku=draft.sku
            WHERE chats.tenant=? AND chats.sender=? AND chats.stage IN ('media_reference','sale_offer')
        """, (tenant, event["sender"])).fetchone()
        if not context or not context["reference"]:
            return None, "Decime la referencia de la prenda para buscar su video."
        reference = context["reference"]
    else:
        return None, None
    row = db.execute("SELECT media_id FROM catalog_videos WHERE tenant=? AND reference=?",
                     (tenant, reference.upper())).fetchone()
    if row:
        return row["media_id"], VIDEO_CAPTION
    return None, "Por ahora no tengo un video para esa referencia."


def signature(secret, raw):
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def events(payload, waba, number, media_enabled=False, observed=None, *, require_recent=False):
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
                if not PHONE.fullmatch(message.get("from", "")):
                    continue
                key, kind = message.get("id"), message.get("type")
                if not isinstance(key, str) or not 0 < len(key) <= 256:
                    continue
                timestamp = message.get("timestamp")
                epoch = int(timestamp) if isinstance(timestamp, str) and re.fullmatch(r"[0-9]{1,12}", timestamp) else 0
                received_recently = now() - WINDOW < epoch <= now()
                if require_recent and not received_recently:
                    continue
                if observed is not None and received_recently:
                    sender = message["from"]
                    observed[sender] = max(observed.get(sender, 0), epoch)
                if kind == "text":
                    body = message["text"]["body"]
                    if isinstance(body, str) and body.strip():
                        yield ("message:" + key, message["from"], body[:2048], "message", "queued")
                elif media_enabled and kind in {"audio", "image"}:
                    identifier = message.get(kind, {}).get("id")
                    if isinstance(identifier, str) and MEDIA_ID.fullmatch(identifier):
                        caption = message[kind].get("caption")
                        body = (json.dumps([identifier, caption[:2048]]) if kind == "image"
                                and isinstance(caption, str) and caption.strip() else identifier)
                        yield ("message:" + key, message["from"], body, kind, "queued")
            for status in value.get("statuses", []):
                key, state = status["id"], status["status"]
                if isinstance(key, str) and 0 < len(key) <= 256 and state in STATUSES:
                    yield ("status:" + key + ":" + state, None, None, state, "done")


def enqueue(store, tenant, batch, observed=None):
    with store.transaction() as db:
        db.executemany("""
            INSERT OR IGNORE INTO events(tenant,key,sender,body,kind,state) VALUES(?,?,?,?,?,?)
        """, [(tenant, *event) for event in batch])
        if observed:
            db.executemany("""INSERT INTO social_reply_windows VALUES(?,?,?)
                ON CONFLICT(tenant,sender) DO UPDATE SET received_at=max(received_at,excluded.received_at)
            """, ((tenant, sender, received_at) for sender, received_at in observed.items()))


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


def process_one(store, tenant, simulated, classifier=None, panel=None, keep_history=False, media=None, video=None,
                social_senders=None, *, effi_inventory=None, stock_lookup=None):
    # El servicio tiene un solo trabajador. La consulta externa queda fuera de la transacción.
    with store.transaction() as db:
        event = next_event(db, tenant)
        approved_video, video_reply = requested_video(db, tenant, event, video) if event is not None else (None, None)
        lookup = False
        name = None
        status_lookup = False
        confirmation_lookup = False
        resume_candidate = None
        sale = None
        stock_sku = None
        stock_article = None
        pilot_catalog = False
        conversation_open = event is not None and (simulated or window_open(db, tenant, event["sender"]))
        panel_ready = panel is not None and conversation_open
        if stock_lookup and conversation_open and event["kind"] == "message":
            words = message_words(event["body"])
            code = sales.PRODUCT_CODE.fullmatch(words)
            article = re.fullmatch(r"(?:articulo|inventario de articulo) ([1-9][0-9]{0,14})", words)
            if article or (code and code[1] == "sku" and code[3] is None):
                blocked = db.execute("""
                    SELECT 1 FROM settings WHERE tenant=? AND paused=1
                    UNION ALL SELECT 1 FROM chats WHERE tenant=? AND sender=? AND stage IN ('team','panel_resume')
                """, (tenant, tenant, event["sender"])).fetchone()
                if blocked is None:
                    if article:
                        stock_article = article[1]
                    else:
                        stock_sku = code[2].upper()
        if panel_ready and not simulated:
            pilot_catalog = bool(panel.sale_secret and not source_managed(db, tenant))
        if panel_ready and event["kind"] in {"message", "instagram", "facebook", "web", "panel_resume"}:
            chat = db.execute("SELECT stage,candidate FROM chats WHERE tenant=? AND sender=?",
                              (tenant, event["sender"])).fetchone()
            paused = db.execute("SELECT 1 FROM settings WHERE tenant=? AND paused=1",
                                (tenant,)).fetchone()
            stage = chat["stage"] if chat else "idle"
            msg = message_words(event["body"])
            confirmation_lookup = (not paused and stage not in {"team", "panel_resume"}
                                   and msg in sales.RECOVER_CONFIRMATION)
            if (not paused and effi_inventory is None and (simulated or pilot_catalog) and stage == "sale_name"
                    and not confirmation_lookup and not video_reply
                    and msg not in sales.DECLINE | sales.VIEW_CART | sales.ADD_MORE | sales.CLOSE_CART
                    and msg != sales.REFRESH_PRICES and not sales.PRODUCT_CODE.fullmatch(msg)
                    and not sales.CART_QUANTITY.fullmatch(msg) and not sales.SIZE_OPTIONS.fullmatch(msg)
                    and not msg.startswith("quitar ") and not sales.CATALOG_REQUEST.search(msg)
                    and not ADVISOR.search(msg) and not POST_SALE.search(msg) and not TRACKING.search(msg)):
                sale = sales.prepare(db, tenant, event["sender"], event["body"])
            from_whatsapp = event["kind"] == "message"
            status_lookup = bool(event["kind"] != "panel_resume" and not paused
                                 and (stage in {"idle", "offered", "clarify", "catalog_size"} or stage.startswith("sale_"))
                                 and TRACKING.search(msg) and not ADVISOR.search(msg) and not POST_SALE.search(msg))
            if stage == "panel_resume" and event["kind"] == "panel_resume":
                candidate = chat["candidate"]
                if candidate and candidate.isdecimal():
                    resume_candidate = int(candidate)
            if not paused and stage == "panel_name" and not ADVISOR.search(msg) and not POST_SALE.search(msg):
                explicit = NAME.search(normalize(event["body"]))
                proposed = explicit[1] if explicit else normalize(event["body"])
                if 2 <= len(proposed) <= 100 and all(c.isalpha() or c in " -" for c in proposed):
                    name = proposed
            lookup = (from_whatsapp and not paused and stage in {"idle", "clarify", "offered", "catalog_size"}
                      and requests_order(msg, stage) and not POST_SALE.search(msg)
                      and not ADVISOR.search(msg) and not status_lookup)
    if event is None:
        return False
    media_result = None
    captured = None
    caption = ""
    if media and event["kind"] in {"audio", "image"}:
        with store.transaction() as db:
            blocked = db.execute("SELECT 1 FROM settings WHERE tenant=? AND paused=1", (tenant,)).fetchone()
            active = db.execute("SELECT 1 FROM chats WHERE tenant=? AND sender=? AND stage='team'",
                                (tenant, event["sender"])).fetchone()
        identifier = event["body"]
        if event["kind"] == "image" and identifier.startswith("["):
            identifier, caption = json.loads(identifier)
        if not simulated and keep_history:
            downloaded = media.fetch(event["kind"], identifier)
            if downloaded:
                data, mime = downloaded
                kind = event["kind"]
                if attachments.matches_format(data, mime):
                    stem = "nota-de-voz" if kind == "audio" else "imagen-recibida"
                    captured = (stem + "." + MEDIA_TYPES[kind][mime], mime, data)
                    if not blocked and not active:
                        media_result = (kind, media.interpret(kind, data, mime))
            if not blocked and not active and media_result is None:
                media_result = (event["kind"], None)
        elif not blocked and not active:
            media_result = (event["kind"], media.analyze(event["kind"], identifier))
    panel_result = None
    order_id = None
    if sale is not None:
        try:
            if sale:
                invitation, order_id = panel.create_sale_record(sale)
                panel_result = ("sale", invitation)
            else:
                panel_result = ("sale_unavailable", None)
        except SaleTemporarilyUnavailable:
            attempt = event["attempts"] + 1
            if attempt < 3:
                with store.transaction() as db:
                    db.execute("UPDATE events SET attempts=?,due=? WHERE seq=?",
                               (attempt, now() + 15 * 2 ** attempt, event["seq"]))
                    store.record(db, tenant, "venta_panel_reintento_programado")
                return True
            panel_result = ("sale", "")
    elif confirmation_lookup:
        panel_result = ("confirmacion_reenviada", panel.recover_confirmation(event["sender"]))
    elif resume_candidate is not None:
        invitation = panel.invitation(event["sender"], expected_order=resume_candidate) if not paused else ""
        panel_result = ("resume_send", invitation) if invitation else ("resume_hold", resume_candidate)
    elif status_lookup:
        panel_result = ("status", panel.status(event["sender"]))
    elif lookup:
        invitation = panel.invitation(event["sender"])
        if invitation is None:
            explicit = NAME.search(normalize(event["body"]))
            panel_result = ("review", panel.candidate(explicit[1])) if explicit else ("ask_name", None)
        else:
            panel_result = ("send", invitation) if invitation else ("review", None)
    elif name:
        panel_result = ("review", panel.candidate(name))
    if stock_lookup and conversation_open and media_result:
        _, reference = media_result
        if isinstance(reference, GarmentReference):
            size = parse_filters(message_words(caption)).size
            stock_article = reference.articles_by_size.get(size)
    stock_reply = stock_lookup(stock_article, by_id=True) if stock_article is not None else (
        stock_lookup(stock_sku) if stock_sku is not None else None)
    hint = (classify_event(store, tenant, event, classifier)
            if classifier and panel_result is None and stock_reply is None and event["kind"] == "message" else None)
    with store.transaction() as db:
        db.execute("SAVEPOINT conversation")
        try:
            before = db.execute("SELECT stage FROM chats WHERE tenant=? AND sender=?",
                                (tenant, event["sender"])).fetchone()
            answer = None
            if event["kind"] in {"audio", "image"}:
                if media_result is not None:
                    answer = respond(store, db, tenant, event["sender"], caption, media_result=media_result,
                                     effi_inventory=effi_inventory, stock_reply=stock_reply)
            elif event["kind"] == "panel_resume" and panel_result is None:
                db.execute("UPDATE chats SET stage='team' WHERE tenant=? AND sender=? AND stage='panel_resume'",
                           (tenant, event["sender"]))
            else:
                answer = respond(store, db, tenant, event["sender"], event["body"], hint, panel_result,
                                 video_reply=video_reply, pilot_catalog=pilot_catalog,
                                 effi_inventory=effi_inventory and conversation_open, stock_reply=stock_reply)
            after = db.execute("SELECT stage FROM chats WHERE tenant=? AND sender=?",
                               (tenant, event["sender"])).fetchone()
            if after:
                reports.record_conversation(db, store, tenant, event, before["stage"] if before else "idle",
                                            after["stage"], sale, panel_result)
                if order_id and answer and after["stage"] == "idle":
                    record_order(db, tenant, event["sender"], order_id, sale)
        except Exception:
            db.execute("ROLLBACK TO conversation")
            attempts = event["attempts"] + 1
            if attempts >= 3:
                db.execute("""
                    UPDATE events SET state='failed',body=NULL,sender=NULL,attempts=? WHERE seq=?
                """, (attempts, event["seq"]))
                db.execute("""
                    INSERT INTO chats(tenant,sender,stage,reason) VALUES(?,?,'team','procesamiento_fallido')
                    ON CONFLICT(tenant,sender) DO UPDATE SET stage='team',shared=NULL,candidate=NULL,
                        reason=CASE WHEN chats.stage='team' AND chats.reason IS NOT NULL
                                    THEN chats.reason ELSE excluded.reason END
                """, (tenant, event["sender"]))
                store.record(db, tenant, "procesamiento_fallido")
            else:
                db.execute("UPDATE events SET attempts=?,due=? WHERE seq=?",
                           (attempts, now() + 2 ** attempts, event["seq"]))
                store.record(db, tenant, "reintento_procesamiento")
            return True
        if ((simulated and event["kind"] in {"web", "instagram", "facebook"})
                or (keep_history and event["kind"] == "message")):
            provider_id = event["key"].removeprefix("message:") if not simulated else None
            history.append(db, tenant, event["sender"], "cliente", event["body"], provider_id=provider_id)
            if answer and simulated:
                history.append(db, tenant, event["sender"], "asistente", answer)
        elif keep_history and not simulated and event["kind"] in MEDIA_TYPES:
            provider_id = event["key"].removeprefix("message:")
            body = "Nota de voz recibida" if event["kind"] == "audio" else "Imagen recibida"
            if event["kind"] == "audio" and media_result and isinstance(media_result[1], str):
                body = "Transcripción de la nota de voz: " + media_result[1]
            if caption:
                body += ": " + caption
            identifier = attachments.save(db, tenant, event["sender"], captured) if captured else None
            history.append(db, tenant, event["sender"], "cliente", body, attachment=identifier, provider_id=provider_id)
        social = (social_senders or {}).get(event["kind"])
        if answer and social and social.permits(event["sender"]) and window_open(db, tenant, event["sender"]):
            db.execute("INSERT INTO outbound(event,tenant,sender,body,state) VALUES(?,?,?,?,'pending')",
                       (event["seq"], tenant, event["sender"], answer))
        if answer and event["kind"] not in {"web", "instagram", "facebook"}:
            db.execute("INSERT INTO outbound(event,tenant,sender,body,state,video_id) VALUES(?,?,?,?,?,?)",
                       (event["seq"], tenant, event["sender"], answer, "fake" if simulated else "pending",
                        approved_video if answer == VIDEO_CAPTION else None))
        db.execute("UPDATE events SET state='done',body=NULL,sender=NULL WHERE seq=?", (event["seq"],))
        return True


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


class MetaTestSender:
    ATTACHMENT_TYPES = {"image/jpeg": "image", "image/png": "image", "application/pdf": "document", "video/mp4": "video"}

    def __init__(self, version, number, access_token, recipients):
        origin = f"https://graph.facebook.com/{version}/{number}"
        self.url = origin + "/messages"
        self.media_url = origin + "/media"
        self.token = access_token
        self.recipients = recipients

    def send(self, sender, body, video_id=None, *, reply_to=None):
        # Los enlaces son de un solo propósito. Evitar que el proveedor los previsualice.
        payload = {"messaging_product": "whatsapp", "to": sender, "type": "text",
                   "text": {"body": body, "preview_url": False}}
        if video_id:
            if not MEDIA_ID.fullmatch(video_id):
                return "blocked", None
            payload.pop("text")
            payload.update(type="video", video={"id": video_id, "caption": body})
        return self.send_message(sender, payload, reply_to)

    def send_attachment(self, sender, body, file, *, reply_to=None, deadline):
        kind = self.ATTACHMENT_TYPES.get(file["mime"])
        if sender not in self.recipients or kind is None or now() >= deadline:
            return "blocked", None
        boundary = "momentum-" + secrets.token_hex(18)
        suffix = {"image/jpeg": "jpg", "image/png": "png", "video/mp4": "mp4", "application/pdf": "pdf"}[file["mime"]]
        prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="messaging_product"\r\n\r\nwhatsapp\r\n'
                  f'--{boundary}\r\nContent-Disposition: form-data; name="type"\r\n\r\n{file["mime"]}\r\n'
                  f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="adjunto.{suffix}"\r\n'
                  f'Content-Type: {file["mime"]}\r\n\r\n').encode()
        content = prefix + file["content"] + f"\r\n--{boundary}--\r\n".encode()
        try:
            identifier = self.graph(self.media_url, content, "multipart/form-data; boundary=" + boundary)["id"]
        except HTTPError as error:
            return ("failed" if 400 <= error.code < 500 and error.code != 429 else "retry"), None
        except (URLError, OSError, ValueError, TypeError, KeyError):
            return "retry", None
        if not isinstance(identifier, str) or not MEDIA_ID.fullmatch(identifier):
            return "retry", None
        if now() >= deadline:
            return "blocked", None
        media = {"id": identifier}
        if body:
            media["caption"] = body
        if kind == "document":
            media["filename"] = file["name"]
        return self.send_message(sender, {"type": kind, kind: media}, reply_to)

    def graph(self, url, body, mime):
        request = Request(url, data=body, headers={"Content-Type": mime, "Authorization": "Bearer " + self.token})
        with build_opener(NoRedirect).open(request, timeout=8) as response:
            return json.load(response)

    def send_message(self, sender, payload, reply_to):
        if sender not in self.recipients:
            return "blocked", None
        payload.update(messaging_product="whatsapp", to=sender)
        if reply_to:
            payload["context"] = {"message_id": reply_to}
        try:
            identifier = self.graph(self.url, json.dumps(payload).encode(), "application/json")["messages"][0]["id"]
            return ("sent", identifier) if isinstance(identifier, str) and identifier else ("uncertain", None)
        except HTTPError as error:
            if error.code == 429:
                return "retry", None
            return ("failed" if 400 <= error.code < 500 else "uncertain"), None
        except (URLError, OSError, ValueError, TypeError, KeyError, IndexError):
            return "uncertain", None


def send_one(store, tenant, sender, social_senders=None, *, whatsapp_staff_until=0, whatsapp_panel_test=False, composer=None):
    with store.transaction() as db:
        job = db.execute("""
            SELECT outbound.*,COALESCE(settings.paused,0) AS paused, event.kind, event.due AS queued_at
            FROM outbound LEFT JOIN events event ON event.seq=outbound.event AND event.tenant=outbound.tenant
            LEFT JOIN settings ON settings.tenant=outbound.tenant
            WHERE outbound.tenant=? AND outbound.state='pending' AND outbound.due<=?
            AND NOT EXISTS (
                SELECT 1 FROM outbound older WHERE older.tenant=outbound.tenant
                  AND older.sender=outbound.sender AND older.state IN ('pending','sending')
                  AND older.event<outbound.event
            ) ORDER BY outbound.event LIMIT 1
        """, (tenant, now())).fetchone()
        if job is None:
            return False
        if job["kind"] == "social_cart_reminder" and not outreach.reminder_still_current(
                db, tenant, job["sender"], job["queued_at"]):
            db.execute("UPDATE outbound SET state='blocked',body='' WHERE event=?", (job["event"],))
            store.record(db, tenant, "recordatorio_carrito_descartado")
            return True
        platform = {"ig": "instagram", "fb": "facebook"}.get(job["sender"].split(":", 1)[0])
        if platform:
            sender = (social_senders or {}).get(platform)
            if not sender or not window_open(db, tenant, job["sender"]):
                db.execute("UPDATE outbound SET state='blocked',body='' WHERE event=?", (job["event"],))
                store.record(db, tenant, "salida_social_fuera_de_ventana")
                return True
        if sender is None:
            return False
        if job["paused"]:
            db.execute("UPDATE outbound SET state='blocked',body='',video_id=NULL WHERE event=?", (job["event"],))
            if job["attachment"]:
                attachments.discard_unlinked(db, tenant)
            store.record(db, tenant, "salida_pausada")
            return True
        delivery_body = job["body"]
        reference = job["message_reference"]
        manual_whatsapp = job["kind"] == "staff_whatsapp_reply"
        controlled_whatsapp = manual_whatsapp or (whatsapp_panel_test and not platform)
        deadline = 0
        media_file = reply_to = None
        if controlled_whatsapp:
            deadline = min(whatsapp_staff_until, window_deadline(db, tenant, job["sender"]))
        if manual_whatsapp:
            if reference and reference != history.FORWARDED:
                original = history.find_message(db, tenant, job["sender"], reference)
                reply_to = original["provider_id"] if original else None
            if deadline > now() and job["attachment"]:
                media_file = db.execute("""SELECT name,mime,content FROM chat_attachments
                    WHERE tenant=? AND sender=? AND id=? AND recorded>=?
                """, (tenant, job["sender"], job["attachment"], now() - history.RETENTION)).fetchone()
        if platform and reference and reference != history.FORWARDED and len(delivery_body) < 980:
            original = history.find_message(db, tenant, job["sender"], reference)
            if original:
                quote = history.excerpt(original["body"], min(200, 996 - len(delivery_body)))
                delivery_body = f"“{quote}”\n\n{delivery_body}"
        db.execute("UPDATE outbound SET state='sending',attempts=attempts+1 WHERE event=?", (job["event"],))
    if (composer and not platform and job["kind"] in {"message", "audio", "image", "panel_resume"}
            and not job["video_id"] and not job["attempts"]
            and (not controlled_whatsapp or now() < deadline)):
        delivery_body = composer.compose(delivery_body)
    if controlled_whatsapp and now() >= deadline:
        state, provider = "blocked", None
    elif manual_whatsapp:
        if job["attachment"] and media_file is None:
            state, provider = "blocked", None
        elif media_file is not None:
            state, provider = sender.send_attachment(job["sender"], delivery_body, media_file,
                                                     reply_to=reply_to, deadline=deadline)
        else:
            state, provider = sender.send(job["sender"], delivery_body, reply_to=reply_to)
    elif job["video_id"]:
        state, provider = sender.send(job["sender"], job["body"], job["video_id"])
    else:
        state, provider = sender.send(job["sender"], delivery_body)
    with store.transaction() as db:
        attempt = job["attempts"] + 1
        if state == "retry" and attempt < 3:
            db.execute("UPDATE outbound SET state='pending',due=?,body=? WHERE event=?",
                       (now() + 15 * 2 ** attempt, delivery_body if composer and not platform else job["body"], job["event"]))
        else:
            state = "failed" if state == "retry" else state
            db.execute("UPDATE outbound SET state=?,provider=?,body='',video_id=NULL,attachment=NULL WHERE event=?",
                       (state, provider, job["event"]))
            if state == "sent" and manual_whatsapp:
                linked = db.execute("""UPDATE conversation_history SET provider_id=?
                    WHERE tenant=? AND sender=? AND delivery_event=?
                """, (provider, tenant, job["sender"], job["event"])).rowcount
                if not linked:
                    history.append(db, tenant, job["sender"], "asesor", job["body"], reference,
                                   job["attachment"], provider_id=provider, delivery_event=job["event"])
            if state == "sent" and job["kind"] == "staff_social_reply":
                history.append(db, tenant, job["sender"], "asesor", job["body"], reference)
            if state == "sent" and job["kind"] == "social_cart_reminder":
                history.append(db, tenant, job["sender"], "asistente", job["body"])
            if state == "sent" and whatsapp_staff_until > now() and job["kind"] in {"message", "audio", "image", "panel_resume"}:
                history.append(db, tenant, job["sender"], "asistente", delivery_body, provider_id=provider)
        store.record(db, tenant, "meta_" + state)
        if state in {"failed", "uncertain", "blocked"} and job["kind"] != "social_cart_reminder":
            db.execute("""
                UPDATE chats SET stage='team',candidate=NULL,shared=NULL,
                    reason=CASE WHEN stage='team' AND reason IS NOT NULL THEN reason ELSE ? END
                WHERE tenant=? AND sender=?
            """, ("meta_" + state, tenant, job["sender"]))
            db.execute("""
                UPDATE outbound SET state='blocked',body='',video_id=NULL
                WHERE tenant=? AND sender=? AND state='pending'
            """, (tenant, job["sender"]))
            if manual_whatsapp:
                attachments.discard_unlinked(db, tenant)
    return True


def recover_outbound(store, tenant):
    with store.transaction() as db:
        db.execute("""
            UPDATE outbound SET state='uncertain',body='',video_id=NULL
            WHERE tenant=? AND state='sending'
              AND event IN (SELECT seq FROM events WHERE tenant=? AND kind='social_cart_reminder')
        """, (tenant, tenant))
        ambiguous = db.execute("SELECT sender FROM outbound WHERE tenant=? AND state='sending'",
                               (tenant,)).fetchall()
        for job in ambiguous:
            db.execute("UPDATE outbound SET state='uncertain',body='',video_id=NULL WHERE tenant=? AND sender=? AND state='sending'",
                       (tenant, job["sender"]))
            db.execute("UPDATE outbound SET state='blocked',body='',video_id=NULL WHERE tenant=? AND sender=? AND state='pending'",
                       (tenant, job["sender"]))
            db.execute("""
                UPDATE chats SET stage='team',candidate=NULL,shared=NULL,
                    reason=CASE WHEN stage='team' AND reason IS NOT NULL THEN reason ELSE 'meta_envio_interrumpido' END
                WHERE tenant=? AND sender=?
            """, (tenant, job["sender"]))
            store.record(db, tenant, "meta_envio_interrumpido")
        attachments.discard_unlinked(db, tenant)
