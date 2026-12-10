import re
import unicodedata

from . import outreach, sales
from .bags import TestBags
from .media import GarmentReference
from .intents import ClarifyingQuestion
from .fit_tables import FIT_QUESTION, fit_reply
from .catalog import (CATALOG_UPDATES, EFFI_STOCK_TTL, MEASUREMENT, SIZE_QUESTION, STALE_MESSAGE, catalog_ready,
                      catalog_reply, inventory_fresh, parse_filters, reservation_reply, search,
                      sizing_reply, source_managed, variant_description)


ORDER = re.compile(
    r"\b(?:mi (?:pedido|compra|bolsa)|(?:hice|realice|tengo|busco|ver|revisar) "
    r"(?:un |una |el |la )?(?:pedido|compra|bolsa)|compre(?: algo)? en el live|"
    r"(?:pedido|compra|bolsa) (?:del|en el) live)\b"
)
TRACKING = re.compile(r"\b(?:rastreo|rastrear|guia|seguimiento|estado de mi pedido|donde (?:esta|va) mi (?:pedido|envio)|(?:en ruta|en reparto))\b")
POST_SALE = re.compile(
    r"\b(?:(?P<devolucion>devolucion|devoluciones|devolver)|"
    r"(?P<cambio_talla>cambi(?:o|ar) (?:de |la |mi )?talla)|"
    r"(?P<entrega>no (?:me )?llego|no he recibido|pedido no entregado)|"
    r"(?P<reclamo>reclamo|reclamacion))\b"
)
SALE = re.compile(r"\b(?:precio|precios|catalogo|venden|cuanto cuesta|quiero comprar|disponible)\b")
NAME = re.compile(r"\b(?:soy|me llamo|mi nombre es|a nombre de) ([a-z ]{2,60}?)(?= y\b|[,.!?]|$)")
CODE = re.compile(r"\bmom-[a-z0-9]{4}-[a-z0-9]{8}\b")
CONFIRM = re.compile(r"(?:si )?(?:lo confirmo|confirmo(?: mi pedido)?|todo esta bien)")
POSITIVE = {"si", "si por favor", "dale", "claro", "mandamelo", "pasamelo", "enviamelo"}
GREETING = {"hola", "buenas", "hola buenas", "buenos dias", "buenas tardes", "buenas noches"}
HANDOFF = "Te paso con el equipo de Momentum para que te ayude por acá."
ADVISOR = re.compile(r"\b(?:as{1,2}esor[ae]?|persona|no tengo (?:el )?codigo|no me dieron (?:el )?codigo)\b")
ASK_CODE = "Escribime el código que te entregó el equipo al comprar. Si no lo tenés, pedime un asesor."


def normalize(value):
    value = "".join(c for c in unicodedata.normalize("NFD", value.lower())
                    if not unicodedata.combining(c))
    return " ".join(value.split())


def message_words(body):
    return " ".join(re.sub(r"[¿?¡!.,]", " ", normalize(body)).split())


def requests_order(msg, stage):
    return (stage == "clarify" and msg in POSITIVE
            or bool(ORDER.search(msg) and not re.search(r"\bno (?:hice|tengo|compre|busco|quiero)\b", msg)))


VIDEO_CAPTION = "Video de Momentum."


