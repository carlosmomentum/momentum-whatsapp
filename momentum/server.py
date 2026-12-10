import fcntl
import hmac
import json
import logging
import re
import secrets
import signal
import sqlite3
import threading
import uuid
from html import escape
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, quote as url_quote, urlsplit

from . import attachments, crm, history, instagram, meta_trial, outreach, reports, sales, team
from .catalog import (EFFI_STOCK_TTL, CatalogFilter, catalog_ready, inventory_fresh, search, seed_catalog,
                      source_managed, variant_description)
from .conversation import normalize
from .social_delivery import window_deadline, window_open
from .store import Store, now
from .transport import enqueue, events, process_one, recover_outbound, send_one, signature

STATIC = Path(__file__).with_name("static")
TEAM_COOKIE = "momentum_team_session"
DEMO_SENDERS = {
    "habitual": "15550100001", "primera": "15550100002",
    "duplicado": "15550100003", "distinto": "15550100004", "venta": "15550100005",
}


DEMO_ADVISORS = {"uno": "Asesor 1", "dos": "Asesor 2"}


def demo_cases(db, tenant):
    active = {row["sender"]: row["advisor"] for row in db.execute("""
        SELECT chats.sender, case_assignments.advisor FROM chats
        LEFT JOIN case_assignments USING (tenant, sender)
        WHERE chats.tenant=? AND chats.stage='team'
    """, (tenant,))}
    return [{"cliente": key, "asesor": DEMO_ADVISORS.get(active[sender])}
            for key, sender in DEMO_SENDERS.items() if sender in active]


def snapshot(db, tenant):
    return {
        "bolsas": [dict(row) for row in db.execute(
            """
            SELECT id,confirmed IS NOT NULL AS confirmada,confirmed AS confirmada_en,
                   confirmation_source AS origen_confirmacion
            FROM bags WHERE tenant=? ORDER BY id
            """, (tenant,))],
        "casos_en_atencion": db.execute(
            "SELECT COUNT(*) FROM chats WHERE tenant=? AND stage='team'", (tenant,)).fetchone()[0],
        "pausado": bool(db.execute(
            "SELECT 1 FROM settings WHERE tenant=? AND paused=1", (tenant,)).fetchone()),
        "auditoria": [dict(row) for row in db.execute(
            "SELECT action,bag FROM audit WHERE tenant=? ORDER BY seq DESC LIMIT 20", (tenant,))],
    }


