"""Consent and follow-ups for the isolated shop simulation."""
import re
import secrets

from . import history, reports
from .social_delivery import window_open
from .store import now


CART_ON = {"avisame de mi carrito", "recordame mi carrito", "quiero un recordatorio de mi carrito"}
CART_OFF = {"no me recuerdes el carrito", "no quiero recordatorios", "desactiva recordatorio"}
MARKETING_ON = {"quiero recibir promociones", "suscribirme a promociones"}
MARKETING_OFF = {"no quiero recibir promociones", "dejar de recibir promociones", "baja promociones"}
CART_QUIET_SECONDS = 3600
CART_MAX_AGE = 7 * 86400


def preference_reply(db, tenant, sender, text):
    if text in MARKETING_ON | MARKETING_OFF:
        allowed = text in MARKETING_ON
        db.execute("""
            INSERT INTO marketing_preferences VALUES(?,?,?,?)
            ON CONFLICT(tenant,sender) DO UPDATE SET allowed=excluded.allowed,changed_at=excluded.changed_at
        """, (tenant, sender, int(allowed), now()))
        return ("Registré tu permiso de prueba para recibir promociones." if allowed else
                "Listo, desactivé las promociones para este chat de prueba.")
    if text in CART_OFF:
        db.execute("UPDATE sale_cart_followups SET allowed=0 WHERE tenant=? AND sender=?", (tenant, sender))
        return "Listo, desactivé el recordatorio de tu carrito."
    if text in CART_ON:
        if not db.execute("SELECT 1 FROM sale_cart_lines WHERE tenant=? AND sender=? LIMIT 1",
                          (tenant, sender)).fetchone():
            return "Cuando tengas un carrito, podés pedirme un recordatorio."
        db.execute("""
            INSERT INTO sale_cart_followups(tenant,sender,allowed,activity) VALUES(?,?,1,?)
            ON CONFLICT(tenant,sender) DO UPDATE SET allowed=1,activity=excluded.activity
        """, (tenant, sender, now()))
        return "Activé un recordatorio de prueba para este carrito si queda pendiente."
    return None


def cart_activity(db, tenant, sender):
    db.execute("UPDATE sale_cart_followups SET activity=? WHERE tenant=? AND sender=?",
               (now(), tenant, sender))


CART_ELIGIBILITY = """
    FROM sale_cart_followups reminder
    JOIN chats USING (tenant,sender)
    WHERE reminder.tenant=? AND reminder.allowed=1 AND reminder.reminded_at IS NULL
      AND reminder.activity BETWEEN ? AND ?
      AND chats.stage IN ('sale_cart','sale_select','sale_offer','sale_name')
      AND NOT EXISTS (SELECT 1 FROM settings WHERE tenant=? AND paused=1)
      AND EXISTS (SELECT 1 FROM sale_cart_lines WHERE tenant=reminder.tenant AND sender=reminder.sender)
      AND NOT EXISTS (SELECT 1 FROM events WHERE tenant=reminder.tenant
                      AND sender=reminder.sender AND state='queued')
"""


def queue_simulated_cart_reminder(store, tenant, *, at=None, social_senders=None):
    if store.mode != "sim":
        raise ValueError("El recordatorio solo está disponible en simulación")
    at = now() if at is None else at
    with store.transaction() as db:
        candidate = db.execute("SELECT reminder.sender " + CART_ELIGIBILITY
                               + " ORDER BY reminder.activity,reminder.sender LIMIT 1",
                               (tenant, at-CART_MAX_AGE, at-CART_QUIET_SECONDS, tenant)).fetchone()
        if candidate is None:
            return False
        sender = candidate["sender"]
        channel = {"web": "web", "ig": "instagram", "fb": "facebook"}.get(sender.split(":", 1)[0], "whatsapp")
        delivery = (social_senders or {}).get(channel)
        send = bool(delivery and delivery.permits(sender) and window_open(db, tenant, sender))
        message = "Dejaste un carrito pendiente. Escribí «retomar mi carrito» para revisarlo."
        seq = db.execute("""
            INSERT INTO events(tenant,key,kind,state,due) VALUES(?,?,?,'done',?) RETURNING seq
        """, (tenant, "cart-reminder:" + secrets.token_hex(16),
              "social_cart_reminder" if send else "cart_reminder", at)).fetchone()["seq"]
        if send or channel == "whatsapp":
            db.execute("INSERT INTO outbound(event,tenant,sender,body,state) VALUES(?,?,?,?,?)",
                       (seq, tenant, sender, message, "pending" if send else "fake"))
        else:
            history.append(db, tenant, sender, "asistente", message)
        db.execute("UPDATE sale_cart_followups SET reminded_at=? WHERE tenant=? AND sender=?",
                   (at, tenant, sender))
        metric = "recordatorio_encolado" if send else "recordatorio_simulado"
        store.record(db, tenant, metric)
        reports.record(db, tenant, f"cart:{seq}", metric, channel, at=at)
        return True


