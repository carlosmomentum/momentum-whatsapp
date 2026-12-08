"""Adaptador de bolsas del LIVE para la base aislada de prueba."""
import hmac

from .store import now


class TestBags:
    def __init__(self, store, db, tenant):
        self.store = store
        self.db = db
        self.tenant = tenant

    def owned(self, sender):
        return self.db.execute(
            "SELECT id FROM bags WHERE tenant=? AND owner=? AND confirmed IS NULL",
            (self.tenant, sender)).fetchall()

    def verified(self, sender, bag):
        return self.db.execute(
            "SELECT id FROM bags WHERE tenant=? AND id=? AND owner=?",
            (self.tenant, bag, sender)).fetchone() is not None

    def find_candidate(self, name):
        candidates = self.db.execute("""
            SELECT id,owner,code,code_expires FROM bags
            WHERE tenant=? AND name=? AND confirmed IS NULL LIMIT 2
        """, (self.tenant, name)).fetchall()
        if len(candidates) == 1:
            bag = candidates[0]
            if bag["owner"] is None and bag["code"] and bag["code_expires"] > now():
                return bag["id"]
        return None

    def verify_and_claim(self, candidate, sender, code):
        bag = self.db.execute("SELECT * FROM bags WHERE tenant=? AND id=?",
                              (self.tenant, candidate)).fetchone()
        if not (bag and code and bag["owner"] is None and bag["confirmed"] is None
                and bag["code"] and bag["code_expires"] > now()
                and hmac.compare_digest(bag["code"], self.store.code_digest(self.tenant, code))):
            return False
        self.db.execute("UPDATE bags SET owner=?,code=NULL WHERE tenant=? AND id=?",
                        (sender, self.tenant, candidate))
        self.store.record(self.db, self.tenant, "vinculada_por_codigo", candidate)
        return True

    def confirm(self, sender, bag):
        return self.store.confirm(self.db, self.tenant, bag, sender, "chat")