def create_server(cfg, store, *, inventory_ready=None):
    tenant = cfg.tenant

    def staff_enabled():
        return (not cfg.demo and getattr(cfg, "team_test", False)
                and (cfg.sim or now() < getattr(cfg, "trial_until", 0)))

    def web_enabled():
        return cfg.sim and getattr(cfg, "web_chat", False)

    def panel_pilot():
        return getattr(cfg, "panel_pilot", False)

    def controlled_whatsapp():
        return not cfg.sim and (panel_pilot() or inventory_ready is not None)

    def instagram_enabled():
        return cfg.sim and bool(getattr(cfg, "instagram_account", ""))

    def social_platform(path):
        return {"/webhook/instagram": "instagram", "/webhook/facebook": "facebook"}.get(path)

    def social_enabled(platform):
        return cfg.sim and bool(getattr(cfg, platform + "_account", ""))

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *_args):
            # No registrar rutas, cabeceras, remitentes, mensajes o enlaces.
            pass

        def reply(self, status, content, mime="application/json", *, cookie=None, download_name=None):
            if not isinstance(content, bytes):
                content = json.dumps(content, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", mime if download_name else mime + "; charset=utf-8")
            if download_name:
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + url_quote(download_name, safe=""))
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            if cookie is not None:
                self.send_header("Set-Cookie", TEAM_COOKIE + "=" + cookie + "; Path=/equipo; HttpOnly; Secure; SameSite=Strict"
                                 + ("; Max-Age=0" if not cookie else ""))
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; style-src 'self'; "
                             "img-src 'self' blob:; media-src blob:; connect-src 'self'; frame-ancestors 'none'; "
                             "form-action 'self'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(content)

        def asset(self, filename, mime):
            self.reply(200, (STATIC / filename).read_bytes(), mime)

        def do_GET(self):
            url = urlsplit(self.path)
            if web_enabled() and url.path == "/chat":
                return self.asset("chat.html", "text/html")
            if web_enabled() and url.path == "/chat.js":
                return self.asset("chat.js", "text/javascript")
            if url.path == "/adjuntos.js" and (web_enabled() or staff_enabled()):
                return self.asset("adjuntos.js", "text/javascript")
            if web_enabled() and url.path == "/chat/historial":
                return self.web_chat(url.path)
            if web_enabled() and url.path == "/chat/adjunto":
                return self.web_chat(url.path, parse_qs(url.query))
            if url.path == "/catalogo" and (cfg.sim or (staff_enabled() and
                    (inventory_ready is not None or (panel_pilot() and cfg.panel.sale_secret)))):
                query = parse_qs(url.query).get("q", [""])[0][:100].strip()
                words = normalize(query).split()
                with store.transaction() as db:
                    if inventory_ready is not None and (not inventory_ready.is_set()
                            or not inventory_fresh(db, tenant, max_age=EFFI_STOCK_TTL)):
                        return self.reply(503, "Las existencias de Effi no están actualizadas.".encode(), "text/plain")
                    if not catalog_ready(db, tenant) or (inventory_ready is None
                                                         and panel_pilot() and source_managed(db, tenant)):
                        return self.reply(404, {"error": "ruta_no_disponible"})
                    if not inventory_fresh(db, tenant):
                        return self.reply(503, "Las existencias no están actualizadas.".encode(), "text/plain")
                    items = [row for row in search(db, tenant, CatalogFilter()) if row["available"] > 0]
                cards = []
                for row in items:
                    searchable = normalize(" ".join(filter(None, (
                        row["sku"], row["reference"], variant_description(row),
                    ))))
                    if not all(word in searchable for word in words):
                        continue
                    detail = escape(variant_description(row))
                    price = format(row["retail"], ",").replace(",", ".")
                    link = f'<a href="{escape(row["link"])}">Ver variante</a>' if row["link"] else ""
                    photo = f'<a href="{escape(row["photo"])}">Ver foto</a>' if row["photo"] else ""
                    reference = f' · Ref. {escape(row["reference"])}' if row["reference"] else ""
                    cards.append(f"<li>{detail}{reference} · ${price} COP {link} {photo}</li>")
                results = f'<ul>{"".join(cards)}</ul>' if cards else '<p>No hay prendas disponibles con esa búsqueda.</p>'
                description = ("Disponibilidad consultada en Effi. El equipo confirma el apartado."
                               if inventory_ready is not None else "Prendas y precios ficticios de prueba.")
                page = ('<!doctype html><html lang="es"><head><meta charset="utf-8">'
                        '<meta name="viewport" content="width=device-width,initial-scale=1">'
                        '<title>Catálogo · Momentum</title><link rel="stylesheet" href="/style.css">'
                        '</head><body><main class="narrow"><h1>Catálogo Momentum</h1>'
                        f'<p>{description}</p>'
                        '<form method="get" action="/catalogo"><label for="q">Prenda, talla o referencia</label>'
                        f'<input id="q" name="q" maxlength="100" value="{escape(query)}">'
                        '<button>Buscar</button></form>'
                        f'{results}</main></body></html>')
                return self.reply(200, page.encode(), "text/html")
            if url.path == "/health":
                return self.reply(200, {"servicio": "momentum-whatsapp", "modo": cfg.mode})
            platform = social_platform(url.path)
            if url.path == "/webhook" or (platform and social_enabled(platform)):
                expected = getattr(cfg, platform + "_verify") if platform else cfg.verify
                query = parse_qs(url.query)
                token = query.get("hub.verify_token", [""])[0]
                challenge = query.get("hub.challenge", [""])[0]
                if (query.get("hub.mode") == ["subscribe"] and challenge.isascii() and challenge.isdecimal()
                        and len(challenge) <= 32 and hmac.compare_digest(token.encode(), expected.encode())):
                    return self.reply(200, challenge.encode(), "text/plain")
                return self.reply(403, {"error": "verificacion_invalida"})
            if url.path == "/confirmar":
                return self.asset("confirmar.html", "text/html")
            if url.path == "/confirmar.js":
                return self.asset("confirmar.js", "text/javascript")
            if url.path == "/style.css":
                return self.asset("style.css", "text/css")
            if staff_enabled() and url.path == "/equipo":
                return self.asset("equipo.html", "text/html")
            if staff_enabled() and url.path == "/equipo.js":
                return self.asset("equipo.js", "text/javascript")
            if staff_enabled() and url.path == "/equipo.css":
                return self.asset("equipo.css", "text/css")
            if staff_enabled() and url.path == "/momentum-logo.png":
                return self.asset("momentum-logo.png", "image/png")
            if url.path == "/equipo/comentarios" and instagram_enabled():
                return self.staff(url.path)
            if url.path == "/equipo/reporte":
                params = parse_qs(url.query)
                return self.staff(url.path, {"fecha": params.get("fecha", [None])[0],
                                             "csv": params.get("formato") == ["csv"]})
            if url.path == "/equipo/seguimiento-comercial":
                return self.staff(url.path)
            if url.path == "/equipo/casos":
                return self.staff(url.path)
            if url.path == "/equipo/crm":
                return self.staff(url.path)
            if url.path == "/equipo/adjunto":
                return self.staff_attachment(parse_qs(url.query))
            if url.path == "/equipo/respuestas-rapidas":
                return self.staff(url.path)
            if cfg.demo and url.path == "/":
                return self.asset("demo.html", "text/html")
            if cfg.demo and url.path == "/demo.js":
                return self.asset("demo.js", "text/javascript")
            if cfg.demo and url.path == "/demo/equipo":
                with store.transaction() as db:
                    result = snapshot(db, tenant)
                    result["casos"] = demo_cases(db, tenant)
                return self.reply(200, result)
            return self.reply(404, {"error": "ruta_no_disponible"})

        def do_POST(self):
            url = urlsplit(self.path)
            try:
                length = int(self.headers.get("Content-Length", ""))
                limit = attachments.REQUEST_LIMIT if url.path == "/equipo/responder" else 1048576
                if not 0 < length <= limit:
                    return self.reply(413, {"error": "tamano_invalido"})
                if length > 1048576:
                    with store.transaction() as db:
                        if not staff_enabled() or self.staff_identity(db) is None:
                            return self.reply(401, {"error": "credencial_invalida"})
                raw = self.rfile.read(length)
                platform = social_platform(url.path)
                if platform and social_enabled(platform):
                    supplied = self.headers.get("X-Hub-Signature-256", "")
                    if not hmac.compare_digest(supplied.encode(), signature(getattr(cfg, platform + "_secret"), raw).encode()):
                        return self.reply(401, {"error": "firma_invalida"})
                    delivery = getattr(cfg, "social_senders", {}).get(platform)
                    instagram.ingest(store, tenant, getattr(cfg, platform + "_account"), json.loads(raw),
                                     platform=platform, test_recipient=delivery.recipient if delivery else None)
                    return self.reply(200, {"recibido": True})
                if url.path == "/webhook":
                    supplied = self.headers.get("X-Hub-Signature-256", "")
                    if not hmac.compare_digest(supplied.encode(), signature(cfg.app_secret, raw).encode()):
                        return self.reply(401, {"error": "firma_invalida"})
                    payload = json.loads(raw)
                    observed = {} if not cfg.sim and staff_enabled() else None
                    batch = list(events(payload, cfg.waba, cfg.number, media_enabled=getattr(cfg, "media", None) is not None,
                                        observed=observed, require_recent=controlled_whatsapp()))
                    if controlled_whatsapp() and observed is None:
                        batch = [entry for entry in batch if entry[1] is None]
                    if not cfg.sim:
                        batch = [entry for entry in batch if entry[1] is None or entry[1] in cfg.recipients]
                        if observed:
                            observed = {sender: timestamp for sender, timestamp in observed.items() if sender in cfg.recipients}
                    enqueue(store, tenant, batch, observed)
                    return self.reply(200, {"recibido": True})
                if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    return self.reply(415, {"error": "se_requiere_json"})
                payload = json.loads(raw)
                if web_enabled() and url.path in {"/chat/sesion", "/chat/mensaje"}:
                    return self.web_chat(url.path, payload)
                if url.path in {"/bolsa/ver", "/bolsa/confirmar"}:
                    return self.bag(url.path, payload)
                if url.path == "/prueba/control":
                    return self.trial(payload)
                if url.path == "/equipo/comentarios/revisar" and instagram_enabled():
                    return self.staff(url.path, payload)
                if url.path in {"/equipo/sesion", "/equipo/salir"}:
                    return self.team_session(url.path)
                if url.path in {"/equipo/tomar", "/equipo/transferir", "/equipo/retomar-pedido",
                                "/equipo/historial", "/equipo/responder", "/equipo/cerrar-posventa",
                                "/equipo/simular-campana", "/equipo/nota", "/equipo/pausa",
                                "/equipo/devolver-asistente", "/equipo/liberar-caso", "/equipo/prioridad", "/equipo/seguimiento",
                                "/equipo/crm/cliente", "/equipo/crm/ficha", "/equipo/crm/pedido", "/equipo/intervenir",
                                "/equipo/respuestas-rapidas", "/equipo/crm/etiqueta", "/equipo/crm/bandeja",
                                "/equipo/crm/destacar"}:
                    return self.staff(url.path, payload)
                if cfg.demo and url.path == "/demo/mensaje":
                    return self.demo_message(payload)
                if cfg.demo and url.path == "/demo/asignar":
                    sender = DEMO_SENDERS[payload["cliente"]]
                    advisor = payload["asesor"]
                    if advisor not in DEMO_ADVISORS:
                        raise ValueError
                    with store.transaction() as db:
                        changed = team.claim_case(db, tenant, sender, advisor)
                        if changed:
                            store.record(db, tenant, "caso_asignado")
                    if not changed:
                        return self.reply(409, {"error": "caso_no_disponible"})
                    return self.reply(200, {"asesor": DEMO_ADVISORS[advisor]})
                if cfg.demo and url.path == "/demo/pausa":
                    value = payload["pausado"]
                    if type(value) is not bool:
                        raise ValueError
                    set_pause(store, tenant, value)
                    return self.reply(200, {"pausado": value})
            except (ValueError, TypeError, AttributeError, KeyError, TimeoutError):
                return self.reply(400, {"error": "solicitud_invalida"})
            return self.reply(404, {"error": "ruta_no_disponible"})

        def trial(self, payload):
            status = meta_trial.authorize_trial(cfg, self.headers.get("Authorization", ""))
            if status != 200:
                return self.reply(status, {"error": "control_no_disponible"})
            action = payload["accion"]
            if action == "estado":
                with store.transaction() as db:
                    result = snapshot(db, tenant)
                return self.reply(200, result)
            if action in {"pausar", "reanudar"}:
                set_pause(store, tenant, action == "pausar")
                return self.reply(200, {"pausada": action == "pausar"})
            if action == "preparar":
                result = meta_trial.first_purchase(store, tenant, next(iter(cfg.recipients)))
                if result is None:
                    return self.reply(409, {"error": "hay_una_bolsa_o_un_evento_pendiente"})
                return self.reply(200, result)
            raise ValueError

        def web_chat(self, path, payload=None):
            if path == "/chat/sesion":
                return self.reply(201, {"sesion": secrets.token_urlsafe(32)})
            auth = self.headers.get("Authorization", "")
            if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", auth):
                return self.reply(401, {"error": "sesion_invalida"})
            sender = "web:" + team.token_digest(auth[7:])
            if path == "/chat/adjunto":
                with store.transaction() as db:
                    saved = attachments.get(db, tenant, sender, payload.get("id", [""])[0], now() - history.RETENTION)
                return self.download(saved)
            if path == "/chat/historial":
                with store.transaction() as db:
                    messages = history.messages(db, tenant, sender)
                return self.reply(200, {"mensajes": messages})
            body, key = payload["mensaje"], payload["id"]
            if not isinstance(body, str) or not body.strip() or len(body) > 1000:
                raise ValueError
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", key):
                raise ValueError
            enqueue(store, tenant, [(sender + ":" + key, sender, body.strip(), "web", "queued")])
            return self.reply(202, {"recibido": True})

        def team_cookie(self):
            for field in self.headers.get("Cookie", "").split(";"):
                name, _, value = field.strip().partition("=")
                if name == TEAM_COOKIE:
                    return value
            return ""

        def team_session(self, path):
            if not staff_enabled():
                return self.reply(404, {"error": "ruta_no_disponible"})
            old = self.team_cookie()
            tab = self.headers.get("X-Momentum-Tab-Session", "")
            if path == "/equipo/salir":
                with store.transaction() as db:
                    team.end_session(db, tenant, old, tab)
                return self.reply(200, {"cerrada": True}, cookie="")
            with store.transaction() as db:
                identity = team.authenticate(db, tenant, self.headers.get("Authorization", ""))
                if identity is None:
                    return self.reply(401, {"error": "credencial_invalida"})
                token, tab = team.start_session(db, tenant, identity["username"], old, tab)
            return self.reply(200, {"iniciada": True, "pestana": tab}, cookie=token)

        def staff_identity(self, db):
            authorization = self.headers.get("Authorization", "")
            if authorization:
                return team.authenticate(db, tenant, authorization)
            return team.authenticate_session(db, tenant, self.team_cookie(),
                                             self.headers.get("X-Momentum-Tab-Session", ""))

        def download(self, saved):
            if saved is None:
                return self.reply(404, {"error": "adjunto_no_disponible"})
            return self.reply(200, saved["content"], "application/octet-stream", download_name=saved["name"])

        def staff_attachment(self, params):
            if not staff_enabled():
                return self.reply(404, {"error": "ruta_no_disponible"})
            sender = params.get("remitente", [""])[0]
            identifier = params.get("id", [""])[0]
            with store.transaction() as db:
                identity = self.staff_identity(db)
                if identity is None:
                    return self.reply(401, {"error": "credencial_invalida"})
                if not crm.contact_access(db, tenant, identity, sender):
                    return self.reply(403, {"error": "permiso_insuficiente"})
                saved = attachments.get(db, tenant, sender, identifier, now() - history.RETENTION)
            return self.download(saved)

        def staff(self, path, payload=None):
            if not staff_enabled():
                return self.reply(404, {"error": "ruta_no_disponible"})
            with store.transaction() as db:
                identity = self.staff_identity(db)
                if identity is None:
                    return self.reply(401, {"error": "credencial_invalida"})
                actor = identity["username"]
                if path == "/equipo/crm":
                    return self.reply(200, crm.workspace(db, tenant, identity))
                if path == "/equipo/crm/pedido":
                    order = crm.order_detail(db, tenant, identity, payload["clave"])
                    if order is None:
                        return self.reply(404, {"error": "pedido_no_disponible"})
                    return self.reply(200, order)
                if path == "/equipo/respuestas-rapidas":
                    if payload is not None:
                        if identity["role"] != "supervisor":
                            return self.reply(403, {"error": "permiso_insuficiente"})
                        team.save_quick_reply(db, tenant, payload["atajo"], payload["mensaje"])
                        store.record(db, tenant, "respuesta_rapida_actualizada", actor=actor)
                    return self.reply(200, {"respuestas": team.quick_replies(db, tenant)})
                if path in {"/equipo/crm/cliente", "/equipo/crm/ficha", "/equipo/crm/etiqueta", "/equipo/crm/bandeja",
                            "/equipo/crm/destacar"}:
                    sender = payload["remitente"]
                    if not isinstance(sender, str) or not crm.contact_access(db, tenant, identity, sender):
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    if path == "/equipo/crm/cliente":
                        if payload.get("marcar_leida") is True:
                            crm.change_inbox_preference(db, tenant, actor, sender, "leida")
                        detail = crm.contact_detail(db, tenant, sender)
                        if payload.get("incluir_pedidos") is True:
                            detail["pedidos"] = crm.orders_for(db, tenant, identity, sender=sender)
                        detail["envios"] = team.staff_deliveries(db, tenant, sender)
                        if not cfg.sim and sender in cfg.recipients:
                            deadline = min(cfg.trial_until, window_deadline(db, tenant, sender))
                            detail["ventana_whatsapp"] = {"abierta": deadline > now(), "vence": deadline or None}
                        detail["notas"] = (team.case_notes(db, tenant, sender)
                                           if team.can_open_case(db, tenant, sender, identity) else [])
                        starred = history.starred(db, tenant, actor, sender)
                        for entry in detail["mensajes"]:
                            if entry["id"] in starred:
                                entry["destacado"] = True
                        return self.reply(200, detail)
                    if path == "/equipo/crm/destacar":
                        if not history.change_star(db, tenant, actor, sender, payload["id"], payload["destacado"]):
                            return self.reply(409, {"error": "mensaje_original_no_disponible"})
                        return self.reply(200, {"destacado": payload["destacado"]})
                    if path == "/equipo/crm/etiqueta":
                        crm.change_contact_label(db, tenant, sender, payload["etiqueta"], payload["accion"])
                        store.record(db, tenant, "etiqueta_contacto_actualizada", actor=actor)
                        return self.reply(200, {"guardada": True})
                    if path == "/equipo/crm/bandeja":
                        crm.change_inbox_preference(db, tenant, actor, sender, payload["accion"])
                        return self.reply(200, {"guardada": True})
                    crm.save_profile(db, tenant, sender, payload["nombre"], payload["etiqueta"])
                    store.record(db, tenant, "ficha_cliente_actualizada", actor=actor)
                    return self.reply(200, {"guardada": True})
                if path == "/equipo/casos":
                    paused = db.execute("SELECT 1 FROM settings WHERE tenant=? AND paused=1", (tenant,)).fetchone()
                    return self.reply(200, {"usuario": actor, "rol": identity["role"], "instagram": instagram_enabled(),
                                            "pausado": bool(paused), "casos": team.list_cases(db, tenant, identity)})
                if path == "/equipo/pausa":
                    if identity["role"] != "supervisor":
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    value = payload["pausado"]
                    if type(value) is not bool:
                        raise ValueError
                    change_pause(db, store, tenant, value, actor=actor)
                    return self.reply(200, {"pausado": value})
                if path in {"/equipo/seguimiento-comercial", "/equipo/simular-campana"}:
                    if identity["role"] != "supervisor":
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    if path == "/equipo/seguimiento-comercial":
                        return self.reply(200, outreach.outreach_summary(db, tenant))
                    count = outreach.record_simulated_promotion(db, tenant, payload["campana"], payload["mensaje"])
                    if count:
                        store.record(db, tenant, "campana_simulada", actor=actor)
                    return self.reply(200, {"simulados": count})
                if path == "/equipo/reporte":
                    if identity["role"] != "supervisor":
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    try:
                        report = reports.daily_report(db, tenant, payload["fecha"])
                        if payload["csv"]:
                            return self.reply(200, reports.daily_report_csv(report), "text/csv")
                        report["cola_actual"] = reports.messaging_queue(db, tenant)
                        source = db.execute("SELECT inventory_at FROM catalog_sources WHERE tenant=?",
                                            (tenant,)).fetchone()
                        report["piloto"] = {
                            "inventario_importado_en": source["inventory_at"] if source else None,
                            "inventario_vigente": inventory_fresh(db, tenant) if source else False,
                            "catalogo_disponible": catalog_ready(db, tenant),
                            "inventario_effi": None if inventory_ready is None else (
                                "vigente" if inventory_ready.is_set()
                                and inventory_fresh(db, tenant, max_age=EFFI_STOCK_TTL) else "pendiente"
                            ),
                            "panel_ventas_configurado": bool(getattr(getattr(cfg, "panel", None), "sale_secret", "")),
                            "envio_social_configurado": [channel for channel in ("instagram", "facebook")
                                                       if channel in getattr(cfg, "social_senders", {})],
                        }
                        return self.reply(200, report)
                    except (ValueError, OverflowError):
                        return self.reply(400, {"error": "fecha_invalida"})
                if path.startswith("/equipo/comentarios"):
                    if identity["role"] != "supervisor":
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    if path == "/equipo/comentarios":
                        return self.reply(200, {"comentarios": instagram.comments(db, tenant)})
                    comment, decision, draft = payload["comentario"], payload["estado"], payload["borrador"]
                    if (not isinstance(comment, str) or len(comment) > 215 or not isinstance(decision, str)
                            or decision not in {"revisado", "descartado"} or not isinstance(draft, str)
                            or not 1 <= len(draft.strip()) <= 600):
                        raise ValueError
                    if not instagram.review(db, tenant, comment, decision, draft.strip(), actor):
                        return self.reply(409, {"error": "borrador_no_disponible"})
                    return self.reply(200, {"estado": decision})
                sender = payload["remitente"]
                if not isinstance(sender, str) or not (re.fullmatch(r"[1-9][0-9]{6,14}", sender)
                                                       or history.WEB_SENDER.fullmatch(sender)
                                                       or instagram.SENDER.fullmatch(sender)):
                    raise ValueError
                if path == "/equipo/intervenir":
                    if identity["role"] != "supervisor":
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    if not team.take_conversation(db, tenant, sender, actor):
                        return self.reply(409, {"error": "conversacion_no_disponible"})
                    store.record(db, tenant, "conversacion_intervenida", actor=actor)
                    return self.reply(200, {"asesor": actor})
                if path in {"/equipo/historial", "/equipo/responder", "/equipo/nota"}:
                    if not team.can_open_case(db, tenant, sender, identity):
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    if path == "/equipo/historial":
                        lines = sales.cart_lines(db, tenant, sender)
                        return self.reply(200, {"mensajes": history.messages(db, tenant, sender),
                                                "notas": team.case_notes(db, tenant, sender),
                                                "envios": team.staff_deliveries(db, tenant, sender),
                                                "carrito": sales.review_cart(db, tenant, lines) if lines else None})
                    if path == "/equipo/nota":
                        note = payload["nota"]
                        if not isinstance(note, str) or not 1 <= len(note.strip()) <= 500:
                            raise ValueError
                        team.add_case_note(db, tenant, sender, actor, note.strip())
                        store.record(db, tenant, "nota_interna_registrada", actor=actor)
                        return self.reply(201, {"guardada": True})
                    quote, forward, upload = payload.get("citar"), payload.get("reenviar"), payload.get("adjunto")
                    if forward is not None and (quote is not None or upload is not None):
                        raise ValueError
                    platform = {"ig": "instagram", "fb": "facebook"}.get(sender.split(":", 1)[0])
                    whatsapp = not cfg.sim
                    delivery = cfg.sender if whatsapp else getattr(cfg, "social_senders", {}).get(platform)
                    if whatsapp and sender not in cfg.recipients:
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    key = payload.get("id")
                    event_key = None
                    if any(value is not None for value in (key, delivery, quote, forward, upload)):
                        if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{16,64}", key):
                            raise ValueError
                        event_key = f"staff-reply:{sender}:{key}"
                        existing = db.execute("SELECT 1 FROM events WHERE tenant=? AND key=?",
                                              (tenant, event_key)).fetchone()
                        if existing:
                            return (self.reply(202, {"encolado": True}) if delivery is not None
                                    else self.reply(200, {"recibido": True}))
                    reference = None
                    message = payload.get("mensaje")
                    if forward is not None:
                        origin = forward["remitente"]
                        if not isinstance(origin, str) or origin == sender:
                            raise ValueError
                        if not crm.contact_access(db, tenant, identity, origin):
                            return self.reply(403, {"error": "permiso_insuficiente"})
                        original = history.find_message(db, tenant, origin, forward["id"])
                        if original is None:
                            return self.reply(409, {"error": "mensaje_original_no_disponible"})
                        if original["attachment"]:
                            return self.reply(409, {"error": "reenvio_adjunto_no_disponible"})
                        message = original["body"]
                        if history.PRIVATE_ORDER.search(message):
                            return self.reply(409, {"error": "mensaje_de_pedido_privado"})
                        reference = history.FORWARDED
                    elif quote is not None:
                        if history.find_message(db, tenant, sender, quote) is None:
                            return self.reply(409, {"error": "mensaje_original_no_disponible"})
                        reference = quote
                    if not isinstance(message, str) or len(message) > 1000 or (not message.strip() and upload is None):
                        return self.reply(400, {"error": "mensaje_invalido"})
                    message = message if forward is not None else message.strip()
                    file = None
                    if upload is not None:
                        if delivery is not None and not whatsapp:
                            return self.reply(409, {"error": "adjunto_envio_no_disponible"})
                        try:
                            file = attachments.decode(upload)
                        except ValueError:
                            return self.reply(400, {"error": "adjunto_invalido"})
                        if whatsapp and file[1] not in delivery.ATTACHMENT_TYPES:
                            return self.reply(400, {"error": "adjunto_whatsapp_invalido"})
                    if delivery is not None:
                        if ((not whatsapp and not delivery.permits(sender)) or not window_open(db, tenant, sender)
                                or db.execute("SELECT 1 FROM settings WHERE tenant=? AND paused=1", (tenant,)).fetchone()):
                            return self.reply(409, {"error": "envio_social_no_disponible"})
                        kind = "staff_whatsapp_reply" if whatsapp else "staff_social_reply"
                        seq = db.execute("""
                            INSERT INTO events(tenant,key,kind,state) VALUES(?,?,?,'done') RETURNING seq
                        """, (tenant, event_key, kind)).fetchone()["seq"]
                        identifier = attachments.save(db, tenant, sender, file) if file else None
                        db.execute("""INSERT INTO outbound(event,tenant,sender,body,state,message_reference,attachment)
                            VALUES(?,?,?,?,'pending',?,?)""", (seq, tenant, sender, message, reference, identifier))
                        if whatsapp:
                            history.append(db, tenant, sender, "asesor", message, reference, identifier, delivery_event=seq)
                        store.record(db, tenant, "respuesta_whatsapp_encolada" if whatsapp else "respuesta_social_encolada", actor=actor)
                        return self.reply(202, {"encolado": True})
                    if event_key:
                        db.execute("INSERT INTO events(tenant,key,kind,state) VALUES(?,?,'staff_test_reply','done')",
                                   (tenant, event_key))
                    identifier = attachments.save(db, tenant, sender, file) if file else None
                    history.append(db, tenant, sender, "asesor", message, reference, identifier)
                    actions = {"ig": "respuesta_social_simulada", "fb": "respuesta_social_simulada",
                               "web": "respuesta_web_asesor"}
                    action = actions.get(sender.split(":", 1)[0], "respuesta_whatsapp_simulada")
                    store.record(db, tenant, action, actor=actor)
                    return self.reply(200, {"recibido": True})
                if path == "/equipo/liberar-caso":
                    if not team.can_open_case(db, tenant, sender, identity):
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    db.execute("DELETE FROM case_assignments WHERE tenant=? AND sender=?", (tenant, sender))
                    store.record(db, tenant, "caso_liberado", actor=actor)
                    return self.reply(200, {"liberado": True})
                if path == "/equipo/prioridad":
                    if not team.can_open_case(db, tenant, sender, identity):
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    priority = payload["prioridad"]
                    if priority not in ("normal", "alta"):
                        raise ValueError
                    if team.prioritize_case(db, tenant, sender, priority):
                        store.record(db, tenant, "prioridad_caso_" + priority, actor=actor)
                    return self.reply(200, {"prioridad": priority})
                if path == "/equipo/seguimiento":
                    if not team.can_open_case(db, tenant, sender, identity):
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    day = payload["fecha"]
                    if team.set_followup(db, tenant, sender, day):
                        store.record(db, tenant, "seguimiento_caso_actualizado", actor=actor)
                    return self.reply(200, {"seguimiento_actualizado": True})
                if path == "/equipo/cerrar-posventa":
                    if not team.can_open_case(db, tenant, sender, identity):
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    if not team.close_post_sale(db, tenant, sender, identity):
                        return self.reply(409, {"error": "caso_no_disponible"})
                    store.record(db, tenant, "posventa_cerrada", actor=actor)
                    return self.reply(200, {"cerrado": True})
                if path == "/equipo/devolver-asistente":
                    if not team.can_open_case(db, tenant, sender, identity):
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    if not team.return_to_assistant(db, tenant, sender, identity):
                        return self.reply(409, {"error": "caso_no_disponible"})
                    store.record(db, tenant, "caso_devuelto_al_asistente", actor=actor)
                    return self.reply(200, {"asistente": True})
                if path == "/equipo/retomar-pedido":
                    if getattr(cfg, "panel", None) is None:
                        return self.reply(404, {"error": "ruta_no_disponible"})
                    if panel_pilot() and (sender not in cfg.recipients or not window_open(db, tenant, sender)):
                        return self.reply(409, {"error": "envio_social_no_disponible"})
                    target = actor
                    changed = team.resume_panel_case(db, tenant, sender, identity, "panel:" + uuid.uuid4().hex)
                    action = "reconsulta_panel_en_cola"
                elif path == "/equipo/transferir":
                    if identity["role"] != "supervisor":
                        return self.reply(403, {"error": "permiso_insuficiente"})
                    current, target = payload["desde"], payload["hacia"]
                    if not all(isinstance(name, str) and team.USERNAME.fullmatch(name)
                               for name in (current, target)):
                        raise ValueError
                    changed = team.transfer_case(db, tenant, sender, current, target)
                    action = "caso_transferido"
                else:
                    target = actor
                    changed = team.claim_case(db, tenant, sender, actor)
                    action = "caso_asignado"
                if changed:
                    store.record(db, tenant, action, actor=actor)
            if not changed:
                return self.reply(409, {"error": "caso_no_disponible"})
            return self.reply(200, {"asesor": target})

        def bag(self, path, payload):
            token = payload["acceso"]
            if not isinstance(token, str) or not re.fullmatch(r"(?:f\.)?[A-Za-z0-9_-]{43}", token):
                return self.reply(404, {"error": "enlace_no_disponible"})
            form = token.startswith("f.")
            if form:
                code = payload.get("codigo", "")
                if not cfg.sim or not isinstance(code, str) or not hmac.compare_digest(
                    store.form_code(token).encode(), code.strip().upper().encode()
                ):
                    return self.reply(404, {"error": "acceso_no_disponible"})
            with store.transaction() as db:
                bag = store.authorize_link(db, tenant, token)
                if bag is None:
                    result = None
                else:
                    result = {"bolsa": bag["id"], "prendas": bag["item"], "cop": bag["cop"],
                              "confirmada": bag["confirmed"] is not None}
                    if path.endswith("/confirmar"):
                        if form and not result["confirmada"]:
                            fields = [payload.get(key) for key in ("nombre", "municipio", "direccion")]
                            if not all(isinstance(v, str) and 2 <= len(v.strip()) <= 160
                                       and v.strip().isprintable() for v in fields):
                                return self.reply(400, {"error": "datos_invalidos"})
                            db.execute("INSERT INTO order_details VALUES(?,?,?,?,?)",
                                       (tenant, bag["id"], *(v.strip() for v in fields)))
                        result["actualizada"] = store.confirm(db, tenant, bag["id"], bag["owner"], "enlace")
                        result["confirmada"] = True
            if result is None:
                return self.reply(404, {"error": "enlace_no_disponible"})
            return self.reply(200, result)

        def demo_message(self, payload):
            sender = DEMO_SENDERS[payload["cliente"]]
            body = payload["mensaje"]
            if not isinstance(body, str) or not body.strip() or len(body) > 2048:
                raise ValueError
            key = "message:" + str(uuid.uuid4())
            enqueue(store, tenant, [(key, sender, body, "message", "queued")])
            return self.reply(202, {"evento": key})

    def demo_status(self):
        query = parse_qs(urlsplit(self.path).query)
        key = query.get("evento", [""])[0]
        with store.transaction() as db:
            row = db.execute("""
                SELECT events.state, outbound.body FROM events LEFT JOIN outbound ON outbound.event=events.seq
                WHERE events.tenant=? AND events.key=?
            """, (tenant, key)).fetchone()
        return self.reply(200, dict(row)) if row else self.reply(404, {"error": "evento_no_disponible"})

    # El estado del emisor falso solo existe en la consola de simulación.
    class DemoHandler(Handler):
        def do_GET(self):
            if urlsplit(self.path).path == "/demo/respuesta":
                return demo_status(self)
            return super().do_GET()

    return ThreadingHTTPServer((cfg.host, cfg.port), DemoHandler if cfg.demo else Handler)