def reminder_still_current(db, tenant, sender, queued_at):
    return db.execute("""
        SELECT 1 FROM sale_cart_followups reminder JOIN chats USING(tenant,sender)
        WHERE reminder.tenant=? AND reminder.sender=? AND reminder.allowed=1 AND reminder.reminded_at=?
          AND reminder.activity<=? AND chats.stage IN ('sale_cart','sale_select','sale_offer','sale_name')
          AND EXISTS (SELECT 1 FROM sale_cart_lines WHERE tenant=reminder.tenant AND sender=reminder.sender)
          AND NOT EXISTS (SELECT 1 FROM events WHERE tenant=reminder.tenant
                          AND sender=reminder.sender AND state='queued')
    """, (tenant, sender, queued_at, queued_at - CART_QUIET_SECONDS)).fetchone() is not None


PROMOTION_ELIGIBILITY = """
    FROM marketing_preferences preference
    WHERE preference.tenant=? AND preference.allowed=1
      AND NOT EXISTS (SELECT 1 FROM settings WHERE tenant=preference.tenant AND paused=1)
      AND NOT EXISTS (SELECT 1 FROM chats WHERE tenant=preference.tenant
                      AND sender=preference.sender AND stage='team')
      AND NOT EXISTS (SELECT 1 FROM events WHERE tenant=preference.tenant
                      AND sender=preference.sender AND state='queued')
      AND NOT EXISTS (SELECT 1 FROM simulated_promotions WHERE tenant=preference.tenant
                      AND sender=preference.sender AND recorded>?)
"""


def promotion_preview_count(store, tenant, *, at=None):
    if store.mode != "sim":
        raise ValueError("La audiencia de prueba requiere modo de simulación")
    at = now() if at is None else at
    with store.transaction() as db:
        return db.execute("SELECT count(*) " + PROMOTION_ELIGIBILITY,
                          (tenant, at-CART_MAX_AGE)).fetchone()[0]


def simulate_promotion(store, tenant, campaign, body, *, at=None):
    if store.mode != "sim":
        raise ValueError("La campaña solo está disponible en simulación")
    with store.transaction() as db:
        return record_simulated_promotion(db, tenant, campaign, body, at=at)


def outreach_summary(db, tenant, *, at=None):
    at = now() if at is None else at
    return {
        "permisos_promociones": db.execute(
            "SELECT count(*) FROM marketing_preferences WHERE tenant=? AND allowed=1", (tenant,)
        ).fetchone()[0],
        "audiencia_disponible": db.execute("SELECT count(*) " + PROMOTION_ELIGIBILITY,
                                          (tenant, at-CART_MAX_AGE)).fetchone()[0],
        "carritos_por_recordar": db.execute("SELECT count(*) " + CART_ELIGIBILITY,
                                           (tenant, at-CART_MAX_AGE, at-CART_QUIET_SECONDS, tenant)).fetchone()[0],
        "campanas_recientes": [dict(row) for row in db.execute("""
            SELECT campaign AS campana, count(*) AS simulados FROM simulated_promotions
            WHERE tenant=? GROUP BY campaign ORDER BY max(recorded) DESC,campaign LIMIT 10
        """, (tenant,))],
    }


def record_simulated_promotion(db, tenant, campaign, body, *, at=None):
    if (not isinstance(campaign, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{3,64}", campaign)
            or not isinstance(body, str) or not 1 <= len(body.strip()) <= 500):
        raise ValueError("Identificador o mensaje de prueba inválido")
    at = now() if at is None else at
    targets = db.execute("SELECT sender " + PROMOTION_ELIGIBILITY,
                         (tenant, at-CART_MAX_AGE)).fetchall()
    saved = 0
    for target in targets:
        sender = target["sender"]
        if not db.execute("INSERT OR IGNORE INTO simulated_promotions VALUES(?,?,?,?)",
                          (tenant, campaign, sender, at)).rowcount:
            continue
        seq = db.execute("""
            INSERT INTO events(tenant,key,kind,state) VALUES(?,?,'promotion','done') RETURNING seq
        """, (tenant, "promotion:" + secrets.token_hex(16))).fetchone()["seq"]
        db.execute("INSERT INTO outbound(event,tenant,sender,body,state) VALUES(?,?,?,?,'fake')",
                   (seq, tenant, sender, body.strip() + "\nPara dejar de recibir promociones, escribí «baja promociones»."))
        reports.record(db, tenant, f"promotion:{seq}", "promocion_simulada", "whatsapp", at=at)
        saved += 1
    return saved
