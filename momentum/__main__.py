import argparse
import json
import os
import secrets
import sqlite3

from . import team

from .config import Config
from .meta_setup import subscribe_test_account
from .server import run, set_pause, snapshot
from .store import Store, now
from .transport import PHONE


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["serve", "seed", "equipo", "pausar", "reanudar",
                                            "revocar", "revincular", "liberar", "emitir-codigo",
                                            "bolsa-prueba", "bolsa-sin-vinculo", "casos",
                                            "crear-cuenta-prueba", "revocar-cuenta-prueba"])
    parser.add_argument("value", nargs="*")
    args = parser.parse_args()
    cfg = Config()
    store = Store(cfg.path, cfg.data_secret, cfg.base, cfg.mode)

    if args.command == "serve":
        fixture_recipient = os.getenv("MOM_META_SEED_RECIPIENT")
        if fixture_recipient:
            if cfg.sim or fixture_recipient not in cfg.recipients:
                parser.error("La bolsa inicial requiere un destinatario autorizado de Meta de prueba")
            with store.transaction() as db:
                db.execute("""
                    INSERT OR IGNORE INTO bags(tenant,id,name,item,cop,owner) VALUES(?,?,?,?,?,?)
                """, (cfg.tenant, "META-PRIMERA-PRUEBA", "comprador ficticio",
                      "1 oversize de prueba", 65000, fixture_recipient))
        subscribe_app = os.getenv("MOM_META_SUBSCRIBE_APP_ID")
        if subscribe_app:
            try:
                status = subscribe_test_account(cfg, subscribe_app)
            except ValueError as error:
                parser.error(str(error))
            print(f"Suscripción de WhatsApp de prueba: {status}", flush=True)
        run(cfg, store)
        return
    if args.command == "seed":
        if not cfg.sim:
            parser.error("Fixtures del simulador solo disponibles en modo sim")
        store.seed(cfg.tenant)
        return
    if args.command in {"pausar", "reanudar"}:
        set_pause(store, cfg.tenant, args.command == "pausar")
        return
    counts = {"equipo": 0, "revocar": 1, "revincular": 2, "liberar": 1, "emitir-codigo": 1,
              "bolsa-prueba": 1, "bolsa-sin-vinculo": 0, "casos": 0,
              "crear-cuenta-prueba": 2, "revocar-cuenta-prueba": 1}
    if len(args.value) != counts[args.command]:
        parser.error("Cantidad incorrecta de argumentos")
    if args.command in {"crear-cuenta-prueba", "revocar-cuenta-prueba"}:
        if not cfg.team_test:
            parser.error("Habilitá MOM_TEAM_TEST=yes en simulación y deshabilitá la consola web ficticia")
        with store.transaction() as db:
            try:
                if args.command == "crear-cuenta-prueba":
                    token = team.create_account(db, cfg.tenant, *args.value)
                elif not team.revoke_account(db, cfg.tenant, args.value[0]):
                    parser.error("Cuenta inexistente o ya revocada")
            except (ValueError, sqlite3.IntegrityError):
                parser.error("Alias o rol inválido, o cuenta ya existente")
        if args.command == "crear-cuenta-prueba":
            print(token)
        return
    with store.transaction() as db:
        tenant = cfg.tenant
        if args.command == "equipo":
            print(json.dumps(snapshot(db, tenant), ensure_ascii=False, indent=2))
            return
        if args.command == "casos":
            rows = db.execute("SELECT sender FROM chats WHERE tenant=? AND stage='team' ORDER BY sender",
                              (tenant,))
            print(json.dumps([row["sender"] for row in rows]))
            return
        if args.command in {"bolsa-prueba", "bolsa-sin-vinculo"}:
            phone = args.value[0] if args.value else None
            if cfg.sim or (phone is not None and phone not in cfg.recipients):
                parser.error("Usá únicamente un destinatario autorizado de Meta de prueba")
            bag_id = "META-" + secrets.token_hex(5).upper()
            db.execute("INSERT INTO bags(tenant,id,name,item,cop,owner) VALUES(?,?,?,?,?,?)",
                       (tenant, bag_id, "comprador ficticio", "1 oversize de prueba", 65000, phone))
            store.record(db, tenant, "bolsa_sintetica_meta", bag_id)
            print(bag_id)
            return
        bag = args.value[0]
        if args.command == "liberar":
            if not PHONE.fullmatch(bag):
                parser.error("Identidad internacional inválida")
            db.execute("UPDATE chats SET stage='idle',tries=0,shared=NULL,candidate=NULL,reason=NULL WHERE tenant=? AND sender=?",
                       (tenant, bag))
            db.execute("DELETE FROM case_assignments WHERE tenant=? AND sender=?", (tenant, bag))
            store.record(db, tenant, "atencion_liberada")
            return
        row = db.execute("SELECT owner,confirmed FROM bags WHERE tenant=? AND id=?",
                         (tenant, bag)).fetchone()
        if row is None:
            parser.error("Bolsa inexistente")
        if args.command == "emitir-codigo":
            if row["owner"] or row["confirmed"]:
                parser.error("La bolsa debe estar abierta y sin vínculo")
            alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            code = "".join(secrets.choice(alphabet) for _ in range(12))
            code = f"MOM-{code[:4]}-{code[4:]}"
            db.execute("UPDATE bags SET code=?,code_expires=? WHERE tenant=? AND id=?",
                       (store.code_digest(tenant, code), now() + 900, tenant, bag))
            store.record(db, tenant, "codigo_emitido", bag)
        else:
            db.execute("UPDATE links SET revoked=1 WHERE tenant=? AND bag=?", (tenant, bag))
            db.execute("UPDATE bags SET code=NULL WHERE tenant=? AND id=?", (tenant, bag))
            db.execute("UPDATE chats SET stage='team',shared=NULL WHERE tenant=? AND shared=?", (tenant, bag))
            if args.command == "revincular":
                phone = args.value[1]
                if not PHONE.fullmatch(phone) or (not cfg.sim and phone not in cfg.recipients):
                    parser.error("Identidad de prueba no permitida")
                db.execute("UPDATE bags SET owner=? WHERE tenant=? AND id=?", (phone, tenant, bag))
            store.record(db, tenant, args.command, bag)
    if args.command == "emitir-codigo":
        print(code)


if __name__ == "__main__":
    main()
