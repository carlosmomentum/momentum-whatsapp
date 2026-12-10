"""Cuentas y asignación de casos para la instancia de prueba."""
import hashlib
import re
import secrets
from datetime import date, datetime

from .history import DELIVERY_STATE, RETENTION
from .reports import BOGOTA
from .store import now

ROLES = {"asesor", "supervisor"}
USERNAME = re.compile(r"[a-z][a-z0-9_-]{2,39}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
SESSION_LIFETIME = 12 * 60 * 60
QUICK_REPLIES = {
    "saludo": "¡Hola! Te atiende el equipo de Momentum. ¿En qué te podemos ayudar?",
    "revisar": "Dame un momento y reviso tu pedido.",
    "gracias": "¡Gracias por escribirnos! Si necesitás algo más, acá estamos.",
}


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_account(db, tenant, user, role):
    if not USERNAME.fullmatch(user) or role not in ROLES:
        raise ValueError("Alias o rol inválido")
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO team_accounts(tenant,username,role,token) VALUES(?,?,?,?)",
               (tenant, user, role, token_digest(token)))
    return token


def revoke_account(db, tenant, user):
    changed = db.execute("""
        UPDATE team_accounts SET active=0 WHERE tenant=? AND username=? AND active=1
    """, (tenant, user)).rowcount
    if changed:
        db.execute("DELETE FROM case_assignments WHERE tenant=? AND advisor=?", (tenant, user))
        db.execute("DELETE FROM team_sessions WHERE tenant=? AND username=?", (tenant, user))
    return bool(changed)


def authenticate(db, tenant, authorization):
    scheme, _, token = authorization.partition(" ")
    if scheme != "Bearer" or not TOKEN.fullmatch(token):
        return None
    return db.execute("""
        SELECT username,role FROM team_accounts WHERE tenant=? AND token=? AND active=1
    """, (tenant, token_digest(token))).fetchone()


def start_session(db, tenant, user, previous, previous_tab):
    end_session(db, tenant, previous, previous_tab)
    current = now()
    db.execute("DELETE FROM team_sessions WHERE tenant=? AND expires<=?", (tenant, current))
    token = secrets.token_urlsafe(32)
    tab = secrets.token_urlsafe(32)
    db.execute("INSERT INTO team_sessions(tenant,token,username,expires,tab_token) VALUES(?,?,?,?,?)",
               (tenant, token_digest(token), user, current + SESSION_LIFETIME, token_digest(tab)))
    return token, tab


def end_session(db, tenant, token, tab):
    if tab:
        if TOKEN.fullmatch(tab):
            db.execute("DELETE FROM team_sessions WHERE tenant=? AND tab_token=?", (tenant, token_digest(tab)))
    elif TOKEN.fullmatch(token):
        db.execute("DELETE FROM team_sessions WHERE tenant=? AND token=?", (tenant, token_digest(token)))


def authenticate_session(db, tenant, token, tab):
    value = tab or token
    if not TOKEN.fullmatch(value):
        return None
    return db.execute("""
        SELECT username,role FROM team_sessions JOIN team_accounts USING (tenant,username)
        WHERE team_sessions.tenant=? AND expires>? AND active=1
          AND CASE WHEN ? THEN team_sessions.tab_token ELSE team_sessions.token END=?
    """, (tenant, now(), bool(tab), token_digest(value))).fetchone()


def quick_replies(db, tenant):
    replies = QUICK_REPLIES | dict(db.execute("SELECT shortcut,body FROM team_quick_replies WHERE tenant=?", (tenant,)))
    return [{"atajo": key, "mensaje": body} for key, body in sorted(replies.items()) if body]


def save_quick_reply(db, tenant, shortcut, body):
    if not isinstance(shortcut, str) or not re.fullmatch(r"[a-z0-9_-]{1,32}", shortcut):
        raise ValueError("Atajo inválido")
    if body is not None and (not isinstance(body, str) or not 1 <= len(body.strip()) <= 1000):
        raise ValueError("Respuesta inválida")
    if body is None and shortcut not in QUICK_REPLIES:
        db.execute("DELETE FROM team_quick_replies WHERE tenant=? AND shortcut=?", (tenant, shortcut))
    else:
        db.execute("""
            INSERT INTO team_quick_replies VALUES(?,?,?) ON CONFLICT(tenant,shortcut) DO UPDATE SET body=excluded.body
        """, (tenant, shortcut, body.strip() if body is not None else ""))


