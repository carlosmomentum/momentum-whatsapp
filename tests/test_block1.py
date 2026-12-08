import concurrent.futures
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from momentum import team
from momentum.intents import OpenAIIntents
from momentum.server import create_server, set_pause, snapshot
from momentum.store import Store
from momentum.transport import MetaTestSender, process_one, recover_outbound, send_one, signature


TENANT = "momentum"
KNOWN = "15550100001"
NEW = "15550100002"
CODE = "MOM-DEMO-Q7K2P9F4"


def payload(messages=(), statuses=(), waba="SIM-WABA", number="SIM-NUMBER"):
    return {"object": "whatsapp_business_account", "entry": [{
        "id": waba, "changes": [{"field": "messages", "value": {
            "metadata": {"phone_number_id": number},
            "messages": [{"id": key, "from": phone, "type": "text", "text": {"body": body}}
                         for key, phone, body in messages],
            "statuses": [{"id": key, "status": status} for key, status in statuses],
        }}],
    }]}


class BlockOne(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = SimpleNamespace(tenant=TENANT, host="127.0.0.1", port=0, sim=True, demo=True,
                                   mode="sim", waba="SIM-WABA", number="SIM-NUMBER",
                                   verify="verify", app_secret="signed")
        self.store = Store(Path(self.tmp.name) / "test.sqlite", "data", "http://127.0.0.1")
        self.store.seed(TENANT)
        self.server = create_server(self.cfg, self.store)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.store.base_url = self.base
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.seq = 0

    def stop_server(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def request(self, path, data=None, signed=None, token=None):
        raw = None if data is None else json.dumps(data).encode()
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        if signed is not None:
            headers["X-Hub-Signature-256"] = signature(signed, raw)
        try:
            result = urlopen(Request(self.base + path, data=raw, headers=headers), timeout=3)
        except HTTPError as error:
            result = error
        with result:
            raw = result.read()
            return result.status, json.loads(raw) if result.headers.get_content_type() == "application/json" else raw

    def webhook(self, data, secret="signed"):
        return self.request("/webhook", data, secret)

    def message(self, phone, body):
        self.seq += 1
        key = f"message:m{self.seq}"
        self.assertEqual(200, self.webhook(payload([(key[8:], phone, body)]))[0])
        self.assertTrue(process_one(self.store, TENANT, True))
        return self.request("/demo/respuesta?" + urlencode({"evento": key}))[1]["body"]

    def token(self, reply):
        self.assertIn("/confirmar#", reply)
        return reply.rsplit("#", 1)[1]

    def bag(self, token, action="ver"):
        return self.request("/bolsa/" + action, {"acceso": token})

    def test_meta_challenge_signature_origin_and_malformed(self):
        params = {"hub.mode": "subscribe", "hub.verify_token": "verify", "hub.challenge": "310"}
        self.assertEqual((200, b"310"), self.request("/webhook?" + urlencode(params)))
        params["hub.verify_token"] = "other"
        self.assertEqual(403, self.request("/webhook?" + urlencode(params))[0])
        valid = [(1, KNOWN, "Hice un pedido")]
        self.assertEqual(401, self.webhook(payload(), "wrong")[0])
        self.assertEqual(401, self.request("/webhook", payload())[0])
        self.assertEqual(400, self.webhook({"object": "whatsapp_business_account", "entry": None})[0])
        for data in (payload(valid, waba="other"), payload(valid, number="other")):
            self.assertEqual(200, self.webhook(data)[0])
        self.assertFalse(process_one(self.store, TENANT, True))

    def test_known_signed_to_correct_bag_then_chat_and_link_confirm_once(self):
        self.assertIn("¿Querés", self.message(KNOWN, "Hola"))
        token = self.token(self.message(KNOWN, "Sí, por favor"))
        self.assertEqual("LIVE-101", self.bag(token)[1]["bolsa"])
        self.assertIn("confirmada", self.message(KNOWN, "Sí, confirmo mi pedido"))
        first = self.team()["bolsas"][0]
        self.assertEqual("chat", first["origen_confirmacion"])
        self.assertGreater(first["confirmada_en"], 0)
        self.assertFalse(self.bag(token, "confirmar")[1]["actualizada"])
        self.assertEqual(first, self.team()["bolsas"][0])
        self.assertEqual(1, [event["action"] for event in self.team()["auditoria"]].count("confirmada"))

    def test_first_purchase_and_parallel_confirmation(self):
        self.assertIn("nombre", self.message(NEW, "Hola, hice una compra en el live"))
        self.assertIn("código", self.message(NEW, "Ana Pérez"))
        token = self.token(self.message(NEW, "Mi código es " + CODE))
        self.assertEqual("LIVE-204", self.bag(token)[1]["bolsa"])
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as workers:
            results = list(workers.map(lambda _: self.bag(token, "confirmar"), range(5)))
        self.assertEqual(1, sum(bag["actualizada"] for _, bag in results))
        self.assertTrue(all(bag["confirmada"] for _, bag in results))
        self.assertEqual("enlace", self.team()["bolsas"][1]["origen_confirmacion"])

    def test_existing_confirmation_keeps_timestamp_when_upgrading_database(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "anterior.sqlite"
            with sqlite3.connect(path) as original:
                original.execute("""
                    CREATE TABLE bags (tenant TEXT, id TEXT, name TEXT, item TEXT, cop INTEGER,
                        owner TEXT, code TEXT, code_expires INTEGER, confirmed INTEGER,
                        PRIMARY KEY(tenant,id))
                """)
                original.execute("INSERT INTO bags(tenant,id,confirmed) VALUES(?,?,?)",
                                 (TENANT, "LIVE-OLD", 1713376000))

            upgraded = Store(path, "prueba", "http://localhost")
            with upgraded.transaction() as db:
                row = snapshot(db, TENANT)["bolsas"][0]
            self.assertEqual(1713376000, row["confirmada_en"])
            self.assertIsNone(row["origen_confirmacion"])

    def test_name_and_wrong_number_never_authorize(self):
        replies = [self.message(phone, f"Soy {name} y busco mi pedido")
                   for phone, name in [("15550100003", "Camila Torres"), ("15550100004", "Laura Ríos"),
                                       ("15550100005", "Nadie"), (NEW, "Ana Pérez")]]
        self.assertEqual(1, len(set(replies)))
        self.assertNotIn("LIVE-", replies[0])
        self.assertNotIn("/confirmar", self.message("15550100004", CODE))
        self.assertIn("equipo", self.message("15550100004", CODE))
        self.assertIsNone(self.message("15550100004", "Hola hice un pedido"))
        self.assertIn("equipo", self.message("15550100003", "No tengo el código"))

    def test_expired_and_revoked_code(self):
        for value in (0, None):
            with self.store.transaction() as db:
                db.execute("DELETE FROM chats WHERE sender=?", (NEW,))
                if value is None:
                    db.execute("UPDATE bags SET code=NULL WHERE id='LIVE-204'")
                else:
                    db.execute("UPDATE bags SET code_expires=? WHERE id='LIVE-204'", (value,))
            self.assertIn("código", self.message(NEW, "Soy Ana Pérez"))
            self.assertIn("No pude verificar", self.message(NEW, CODE))
            self.assertIn("equipo", self.message(NEW, CODE))

    def test_direct_access_expiry_revocation_and_tenant_scope(self):
        self.assertEqual(404, self.bag("LIVE-101")[0])
        self.assertEqual(404, self.bag("A" * 43)[0])
        self.assertNotIn(b"camisetas", self.request("/confirmar")[1])
        token = self.token(self.message(KNOWN, "Hice un pedido"))
        with self.store.transaction() as db:
            self.assertIsNone(self.store.authorize_link(db, "otra", token))
            db.execute("UPDATE links SET expires=0")
        self.assertEqual(404, self.bag(token)[0])
        token = self.token(self.message(KNOWN, "Hice un pedido"))
        with self.store.transaction() as db:
            db.execute("UPDATE links SET revoked=1")
        self.assertEqual(404, self.bag(token, "confirmar")[0])

    def test_two_open_bags_and_unrequested_confirmation(self):
        self.assertNotIn("confirmada", self.message(KNOWN, "confirmo"))
        with self.store.transaction() as db:
            db.execute("UPDATE bags SET owner=? WHERE id='LIVE-204'", (KNOWN,))
        self.assertIn("equipo", self.message(KNOWN, "Hice un pedido"))
        self.assertFalse(any(bag["confirmada"] for bag in self.team()["bolsas"]))

    def test_duplicate_events_states_and_durable_restart(self):
        data = payload([("repeat", KNOWN, "Hice un pedido")], [("status", "sent"), ("status", "read")])
        self.assertEqual(200, self.webhook(data)[0])
        self.assertEqual(200, self.webhook(data)[0])
        db_path = self.store.path
        with self.store.transaction() as db:
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM outbound").fetchone()[0])
        reopened = Store(db_path, "data", self.base)
        self.assertTrue(process_one(reopened, TENANT, True))
        self.assertFalse(process_one(reopened, TENANT, True))
        with reopened.transaction() as db:
            self.assertEqual(3, db.execute("SELECT COUNT(*) FROM events").fetchone()[0])
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM outbound").fetchone()[0])
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM events WHERE body IS NOT NULL OR sender IS NOT NULL").fetchone()[0])

    def test_pause_handoff_sales_and_company_isolation(self):
        self.store.seed("otra")
        set_pause(self.store, TENANT, True)
        self.assertIsNone(self.message(KNOWN, "Hice un pedido"))
        set_pause(self.store, TENANT, False)
        self.assertIsNone(self.message(KNOWN, "Hice un pedido"))
        self.assertIn("precios", self.message(NEW, "¿Qué precios tienen?"))
        self.assertEqual(2, self.team()["casos_en_atencion"])
        with self.store.transaction() as db:
            self.assertEqual(0, snapshot(db, "otra")["casos_en_atencion"])
            self.assertEqual([], snapshot(db, "otra")["auditoria"])

    def test_processing_failure_rolls_back_and_retries_before_handoff(self):
        self.webhook(payload([("fail", KNOWN, "Hice un pedido"), ("later", KNOWN, "Hola")]))
        with patch("momentum.transport.respond", side_effect=RuntimeError("dato privado")):
            for attempt in range(1, 4):
                self.assertTrue(process_one(self.store, TENANT, True))
                with self.store.transaction() as db:
                    row = db.execute("SELECT attempts,state FROM events WHERE key='message:fail'").fetchone()
                    self.assertEqual(attempt, row["attempts"])
                    self.assertEqual("failed" if attempt == 3 else "queued", row["state"])
                if attempt < 3:
                    self.assertFalse(process_one(self.store, TENANT, True))
                    with self.store.transaction() as db:
                        db.execute("UPDATE events SET due=0")
        self.assertTrue(process_one(self.store, TENANT, True))
        self.assertEqual(1, self.team()["casos_en_atencion"])
        self.assertNotIn("dato privado", str(self.team()))

    def test_meta_sender_retries_only_explicit_throttle_and_stops_on_uncertainty(self):
        self.webhook(payload([("meta", KNOWN, "Hice un pedido")]))
        self.assertTrue(process_one(self.store, TENANT, False))
        sender = SimpleNamespace(send=lambda *_: ("retry", None))
        self.assertTrue(send_one(self.store, TENANT, sender))
        self.assertFalse(send_one(self.store, TENANT, sender))
        with self.store.transaction() as db:
            db.execute("UPDATE outbound SET due=0")
        sender.send = lambda *_: ("uncertain", None)
        self.assertTrue(send_one(self.store, TENANT, sender))
        self.assertFalse(send_one(self.store, TENANT, sender))
        self.assertEqual(1, self.team()["casos_en_atencion"])
        with self.store.transaction() as db:
            self.assertEqual(("uncertain", "", 2), tuple(db.execute("SELECT state,body,attempts FROM outbound").fetchone()))
            db.execute("UPDATE outbound SET state='sending'")
        recover_outbound(self.store, TENANT)
        self.assertFalse(send_one(self.store, TENANT, sender))

    def test_meta_adapter_constructs_request_only_for_test_recipient(self):
        sender = MetaTestSender("v99.0", "123", "test-token", {KNOWN})
        with patch("momentum.transport.build_opener") as build:
            self.assertEqual(("blocked", None), sender.send(NEW, "hola"))
            build.assert_not_called()
            response = build.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"messages":[{"id":"test-msg"}]}'
            self.assertEqual(("sent", "test-msg"), sender.send(KNOWN, "respuesta de prueba"))
            request = build.return_value.open.call_args.args[0]
            self.assertEqual("https://graph.facebook.com/v99.0/123/messages", request.full_url)
            self.assertEqual("Bearer test-token", request.get_header("Authorization"))
            self.assertEqual(KNOWN, json.loads(request.data)["to"])
            self.assertFalse(json.loads(request.data)["text"]["preview_url"])

    def test_openai_hint_only_asks_and_requires_customer_confirmation(self):
        self.webhook(payload([("hint", KNOWN, "Aparté algo anoche")]))
        classifier = SimpleNamespace(classify=lambda _: "PEDIDO")
        self.assertTrue(process_one(self.store, TENANT, True, classifier))
        reply = self.request("/demo/respuesta?evento=message%3Ahint")[1]["body"]
        self.assertIn("¿Buscás", reply)
        self.assertNotIn("/confirmar", reply)
        self.assertEqual("LIVE-101", self.bag(self.token(self.message(KNOWN, "Sí")))[1]["bolsa"])

    def test_openai_http_shape_and_fallback(self):
        with patch("momentum.transport.build_opener") as build:
            opener = build.return_value
            response = opener.open.return_value.__enter__.return_value
            response.read.return_value = json.dumps({"status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "PEDIDO"}]}
            ]}).encode()
            classifier = OpenAIIntents("test-model", "test-key", opener)
            self.assertEqual("PEDIDO", classifier.classify("Me apartaron una prenda"))
            request = opener.open.call_args.args[0]
            self.assertEqual("https://api.openai.com/v1/responses", request.full_url)
            self.assertFalse(json.loads(request.data)["store"])
            opener.open.side_effect = TimeoutError
            self.assertIsNone(classifier.classify("Me apartaron una prenda"))

    def test_demo_case_claim_is_exclusive_and_requires_a_handoff(self):
        path = "/demo/asignar"
        self.assertEqual(409, self.request(path, {"cliente": "habitual", "asesor": "uno"})[0])
        self.message("15550100003", "Quiero hablar con un asesor")
        self.assertEqual([{"cliente": "duplicado", "asesor": None}], self.team()["casos"])
        self.assertEqual(400, self.request(path, {"cliente": "duplicado", "asesor": "otro"})[0])
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda advisor: self.request(path, {
                "cliente": "duplicado", "asesor": advisor,
            }), ("uno", "dos")))
        self.assertEqual([200, 409], sorted(status for status, _ in results))
        winner = next(body["asesor"] for status, body in results if status == 200)
        self.assertEqual([{"cliente": "duplicado", "asesor": winner}], self.team()["casos"])
        self.assertEqual(1, sum(event["action"] == "caso_asignado" for event in self.team()["auditoria"]))
        self.cfg.demo = False
        self.assertEqual(404, self.request(path, {"cliente": "duplicado", "asesor": "uno"})[0])

    def test_team_roles_transfer_revocation_and_after_sales_handoff(self):
        sender = "15550100003"
        self.assertIn("equipo", self.message(sender, "¿Dónde está mi pedido?"))
        self.assertIsNone(self.message(sender, "Necesito ayuda con la devolución"))
        with self.store.transaction() as db:
            first = team.create_account(db, TENANT, "asesor-uno", "asesor")
            second = team.create_account(db, TENANT, "asesor-dos", "asesor")
            supervisor = team.create_account(db, TENANT, "supervisor-uno", "supervisor")
            other = team.create_account(db, "otra-empresa", "supervisor-uno", "supervisor")

        self.assertEqual(404, self.request("/equipo/casos", token=first)[0])
        self.cfg.demo = False
        self.cfg.team_test = True
        for token in (None, other):
            self.assertEqual(401, self.request("/equipo/casos", token=token)[0])
        self.assertEqual("posventa", self.request("/equipo/casos", token=first)[1]["casos"][0]["motivo"])
        self.assertEqual(200, self.request("/equipo/tomar", {"remitente": sender}, token=first)[0])
        self.assertEqual([], self.request("/equipo/casos", token=second)[1]["casos"])

        transfer = {"remitente": sender, "desde": "asesor-uno", "hacia": "asesor-dos"}
        self.assertEqual(403, self.request("/equipo/transferir", transfer, token=first)[0])
        self.assertEqual(200, self.request("/equipo/transferir", transfer, token=supervisor)[0])
        self.assertEqual(409, self.request("/equipo/transferir", transfer, token=supervisor)[0])
        self.assertEqual([], self.request("/equipo/casos", token=first)[1]["casos"])
        with self.store.transaction() as db:
            self.assertTrue(team.revoke_account(db, TENANT, "asesor-dos"))
            log = db.execute("SELECT action, actor FROM audit WHERE actor IS NOT NULL ORDER BY seq").fetchall()
            self.assertEqual([("caso_asignado", "asesor-uno"), ("caso_transferido", "supervisor-uno")],
                             [tuple(row) for row in log])
        self.assertEqual(401, self.request("/equipo/casos", token=second)[0])
        self.assertIsNone(self.request("/equipo/casos", token=first)[1]["casos"][0]["asesor"])

    def team(self):
        return self.request("/demo/equipo")[1]
