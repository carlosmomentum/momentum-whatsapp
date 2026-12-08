"""Controles temporales para verificar una cuenta y un destinatario de prueba."""
import hmac
import secrets

from .store import digest, now


def authorize_trial(cfg, authorization):
    until = getattr(cfg, "trial_until", 0)
    if cfg.sim or not now() < until or len(cfg.recipients) != 1:
        return 404
    expected = "Bearer " + digest(cfg.data_secret, "meta:trial-control")
    return 200 if hmac.compare_digest(expected.encode(), authorization.encode()) else 401


def first_purchase(store, tenant, sender):
    with store.transaction() as db:
        busy = db.execute("""
            SELECT EXISTS(SELECT 1 FROM events WHERE tenant=? AND state='queued')
              OR EXISTS(SELECT 1 FROM outbound WHERE tenant=? AND state IN ('pending','sending'))
              OR EXISTS(SELECT 1 FROM bags WHERE tenant=? AND confirmed IS NULL)
        """, (tenant, tenant, tenant)).fetchone()[0]
        if busy:
            return None
        bag = "META-P1-" + secrets.token_hex(5).upper()
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        proof = "".join(secrets.choice(alphabet) for _ in range(12))
        code = f"MOM-{proof[:4]}-{proof[4:]}"
        db.execute("""
            INSERT INTO bags(tenant,id,name,item,cop,code,code_expires)
            VALUES(?,?,?,?,?,?,?)
        """, (tenant, bag, "ana prueba", "1 oversize de prueba", 65000,
              store.code_digest(tenant, code), now() + 3600))
        db.execute("""
            UPDATE chats SET stage='idle',tries=0,shared=NULL,candidate=NULL,reason=NULL
            WHERE tenant=? AND sender=?
        """, (tenant, sender))
        db.execute("DELETE FROM case_assignments WHERE tenant=? AND sender=?", (tenant, sender))
        store.record(db, tenant, "primera_compra_preparada", bag)
    return {"bolsa": bag, "nombre": "Ana Prueba", "codigo": code}