def list_cases(db, tenant, identity):
    today = datetime.now(BOGOTA).date().isoformat()
    return [dict(row) for row in db.execute("""
        SELECT chats.sender AS remitente, chats.priority AS prioridad, chats.followup AS seguimiento,
               COALESCE(chats.followup<=?,0) AS seguimiento_pendiente,
               CASE WHEN chats.sender LIKE 'web:%' THEN 'Web' WHEN chats.sender LIKE 'ig:%' THEN 'Instagram' WHEN chats.sender LIKE 'fb:%' THEN 'Facebook' ELSE 'WhatsApp' END AS canal, chats.reason AS motivo, case_assignments.advisor AS asesor,
               CASE WHEN chats.reason='pedido_panel_requiere_revision' THEN chats.candidate END AS pedido_panel,
               CASE WHEN chats.reason='referencia_visual_requiere_revision' THEN chats.candidate END AS referencia_visual,
               CASE WHEN case_assignments.advisor IS NOT NULL AND (?='supervisor' OR case_assignments.advisor=?)
                 THEN (SELECT substr(body,1,160) FROM conversation_history h
                       WHERE h.tenant=chats.tenant AND h.sender=chats.sender
                         AND h.author='cliente' AND h.recorded>=? ORDER BY h.seq DESC LIMIT 1)
               END AS ultimo_mensaje
        FROM chats LEFT JOIN case_assignments USING (tenant, sender)
        WHERE chats.tenant=? AND chats.stage='team'
          AND (?='supervisor' OR case_assignments.advisor IS NULL OR case_assignments.advisor=?)
        ORDER BY (chats.priority='alta') DESC,seguimiento_pendiente DESC,chats.followup NULLS LAST,chats.sender
    """, (today, identity["role"], identity["username"], now()-RETENTION,
          tenant, identity["role"], identity["username"]))]


def claim_case(db, tenant, sender, advisor):
    return db.execute("""
        INSERT OR IGNORE INTO case_assignments (tenant,sender,advisor)
        SELECT tenant,sender,? FROM chats
        WHERE tenant=? AND sender=? AND stage='team'
    """, (advisor, tenant, sender)).rowcount == 1


def take_conversation(db, tenant, sender, advisor):
    saved = db.execute("""
        INSERT OR IGNORE INTO conversation_takeovers
        SELECT tenant,sender,stage,reason,candidate,shared FROM chats
        WHERE tenant=:tenant AND sender=:sender AND stage NOT IN ('team','panel_resume')
          AND EXISTS (SELECT 1 FROM conversation_history WHERE tenant=:tenant AND sender=:sender
                      AND author='cliente' AND recorded>=:cutoff)
          AND NOT EXISTS (SELECT 1 FROM events WHERE tenant=:tenant AND sender=:sender AND state='queued')
          AND NOT EXISTS (SELECT 1 FROM outbound WHERE tenant=:tenant AND sender=:sender AND state='sending')
          AND NOT EXISTS (SELECT 1 FROM case_assignments WHERE tenant=:tenant AND sender=:sender)
    """, {"tenant": tenant, "sender": sender, "cutoff": now()-RETENTION}).rowcount
    if not saved:
        return False
    db.execute("UPDATE chats SET stage='team',reason='intervencion_manual' WHERE tenant=? AND sender=?",
               (tenant, sender))
    db.execute("INSERT INTO case_assignments VALUES(?,?,?)", (tenant, sender, advisor))
    db.execute("UPDATE outbound SET state='blocked',body='',video_id=NULL WHERE tenant=? AND sender=? AND state='pending'",
               (tenant, sender))
    return True


def transfer_case(db, tenant, sender, current, target):
    return db.execute("""
        UPDATE case_assignments SET advisor=?
        WHERE tenant=? AND sender=? AND advisor=? AND advisor<>?
          AND EXISTS (SELECT 1 FROM chats WHERE tenant=? AND sender=? AND stage='team')
          AND EXISTS (SELECT 1 FROM team_accounts WHERE tenant=? AND username=? AND active=1)
    """, (target, tenant, sender, current, target, tenant, sender, tenant, target)).rowcount == 1


def resume_panel_case(db, tenant, sender, identity, event_key):
    changed = db.execute("""
        UPDATE chats SET stage='panel_resume'
        WHERE tenant=? AND sender=? AND stage='team' AND candidate IS NOT NULL
          AND reason='pedido_panel_requiere_revision'
          AND NOT EXISTS (SELECT 1 FROM settings WHERE tenant=? AND paused=1)
          AND EXISTS (SELECT 1 FROM case_assignments WHERE tenant=? AND sender=?
                      AND (advisor=? OR ?='supervisor'))
    """, (tenant, sender, tenant, tenant, sender, identity["username"], identity["role"])).rowcount
    if changed:
        db.execute("""
            INSERT INTO events(tenant,key,sender,body,kind,state)
            VALUES(?,?,?,'','panel_resume','queued')
        """, (tenant, event_key, sender))
    return bool(changed)


