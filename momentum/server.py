import fcntl
import hmac
import json
import logging
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from . import meta_trial, team
from .store import Store
from .transport import enqueue, events, process_one, recover_outbound, send_one, signature

STATIC = Path(__file__).with_name("static")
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


def create_server(cfg, store):
    tenant = cfg.tenant

    def staff_enabled():
        return cfg.sim and not cfg.demo and getattr(cfg, "team_test", False)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *_args):
            # No registrar rutas, cabeceras, remitentes, mensajes o enlaces.
            pass

        def reply(self, status, content, mime="application/json"):
            if not isinstance(content, bytes):
                content = json.dumps(content, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; style-src 'self'; "
                             "connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(content)

        def asset(self, filename, mime):
            self.reply(200, (STATIC / filename).read_bytes(), mime)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/health":
                return self.reply(200, {"servicio": "momentum-whatsapp", "modo": cfg.mode})
            if url.path == "/webhook":
                query = parse_qs(url.query)
                token = query.get("hub.verify_token", [""])[0]
                challenge = query.get("hub.challenge", [""])[0]
                if (query.get("hub.mode") == ["subscribe"] and challenge.isascii() and challenge.isdecimal()
                        and len(challenge) <= 32 and hmac.compare_digest(token.encode(), cfg.verify.encode())):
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
            if url.path == "/equipo/casos":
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
                if not 0 < length <= 1048576:
                    return self.reply(413, {"error": "tamano_invalido"})
                raw = self.rfile.read(length)
                if url.path == "/webhook":
                    supplied = self.headers.get("X-Hub-Signature-256", "")
                    if not hmac.compare_digest(supplied.encode(), signature(cfg.app_secret, raw).encode()):
                        return self.reply(401, {"error": "firma_invalida"})
                    payload = json.loads(raw)
                    batch = list(events(payload, cfg.waba, cfg.number))
                    if not cfg.sim:
                        batch = [entry for entry in batch if entry[1] is None or entry[1] in cfg.recipients]
                    enqueue(store, tenant, batch)
                    return self.reply(200, {"recibido": True})
                if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    return self.reply(415, {"error": "se_requiere_json"})
                payload = json.loads(raw)
                if url.path in {"/bolsa/ver", "/bolsa/confirmar"}:
                    return self.bag(url.path, payload["acceso"])
                if url.path == "/prueba/control":
                    return self.trial(payload)
                if url.path in {"/equipo/tomar", "/equipo/transferir"}:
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

        def staff(self, path, payload=None):
            if not staff_enabled():
                return self.reply(404, {"error": "ruta_no_disponible"})
            with store.transaction() as db:
                identity = team.authenticate(db, tenant, self.headers.get("Authorization", ""))
                if identity is None:
                    return self.reply(401, {"error": "credencial_invalida"})
                actor = identity["username"]
                if path == "/equipo/casos":
                    return self.reply(200, {"usuario": actor, "rol": identity["role"], "casos": team.list_cases(db, tenant, identity)})
                sender = payload["remitente"]
                if not isinstance(sender, str) or not re.fullmatch(r"[1-9][0-9]{6,14}", sender):
                    raise ValueError
                if path == "/equipo/transferir":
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

        def bag(self, path, token):
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
                return self.reply(404, {"error": "enlace_no_disponible"})
            with store.transaction() as db:
                bag = store.authorize_link(db, tenant, token)
                if bag is None:
                    result = None
                else:
                    result = {"bolsa": bag["id"], "prendas": bag["item"], "cop": bag["cop"],
                              "confirmada": bag["confirmed"] is not None}
                    if path.endswith("/confirmar"):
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
        db.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(tenant) DO UPDATE SET paused=excluded.paused",
                   (tenant, int(value)))
        if value:
            db.execute("""
                UPDATE chats SET stage='team',candidate=NULL,shared=NULL WHERE tenant=?
                AND sender IN (SELECT sender FROM outbound WHERE tenant=? AND state='pending')
            """, (tenant, tenant))
            db.execute("UPDATE outbound SET state='blocked',body='' WHERE tenant=? AND state='pending'",
                       (tenant,))
        store.record(db, tenant, "pausa_activada" if value else "pausa_desactivada")


def run(cfg, store):
    stop = threading.Event()

    def work():
        while not stop.is_set():
            try:
                started = monotonic()
                inbound = process_one(store, cfg.tenant, cfg.sim, cfg.classifier)
                processed = monotonic()
                outbound = cfg.sender and send_one(store, cfg.tenant, cfg.sender)
                if outbound:
                    logging.warning("Prueba WhatsApp: procesamiento %.2f s, envío a Meta %.2f s",
                                    processed - started, monotonic() - processed)
                if not (inbound or outbound):
                    stop.wait(0.15)
            except Exception:
                logging.error("Error del trabajador. Se detuvo el proceso para recuperar la cola.")
                stop.set()
                server.shutdown()

    with open(Path(cfg.path).resolve().with_suffix(".worker.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        recover_outbound(store, cfg.tenant)
        with create_server(cfg, store) as server:
            worker = threading.Thread(target=work)
            worker.start()
            try:
                server.serve_forever()
            finally:
                stop.set()
                worker.join()
