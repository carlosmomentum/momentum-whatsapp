import re
import unicodedata

from .bags import TestBags


ORDER = re.compile(
    r"\b(?:mi (?:pedido|compra|bolsa)|(?:hice|realice|tengo|busco|ver|revisar) "
    r"(?:un |una |el |la )?(?:pedido|compra|bolsa)|compre(?: algo)? en el live|"
    r"(?:pedido|compra|bolsa) (?:del|en el) live)\b"
)
POST_SALE = re.compile(
    r"\b(?:rastreo|guia|devolucion|devolver|reclamo|no (?:me )?llego|"
    r"donde (?:esta|va) mi (?:pedido|envio)|cambiar (?:la |mi )?talla)\b"
)
SALE = re.compile(r"\b(?:precio|precios|catalogo|venden|cuanto cuesta|quiero comprar|disponible)\b")
NAME = re.compile(r"\b(?:soy|me llamo|mi nombre es|a nombre de) ([a-z ]{2,60}?)(?= y\b|[,.!?]|$)")
CODE = re.compile(r"\bmom-[a-z0-9]{4}-[a-z0-9]{8}\b")
CONFIRM = re.compile(r"(?:si )?(?:lo confirmo|confirmo(?: mi pedido)?|todo esta bien)")
POSITIVE = {"si", "si por favor", "dale", "claro", "mandamelo", "pasamelo", "enviamelo"}
GREETING = {"hola", "buenas", "hola buenas", "buenos dias", "buenas tardes", "buenas noches"}
HANDOFF = "Te paso con el equipo de Momentum para que te ayude por acá."
ASK_CODE = "Escribime el código que te entregó el equipo al comprar. Si no lo tenés, pedime un asesor."


def normalize(value):
    value = "".join(c for c in unicodedata.normalize("NFD", value.lower())
                    if not unicodedata.combining(c))
    return " ".join(value.split())


def respond(store, db, tenant, sender, body, hint=None):
    bags = TestBags(store, db, tenant)
    db.execute("INSERT OR IGNORE INTO chats(tenant,sender) VALUES(?,?)", (tenant, sender))
    chat = db.execute("SELECT * FROM chats WHERE tenant=? AND sender=?", (tenant, sender)).fetchone()
    if chat["stage"] == "team":
        store.record(db, tenant, "mensaje_en_atencion_humana")
        return None
    if db.execute("SELECT 1 FROM settings WHERE tenant=? AND paused=1", (tenant,)).fetchone():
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
        stage("shared", shared=bag)
        store.record(db, tenant, "enlace_emitido", bag)
        return ("Listo, acá podés revisar tu bolsa del LIVE. Si está bien, escribime «confirmo». "
                + store.link(db, tenant, bag, sender))

    normalized = normalize(body)
    msg = " ".join(re.sub(r"[¿?¡!.,]", " ", normalized).split())
    if POST_SALE.search(msg):
        return team("posventa")
    if re.search(r"\b(?:as{1,2}esor[ae]?|persona|no tengo (?:el )?codigo|no me dieron (?:el )?codigo)\b", msg):
        return team("asesor_solicitado")
    if CONFIRM.fullmatch(msg) and chat["shared"]:
        if not bags.verified(sender, chat["shared"]):
            return team("vinculo_no_vigente")
        bags.confirm(sender, chat["shared"])
        return "Listo, tu bolsa quedó confirmada."
    if SALE.search(msg) and not ORDER.search(msg):
        team("consulta_venta")
        return "¡Hola! El equipo de Momentum te puede ayudar con prendas, tallas y precios."
    owned = bags.owned(sender)
    explicit_name = NAME.search(normalized)
    order = ORDER.search(msg) and not re.search(r"\bno (?:hice|tengo|compre|busco|quiero)\b", msg)

    if chat["stage"] == "clarify" and msg in POSITIVE:
        order = True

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
    return "¡Hola! Soy el asistente de Momentum. ¿En qué te puedo ayudar?"
