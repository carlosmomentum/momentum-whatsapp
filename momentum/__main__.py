import argparse
import json
import os
import secrets
import sqlite3
from urllib.request import build_opener

from . import outreach, reports, team

from .catalog import reserve, seed_catalog, source_managed, update_stock
from .catalog_sync import import_snapshots, read_inventory, read_snapshot
from .config import Config
from .fit_tables import approve_table, read_table
from .meta_setup import subscribe_test_account
from .server import run, set_pause, snapshot
from .shopify import ShopifyCatalog
from .store import Store, backup_database, now
from .transport import NoRedirect, PHONE


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["serve", "seed", "respaldar", "equipo", "pausar", "reanudar",
                                            "revocar", "revincular", "liberar", "emitir-codigo",
                                            "bolsa-prueba", "bolsa-sin-vinculo", "casos", "invitar-confirmacion",
                                            "crear-cuenta-prueba", "revocar-cuenta-prueba", "catalogo-prueba", "reservar-prueba", "existencias-prueba", "promociones-prueba", "campana-prueba", "avisos-internos-prueba", "importar-catalogo-prueba", "shopify-catalogo-prueba", "pagos-panel-prueba",
                                            "tallas-vista-previa", "tallas-aprobar", "devoluciones-panel-prueba"])
    parser.add_argument("value", nargs="*")
    args = parser.parse_args()
    cfg = Config()
    if args.command == "respaldar":
        if len(args.value) != 1:
            parser.error("Usá respaldar RUTA_NUEVA_DE_LA_COPIA")
        try:
            backup_database(cfg.path, args.value[0])
        except (OSError, ValueError, sqlite3.Error) as error:
            parser.error(str(error))
        print("Respaldo verificado.")
        return
    if args.command in {"tallas-vista-previa", "tallas-aprobar"}:
        approve = args.command == "tallas-aprobar"
        if not cfg.sim or len(args.value) != (3 if approve else 2):
            parser.error("En simulación, usá tallas-vista-previa ARCHIVO TOLERANCIA_CM o tallas-aprobar ARCHIVO TOLERANCIA_CM HUELLA")
        try:
            data = read_table(*args.value[:2])
            tables, tolerance, file_hash, approval, _ = data
            if approve:
                if approval != args.value[2]:
                    parser.error("La huella no coincide. Revisa de nuevo el archivo y la tolerancia.")
                store = Store(cfg.path, cfg.data_secret, cfg.base, cfg.mode)
                with store.transaction() as db:
                    approve_table(db, cfg.tenant, data)
                    store.record(db, cfg.tenant, "tabla_tallas_aprobada")
            print(json.dumps({"empresa": cfg.tenant, "estado": "aprobada" if approve else "vista_previa",
                              "archivo_sha256": file_hash, "huella": approval, "tolerancia_cm": str(tolerance),
                              "tablas": [{"horma": fit, "referencia": ref,
                                          "anchos_cm": {size: str(width) for size, width in sizes.items()}}
                                         for (fit, ref), sizes in tables.items()]}, ensure_ascii=False))
        except (OSError, ValueError) as error:
            parser.error(str(error))
        return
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
    if args.command == "pagos-panel-prueba":
        if not cfg.sim or len(args.value) != 1 or cfg.panel is None:
            parser.error("Usá pagos-panel-prueba AAAA-MM-DD con el panel de simulación configurado")
        day = args.value[0]
        try:
            entries = cfg.panel.verified_payments(day, os.getenv("MOM_PAYMENT_REPORT_TEST_SECRET", ""))
            count = reports.store_verified_payments(store, cfg.tenant, day, entries)
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps({"pagos_importados": count}))
        return
    if args.command == "devoluciones-panel-prueba":
        if not cfg.sim or len(args.value) != 1:
            parser.error("En simulación, usá devoluciones-panel-prueba ARCHIVO.json")
        try:
            count = reports.import_verified_refunds(store, cfg.tenant, read_snapshot(args.value[0]))
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps({"devoluciones_importadas": count}))
        return
    if args.command == "shopify-catalogo-prueba":
        if not cfg.sim or len(args.value) != 1:
            parser.error("Usá shopify-catalogo-prueba INVENTARIO.json|csv en simulación")
        try:
            connector = ShopifyCatalog(
                os.getenv("MOM_SHOPIFY_TEST_SHOP", ""), os.getenv("MOM_SHOPIFY_TEST_VERSION", ""),
                os.getenv("MOM_SHOPIFY_TEST_TOKEN", ""), os.getenv("MOM_SHOPIFY_TEST_STOREFRONT", ""),
                build_opener(NoRedirect),
            )
            inventory = read_inventory(args.value[0])
            catalog = connector.snapshot()
            with store.transaction() as db:
                loaded = import_snapshots(db, cfg.tenant, catalog, inventory)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(loaded))
        return
    if args.command == "importar-catalogo-prueba":
        if not cfg.sim or len(args.value) != 2:
            parser.error("Usá importar-catalogo-prueba CATALOGO.json INVENTARIO.json|csv en simulación")
        try:
            snapshots = (read_snapshot(args.value[0]), read_inventory(args.value[1]))
            with store.transaction() as db:
                loaded = import_snapshots(db, cfg.tenant, *snapshots)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(loaded))
        return
    if args.command in {"catalogo-prueba", "reservar-prueba", "existencias-prueba"}:
        allowed_pilot_catalog = (args.command == "catalogo-prueba" and cfg.panel_pilot and cfg.panel.sale_secret)
        if not cfg.sim and not allowed_pilot_catalog:
            parser.error("Usá el catálogo ficticio solamente en simulación")
        with store.transaction() as db:
            if source_managed(db, cfg.tenant):
                parser.error("Este catálogo usa exportaciones. Actualizá los archivos de origen.")
            if args.command == "catalogo-prueba" and not args.value:
                seed_catalog(db, cfg.tenant)
            elif args.command == "reservar-prueba" and len(args.value) == 4:
                reference, sku, location, quantity = args.value
                try:
                    saved = reserve(db, cfg.tenant, reference, sku, location, int(quantity))
                except ValueError as error:
                    parser.error(str(error))
                print(json.dumps({"reservada": saved}))
            elif args.command == "existencias-prueba" and len(args.value) == 3:
                sku, location, quantity = args.value
                try:
                    update_stock(db, cfg.tenant, sku, location, int(quantity))
                except ValueError as error:
                    parser.error(str(error))
            else:
                parser.error("Usá catalogo-prueba, existencias-prueba SKU SEDE CANTIDAD o reservar-prueba REFERENCIA SKU SEDE CANTIDAD")
        return
    if args.command == "avisos-internos-prueba":
        if not cfg.sim or len(args.value) != 1:
            parser.error("Usá avisos-internos-prueba NUMERO_FICTICIO en modo simulado")
        try:
            queued = reports.queue_internal_alert(store, cfg.tenant, args.value[0])
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps({"aviso_simulado": queued}))
        return
    if args.command == "campana-prueba":
        if not cfg.sim or len(args.value) != 2:
            parser.error("Usá campana-prueba IDENTIFICADOR MENSAJE en modo simulado")
        try:
            count = outreach.simulate_promotion(store, cfg.tenant, *args.value)
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps({"avisos_simulados": count}))
        return
    if args.command == "promociones-prueba":
        if not cfg.sim or args.value:
            parser.error("Usá promociones-prueba sin argumentos en modo simulado")
        print(json.dumps({"contactos_elegibles": outreach.promotion_preview_count(store, cfg.tenant)}))
        return
    if args.command in {"pausar", "reanudar"}:
        set_pause(store, cfg.tenant, args.command == "pausar")
        return
    counts = {"equipo": 0, "revocar": 1, "revincular": 2, "liberar": 1, "emitir-codigo": 1,
              "invitar-confirmacion": 2, "bolsa-prueba": 1, "bolsa-sin-vinculo": 0, "casos": 0,
              "crear-cuenta-prueba": 2, "revocar-cuenta-prueba": 1}
    if len(args.value) != counts[args.command]:
        parser.error("Cantidad incorrecta de argumentos")
    if args.command in {"crear-cuenta-prueba", "revocar-cuenta-prueba"}:
        if not cfg.team_test:
            parser.error("Habilitá la bandeja de equipo en el entorno de prueba correspondiente")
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
        if args.command == "invitar-confirmacion":
            phone = args.value[1]
            if not cfg.sim or not PHONE.fullmatch(phone):
                parser.error("Usá un destinatario ficticio en simulación")
            if row["confirmed"] is not None or row["owner"] not in {None, phone}:
                parser.error("La bolsa está cerrada o vinculada a otro destinatario")
            db.execute("UPDATE links SET revoked=1 WHERE tenant=? AND bag=?", (tenant, bag))
            db.execute("UPDATE bags SET owner=?,code=NULL WHERE tenant=? AND id=?", (phone, tenant, bag))
            db.execute("UPDATE chats SET shared=NULL WHERE tenant=? AND shared=?", (tenant, bag))
            print(store.form_invitation(db, tenant, bag, phone))
            return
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