def can_open_case(db, tenant, sender, identity):
    return db.execute("""
        SELECT 1 FROM chats JOIN case_assignments USING (tenant,sender)
        WHERE chats.tenant=? AND chats.sender=? AND chats.stage='team'
          AND (case_assignments.advisor=? OR ?='supervisor')
    """, (tenant, sender, identity["username"], identity["role"])).fetchone() is not None


def prioritize_case(db, tenant, sender, priority):
    return db.execute("""
        UPDATE chats SET priority=? WHERE tenant=? AND sender=? AND stage='team' AND priority<>?
    """, (priority, tenant, sender, priority)).rowcount == 1


def set_followup(db, tenant, sender, day):
    if day is not None and (not isinstance(day, str) or date.fromisoformat(day).isoformat() != day):
        raise ValueError("Fecha de seguimiento inválida")
    return db.execute("""
        UPDATE chats SET followup=? WHERE tenant=? AND sender=? AND stage='team' AND followup IS NOT ?
    """, (day, tenant, sender, day)).rowcount == 1


def case_notes(db, tenant, sender):
    return [dict(row) for row in db.execute("""
        SELECT actor AS autor,body AS nota,recorded AS fecha FROM case_notes
        WHERE tenant=? AND sender=? AND recorded>=? ORDER BY seq DESC LIMIT 20
    """, (tenant, sender, now() - RETENTION))]


def staff_deliveries(db, tenant, sender):
    return [row["state"] for row in db.execute(f"""
        SELECT ({DELIVERY_STATE}) AS state FROM outbound o JOIN events ON events.seq=o.event
        WHERE o.tenant=? AND o.sender=? AND events.kind IN ('staff_social_reply','staff_whatsapp_reply')
        ORDER BY o.event DESC LIMIT 5
    """, (tenant, sender))]


def add_case_note(db, tenant, sender, actor, body):
    recorded = now()
    db.execute("DELETE FROM case_notes WHERE tenant=? AND recorded<?", (tenant, recorded - RETENTION))
    db.execute("INSERT INTO case_notes(tenant,sender,actor,body,recorded) VALUES(?,?,?,?,?)",
               (tenant, sender, actor, body, recorded))
    db.execute("""
        DELETE FROM case_notes WHERE tenant=? AND sender=? AND seq NOT IN
        (SELECT seq FROM case_notes WHERE tenant=? AND sender=? ORDER BY seq DESC LIMIT 20)
    """, (tenant, sender, tenant, sender))


def close_post_sale(db, tenant, sender, identity):
    if not can_open_case(db, tenant, sender, identity):
        return False
    changed = db.execute("""
        UPDATE chats SET stage='idle',reason=NULL,candidate=NULL,shared=NULL,priority='normal',followup=NULL
        WHERE tenant=? AND sender=? AND stage='team'
          AND (reason='posventa' OR substr(reason,1,9)='posventa_')
    """, (tenant, sender)).rowcount
    if changed:
        db.execute("DELETE FROM case_assignments WHERE tenant=? AND sender=?", (tenant, sender))
    return bool(changed)


def return_to_assistant(db, tenant, sender, identity):
    if not can_open_case(db, tenant, sender, identity):
        return False
    if db.execute("SELECT 1 FROM settings WHERE tenant=? AND paused=1", (tenant,)).fetchone():
        return False
    if db.execute("SELECT 1 FROM outbound WHERE tenant=? AND sender=? AND state IN ('pending','sending')",
                  (tenant, sender)).fetchone():
        return False
    if db.execute("SELECT 1 FROM events WHERE tenant=? AND sender=? AND state='queued'",
                  (tenant, sender)).fetchone():
        return False
    saved = db.execute("SELECT stage,reason,candidate,shared FROM conversation_takeovers WHERE tenant=? AND sender=?",
                       (tenant, sender)).fetchone()
    if saved:
        changed = db.execute("""
            UPDATE chats SET stage=?,reason=?,candidate=?,shared=?,priority='normal',followup=NULL
            WHERE tenant=? AND sender=? AND stage='team' AND reason='intervencion_manual'
        """, (*saved, tenant, sender)).rowcount
    else:
        changed = db.execute("""
            UPDATE chats SET stage='idle',reason=NULL,candidate=NULL,shared=NULL,priority='normal',followup=NULL
            WHERE tenant=? AND sender=? AND stage='team'
              AND reason IN ('derivada_por_pausa','asesor_solicitado','asesor_solicitado_por_audio')
        """, (tenant, sender)).rowcount
    if changed:
        db.execute("DELETE FROM case_assignments WHERE tenant=? AND sender=?", (tenant, sender))
        db.execute("DELETE FROM conversation_takeovers WHERE tenant=? AND sender=?", (tenant, sender))
    return bool(changed)
