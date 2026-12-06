import fcntl
import hmac
import json
import logging
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .store import Store
from .transport import enqueue, events, process_one, recover_outbound, send_one, signature

STATIC = Path(__file__).with_name("static")
DEMO_SENDERS = {
    "habitual": "15550100001", "primera": "15550100002",
    "duplicado": "15550100003", "distinto": "15550100004", "venta": "15550100005",
}


def snapshot(db, tenant):
    return {
        "bolsas": [dict(row) for row in db.execute(
            "SELECT id,confirmed IS NOT NULL AS confirmada FROM bags WHERE tenant=? ORDER BY id", (tenant,))],
        "casos_en_atencion": db.execute(
            "SELECT COUNT(*) FROM chats WHERE tenant=? AND stage='team'", (tenant,)).fetchone()[0],
        "pausado": bool(db.execute(
            "SELECT 1 FROM settings WHERE tenant=? AND paused=1", (tenant,)).fetchone()),
        "auditoria": [dict(row) for row in db.execute(
            "SELECT action,bag FROM audit WHERE tenant=? ORDER BY seq DESC LIMIT 20", (tenant,))],
    }


def create_server(cfg, store):
    tenant = cfg.tenant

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
            if cfg.demo and url.path == "/":
                return self.asset("demo.html", "text/html")
            if cfg.demo and url.path == "/demo.js":
                return self.asset("demo.js", "text/javascript")
            if cfg.demo and url.path == "/demo/equipo":
                with store.transaction() as db:
                    result = snapshot(db, tenant)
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
                if cfg.demo and url.path == "/demo/mensaje":
                    return self.demo_message(payload)
                if cfg.demo and url.path == "/demo/pausa":
                    value = payload["pausado"]
                    if type(value) is not bool:
                        raise ValueError
                    set_pause(store, tenant, value)
                    return self.reply(200, {"pausado": value})
            except (ValueError, TypeError, AttributeError, KeyError, TimeoutError):
                return self.reply(400, {"error": "solicitud_invalida"})
            return self.reply(404, {"error": "ruta_no_disponible"})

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
                        result["actualizada"] = store.confirm(db, tenant, bag["id"], bag["owner"])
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
                inbound = process_one(store, cfg.tenant, cfg.sim, cfg.classifier)
                outbound = cfg.sender and send_one(store, cfg.tenant, cfg.sender)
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