def set_pause(store, tenant, value):
    with store.transaction() as db:
        change_pause(db, store, tenant, value)


def change_pause(db, store, tenant, value, *, actor=None):
    db.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(tenant) DO UPDATE SET paused=excluded.paused",
               (tenant, int(value)))
    if value:
        db.execute("""
            UPDATE chats SET stage='team',candidate=NULL,shared=NULL,
                reason=CASE WHEN stage='team' AND reason IS NOT NULL THEN reason ELSE 'derivada_por_pausa' END
            WHERE tenant=? AND sender IN (
                SELECT outbound.sender FROM outbound LEFT JOIN events ON events.seq=outbound.event
                WHERE outbound.tenant=? AND outbound.state='pending'
                  AND COALESCE(events.kind,'')<>'social_cart_reminder')
        """, (tenant, tenant))
        db.execute("UPDATE outbound SET state='blocked',body='',video_id=NULL WHERE tenant=? AND state='pending'",
                   (tenant,))
        attachments.discard_unlinked(db, tenant)
    store.record(db, tenant, "pausa_activada" if value else "pausa_desactivada", actor=actor)


def run(cfg, store):
    stop = threading.Event()
    worker_failed = threading.Event()
    terminating = False
    effi_feed = getattr(cfg, "effi_inventory", None)
    inventory_ready = threading.Event() if effi_feed else None

    def terminate(*_):
        nonlocal terminating
        terminating = True

    def refresh_inventory():
        while not stop.is_set() and (cfg.sim or now() < cfg.trial_until):
            try:
                effi_feed.refresh(store, cfg.tenant)
                inventory_ready.set()
            except (OSError, ValueError, sqlite3.Error, HTTPException) as error:
                logging.warning("Inventario Effi sin actualizar (%s)", type(error).__name__)
            stop.wait(60)

    def work():
        next_cart_check = 0
        while not stop.is_set():
            try:
                started = monotonic()
                if getattr(cfg, "cart_followup_test", False) and started >= next_cart_check:
                    outreach.queue_simulated_cart_reminder(store, cfg.tenant, social_senders=cfg.social_senders)
                    next_cart_check = started + 30
                team_active = cfg.team_test and (cfg.sim or now() < getattr(cfg, "trial_until", 0))
                panel = cfg.panel if cfg.sim or team_active else None
                inbound = process_one(store, cfg.tenant, cfg.sim, cfg.classifier, panel, team_active,
                                      cfg.media, cfg.test_video, cfg.social_senders,
                                      effi_inventory=None if inventory_ready is None else inventory_ready.is_set(),
                                      stock_lookup=getattr(effi_feed, "lookup_reply", None) if cfg.sim or team_active else None)
                processed = monotonic()
                outbound = (cfg.sender or cfg.social_senders) and send_one(
                    store, cfg.tenant, cfg.sender, cfg.social_senders,
                    whatsapp_staff_until=getattr(cfg, "trial_until", 0) if cfg.team_test and not cfg.sim else 0,
                    whatsapp_panel_test=not cfg.sim and (getattr(cfg, "panel_pilot", False) or effi_feed is not None),
                    composer=cfg.classifier if team_active and not cfg.sim else None)
                if outbound:
                    logging.warning("Prueba de mensajería: procesamiento %.2f s, envío a Meta %.2f s",
                                    processed - started, monotonic() - processed)
                if not (inbound or outbound):
                    stop.wait(0.15)
            except Exception:
                logging.error("Error del trabajador. Se detuvo el proceso para recuperar la cola.")
                worker_failed.set()
                stop.set()

    with open(Path(cfg.path).resolve().with_suffix(".worker.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if effi_feed is None and getattr(cfg, "panel_pilot", False) and cfg.panel.sale_secret:
            with store.transaction() as db:
                if not source_managed(db, cfg.tenant) and not catalog_ready(db, cfg.tenant):
                    seed_catalog(db, cfg.tenant)
        recover_outbound(store, cfg.tenant)
        with create_server(cfg, store, inventory_ready=inventory_ready) as server:
            server.timeout = 0.25
            worker = threading.Thread(target=work)
            inventory_worker = threading.Thread(target=refresh_inventory) if effi_feed else None
            previous_sigterm = signal.signal(signal.SIGTERM, terminate)
            try:
                worker.start()
                if inventory_worker:
                    inventory_worker.start()
                while not terminating and not stop.is_set():
                    server.handle_request()
            finally:
                stop.set()
                worker.join()
                if inventory_worker:
                    inventory_worker.join()
                signal.signal(signal.SIGTERM, previous_sigterm)
    if worker_failed.is_set():
        raise RuntimeError("El trabajador de mensajería se detuvo")