def respond(store, db, tenant, sender, body, hint=None, panel_result=None, *, media_result=None, video_reply=None,
            pilot_catalog=False, effi_inventory=None, stock_reply=None):
    bags = TestBags(store, db, tenant)
    db.execute("INSERT OR IGNORE INTO chats(tenant,sender) VALUES(?,?)", (tenant, sender))
    chat = db.execute("SELECT * FROM chats WHERE tenant=? AND sender=?", (tenant, sender)).fetchone()
    paused = db.execute("SELECT 1 FROM settings WHERE tenant=? AND paused=1", (tenant,)).fetchone()
    if store.mode == "sim":
        words = message_words(body)
        muted = bool(paused or chat["stage"] == "team")
        non_whatsapp_marketing = sender.startswith(("web:", "ig:", "fb:")) and words in outreach.MARKETING_ON | outreach.MARKETING_OFF
        if non_whatsapp_marketing and not muted:
            return "Las promociones se gestionan en el chat de WhatsApp."
        if not muted and chat["stage"].startswith("sale_"):
            outreach.cart_activity(db, tenant, sender)
        if not non_whatsapp_marketing and (not muted or words in outreach.MARKETING_OFF | outreach.CART_OFF):
            preference = outreach.preference_reply(db, tenant, sender, words)
            if preference is not None:
                return None if muted else preference
    if chat["stage"] == "team":
        store.record(db, tenant, "mensaje_en_atencion_humana")
        return None
    if paused:
        if chat["stage"] == "panel_resume":
            db.execute("UPDATE chats SET stage='team' WHERE tenant=? AND sender=?", (tenant, sender))
            return None
        db.execute("UPDATE chats SET stage='team',candidate=NULL,shared=NULL,reason='derivada_por_pausa' WHERE tenant=? AND sender=?",
                   (tenant, sender))
        store.record(db, tenant, "derivada_por_pausa")
        return None

    def stage(value, candidate=None, shared=None):
        db.execute("UPDATE chats SET stage=?,candidate=?,shared=? WHERE tenant=? AND sender=?",
                   (value, candidate, shared, tenant, sender))

    def team(reason):
        db.execute("""
            UPDATE chats SET stage='team',candidate=NULL,shared=NULL,reason=? WHERE tenant=? AND sender=?
        """, (reason, tenant, sender))
        store.record(db, tenant, reason)
        return HANDOFF

    def share(bag):
        if db.execute("SELECT 1 FROM form_orders WHERE tenant=? AND bag=?", (tenant, bag)).fetchone():
            return store.form_invitation(db, tenant, bag, sender)
        stage("shared", shared=bag)
        store.record(db, tenant, "enlace_emitido", bag)
        return ("Listo, acá podés revisar tu bolsa del LIVE. Si está bien, escribime «confirmo». "
                + store.link(db, tenant, bag, sender))

    if video_reply:
        return video_reply
    if media_result:
        kind, result = media_result
        if result and kind == "audio":
            spoken = message_words(result)
            if ADVISOR.search(spoken):
                return team("asesor_solicitado_por_audio")
            post_sale = POST_SALE.search(spoken)
            if post_sale:
                return team("posventa_" + post_sale.lastgroup)
            if TRACKING.search(spoken):
                return "Entendí que querés consultar un envío. Escribí «estado de mi pedido» para seguir."
            if CONFIRM.fullmatch(spoken):
                return "Para confirmar, seguí los pasos del enlace que recibiste en el chat."
            if requests_order(spoken, "idle"):
                return "Entendí que querés revisar un pedido. Escribí «hice un pedido» para seguir."
            return "Recibí tu nota de voz. Escribime qué necesitás para continuar."
        if isinstance(result, GarmentReference):
            if chat["stage"] == "idle":
                stage("media_reference", candidate=result.code)
            store.record(db, tenant, "posible_coincidencia_visual")
            size = parse_filters(message_words(body)).size if body and chat["stage"] == "idle" else None
            if size and stock_reply:
                return stock_reply
            if size:
                return respond(store, db, tenant, sender, f"talla {size}", effi_inventory=effi_inventory)
            return (f"La captura parece coincidir con {result.name} (referencia {result.code}). "
                    "¿Es la prenda que buscás? Indicame la talla para consultar existencias.")
        if result == "COMPROBANTE":
            return team("comprobante_requiere_revision")
        if result == "PRENDA":
            return team("imagen_prenda_requiere_revision")
        return "No pude interpretar el adjunto. Contame por escrito en qué te puedo ayudar."

    normalized = normalize(body)
    msg = message_words(body)
    filters = parse_filters(msg)
    if msg in sales.RECOVER_CONFIRMATION:
        if panel_result and panel_result[0] == "confirmacion_reenviada":
            status, confirmation = panel_result[1]
            if confirmation:
                return confirmation
            if status == "sin_pendientes":
                return "No encontré pedidos de este chat pendientes de confirmar."
        return team("confirmacion_requiere_revision")
    if panel_result is not None and panel_result[0] == "status":
        return panel_result[1] or team("posventa_seguimiento")
    if (sender.startswith(("web:", "ig:", "fb:")) and chat["stage"] != "sale_name"
            and (requests_order(msg, chat["stage"]) or NAME.search(normalized))):
        return team("pedido_solicitado_desde_" + {"ig": "instagram", "fb": "facebook", "web": "web"}[sender.split(":")[0]])
    if ADVISOR.search(msg):
        return team("asesor_solicitado")
    if stock_reply:
        return stock_reply
    inventory_query = (chat["stage"].startswith("sale_") or chat["stage"] == "media_reference"
                       or filters.category or SALE.search(msg) or sales.CATALOG_REQUEST.search(msg)
                       or sales.PRODUCT_CODE.fullmatch(msg) or sales.SIZE_OPTIONS.fullmatch(msg)
                       or CATALOG_UPDATES.search(msg))
    if (effi_inventory is not None and inventory_query and not ORDER.search(msg)
            and not POST_SALE.search(msg) and not TRACKING.search(msg)
            and (not effi_inventory or not inventory_fresh(db, tenant, max_age=EFFI_STOCK_TTL))):
        return STALE_MESSAGE
    if (chat["stage"] == "media_reference" and not ORDER.search(msg)
            and not POST_SALE.search(msg) and not TRACKING.search(msg)):
        if msg in {"no", "no es esa", "no es la prenda"}:
            stage("idle")
            return "Podés mandar otra captura donde se vea mejor la prenda."
        reference = chat["candidate"]
        mapped = db.execute("SELECT 1 FROM catalog_references WHERE tenant=? AND reference=? LIMIT 1",
                            (tenant, reference)).fetchone()
        if mapped and (store.mode == "sim" or effi_inventory):
            if not inventory_fresh(db, tenant):
                return STALE_MESSAGE
            selected = parse_filters(msg)
            if not selected.size:
                return "¿En qué talla querés consultar esa referencia?"
            items = [row for row in search(db, tenant, selected, reference=reference) if row["available"] > 0]
            if not items:
                return ("Esa referencia no tiene existencias registradas para la talla y sede que pediste."
                        if selected.location else "Esa referencia no tiene existencias registradas para esa talla.")
            if not source_managed(db, tenant):
                options = sales.delivery_options(items, sales.cart_lines(db, tenant, sender))
                if len(options) == 1:
                    return sales.offer_variant(db, tenant, sender, options[0], stage)
            return "\n".join(f"{variant_description(row)} · ${format(row['retail'], ',').replace(',', '.')} COP"
                             for row in items[:5])
        response = team("referencia_visual_requiere_revision")
        stage("team", candidate=chat["candidate"])
        return response
    post_sale = POST_SALE.search(msg)
    if post_sale:
        return team("posventa_" + post_sale.lastgroup)
    if TRACKING.search(msg):
        return team("posventa_seguimiento")
    if CONFIRM.fullmatch(msg) and chat["shared"]:
        if not bags.verified(sender, chat["shared"]):
            return team("vinculo_no_vigente")
        bags.confirm(sender, chat["shared"])
        return "Listo, tu bolsa quedó confirmada."
    if panel_result is not None and panel_result[0] == "sale_unavailable":
        stage("sale_cart")
        return ("Cambió el precio o la disponibilidad de alguna prenda. Tu carrito sigue guardado. "
                "Podés escribir «quitar» con la prenda y talla, o pedir un asesor.")
    if panel_result is not None and panel_result[0] == "sale":
        invitation = panel_result[1]
        if not invitation:
            return team("venta_panel_requiere_revision")
        sales.finish(db, tenant, sender)
        stage("idle")
        store.record(db, tenant, "pedido_catalogo_creado")
        return invitation
    if ((store.mode == "sim" or pilot_catalog or effi_inventory)
            and (chat["stage"].startswith("sale_") or msg in sales.VIEW_CART
            or msg == sales.REFRESH_PRICES or sales.CART_QUANTITY.fullmatch(msg)
            or (sales.CATALOG_REQUEST.search(msg) or sales.PRODUCT_CODE.fullmatch(msg)
                or sales.SIZE_OPTIONS.fullmatch(msg)) and catalog_ready(db, tenant))):
        return sales.guide(db, tenant, sender, chat["stage"], msg, stage, store.base_url + "/catalogo",
                           test_catalog=not effi_inventory)

    if store.mode == "sim" and not ORDER.search(msg) and catalog_ready(db, tenant):
        if chat["stage"] in {"idle", "catalog_size"}:
            reservation = reservation_reply(db, tenant, sender, msg)
            if reservation is not None:
                stage("idle")
                return reservation
        pending_size = chat["stage"] == "catalog_size" and chat["candidate"]
        fit = FIT_QUESTION.search(normalized.rstrip(" .!?"))
        requested_fit = ("ref:" + fit[2] if fit[1] == "referencia" else fit[2]) if fit else filters.category
        asks_size = SIZE_QUESTION.search(msg) and requested_fit
        if pending_size or asks_size:
            category = requested_fit if asks_size else chat["candidate"]
            measurement = MEASUREMENT.search(normalized)
            if measurement and not (pending_size or "ancho" in msg):
                measurement = None
            width = (float(measurement[1].replace(",", "."))
                     / (10 if measurement[2] == "mm" else 1) if measurement else None)
            if width is not None:
                stage("idle")
            else:
                stage("catalog_size", candidate=category)
            return fit_reply(db, tenant, category, measurement) or sizing_reply(db, tenant, category, width)

    if ((SALE.search(msg) or filters.category or CATALOG_UPDATES.search(msg)) and not ORDER.search(msg)
            and chat["stage"] == "idle" and (store.mode == "sim" or pilot_catalog or effi_inventory)):
        reply = catalog_reply(db, tenant, msg, test=not effi_inventory)
        if reply is not None:
            return reply
    if SALE.search(msg) and not ORDER.search(msg):
        team("consulta_venta")
        return "¡Hola! El equipo de Momentum te puede ayudar con prendas, tallas y precios."
    owned = bags.owned(sender)
    explicit_name = NAME.search(normalized)
    order = requests_order(msg, chat["stage"])
    if chat["stage"] == "panel_check":
        if msg in POSITIVE or msg in {"si es mio", "si es mi pedido", "si es correcto"}:
            reply = team("pedido_panel_requiere_revision")
            stage("team", candidate=chat["candidate"])
            return reply
        if msg in {"no", "no es mio", "no es mi pedido", "no es ese"}:
            stage("panel_name")
            return "¿Con qué otro nombre pudo quedar registrado el pedido del LIVE?"
        return "¿Hiciste un pedido en ese LIVE? Respondé «sí» o «no» para seguir."

    if chat["stage"] == "panel_resume":
        if panel_result is None:
            return None
        action, value = panel_result
        if action == "resume_hold":
            stage("team", candidate=str(value))
            store.record(db, tenant, "vinculo_panel_pendiente")
            return None
        stage("idle")
        db.execute("DELETE FROM case_assignments WHERE tenant=? AND sender=?", (tenant, sender))
        db.execute("UPDATE chats SET priority='normal',followup=NULL WHERE tenant=? AND sender=?", (tenant, sender))
        store.record(db, tenant, "invitacion_panel_emitida")
        return value

    if panel_result is not None:
        action, value = panel_result
        if action == "review":
            if value is None:
                return team("pedido_panel_requiere_revision")
            stage("panel_check", candidate=str(value))
            return ("Encontré una posible coincidencia con el nombre que me diste. "
                    "¿Hiciste un pedido en ese LIVE?")
        if action == "send":
            stage("idle")
            store.record(db, tenant, "invitacion_panel_emitida")
            return value
        stage("panel_name")
    if panel_result is not None or chat["stage"] == "panel_name":
        return "¿A nombre de quién quedó el pedido del LIVE?"

    if chat["stage"] == "code":
        match = CODE.search(msg)
        if bags.verify_and_claim(chat["candidate"], sender, match[0] if match else None):
            return share(chat["candidate"])
        tries = chat["tries"] + 1
        db.execute("UPDATE chats SET tries=? WHERE tenant=? AND sender=?", (tries, tenant, sender))
        store.record(db, tenant, "prueba_no_valida")
        return team("limite_de_intentos") if tries >= 2 else "No pude verificar ese código. Revisalo e intentá una vez más."

    if owned and (order or msg in GREETING or (chat["stage"] == "offered" and msg in POSITIVE)):
        if len(owned) != 1:
            return team("varias_bolsas_vinculadas")
        if not order and msg in GREETING:
            stage("offered")
            return "¡Hola! Soy el asistente de Momentum. ¿Querés que te mande el enlace de tu bolsa del LIVE?"
        return share(owned[0]["id"])

    if order or explicit_name or chat["stage"] == "name":
        name = explicit_name[1].strip() if explicit_name else ""
        if chat["stage"] == "name" and not name and re.fullmatch(r"[a-z ]{2,60}", msg) and not order:
            name = msg
        if not name:
            stage("name")
            return "Claro, ¿a nombre de quién quedó la bolsa del LIVE?"
        # La respuesta inicial es igual incluso si no existe coincidencia.
        stage("code", bags.find_candidate(name))
        return ASK_CODE
    if hint == "PEDIDO" and chat["stage"] == "idle":
        stage("clarify")
        return "¿Buscás una bolsa de una compra que ya hiciste en el LIVE?"
    if hint == "VENTA" and chat["stage"] == "idle":
        return "¿Querés consultar por prendas, tallas o precios?"
    if isinstance(hint, ClarifyingQuestion) and chat["stage"] == "idle":
        return hint.text
    return "¡Hola! Soy el asistente de Momentum. ¿En qué te puedo ayudar?"
