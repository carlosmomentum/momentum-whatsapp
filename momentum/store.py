import hashlib
import hmac
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS database_mode (id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bags (
    tenant TEXT, id TEXT, name TEXT, item TEXT, cop INTEGER,
    owner TEXT, code TEXT, code_expires INTEGER, confirmed INTEGER, confirmation_source TEXT,
    PRIMARY KEY (tenant, id)
);
CREATE TABLE IF NOT EXISTS chats (
    tenant TEXT, sender TEXT, stage TEXT DEFAULT 'idle', candidate TEXT,
    tries INTEGER DEFAULT 0, shared TEXT, reason TEXT,
    PRIMARY KEY (tenant, sender)
);
CREATE TABLE IF NOT EXISTS links (
    tenant TEXT, digest TEXT, bag TEXT, sender TEXT, expires INTEGER, revoked INTEGER DEFAULT 0,
    PRIMARY KEY (tenant, digest)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, tenant TEXT, key TEXT, sender TEXT, body TEXT,
    kind TEXT, state TEXT, attempts INTEGER DEFAULT 0, due INTEGER DEFAULT 0,
    UNIQUE (tenant, key)
);
CREATE TABLE IF NOT EXISTS outbound (
    event INTEGER PRIMARY KEY, tenant TEXT, sender TEXT, body TEXT,
    state TEXT, attempts INTEGER DEFAULT 0, due INTEGER DEFAULT 0, provider TEXT
);
CREATE TABLE IF NOT EXISTS team_accounts (
    tenant TEXT NOT NULL, username TEXT NOT NULL, role TEXT NOT NULL, token TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (tenant, username), UNIQUE (tenant, token)
);
CREATE TABLE IF NOT EXISTS case_assignments (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, advisor TEXT NOT NULL,
    PRIMARY KEY (tenant, sender)
);
CREATE TABLE IF NOT EXISTS settings (tenant TEXT PRIMARY KEY, paused INTEGER);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY, tenant TEXT, at INTEGER, action TEXT, bag TEXT, actor TEXT
);
"""


def now():
    return int(time.time())


def digest(secret, value):
    return hmac.new(secret.encode(), value.encode(), hashlib.sha256).hexdigest()


class Store:
    def __init__(self, path, secret, base_url, mode="sim"):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.secret = secret
        self.base_url = base_url.rstrip("/")
        with self.transaction() as db:
            db.executescript(SCHEMA)
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO database_mode VALUES(1,?)", (mode,))
            if db.execute("SELECT mode FROM database_mode WHERE id=1").fetchone()[0] != mode:
                raise ValueError("La base pertenece a otro modo de operación")
            for table, column in (("bags", "confirmation_source"), ("chats", "reason"), ("audit", "actor")):
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                if column not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def seed(self, tenant):
        rows = [
            ("LIVE-101", "laura rios", "2 camisetas oversize", 120000, "15550100001", None),
            ("LIVE-204", "ana perez", "1 oversize negra M", 65000, None, "MOM-DEMO-Q7K2P9F4"),
            ("LIVE-301", "camila torres", "1 bermuda", 45000, None, None),
            ("LIVE-302", "camila torres", "1 jean", 85000, None, None),
        ]
        with self.transaction() as db:
            db.executemany("INSERT OR IGNORE INTO bags(tenant,id,name,item,cop,owner,code,code_expires) VALUES (?,?,?,?,?,?,?,?)", [
                (tenant, bag, name, item, cop, owner,
                 self.code_digest(tenant, code) if code else None, now() + 86400)
                for bag, name, item, cop, owner, code in rows
            ])

    def code_digest(self, tenant, code):
        return digest(self.secret, f"code:{tenant}:{code.upper()}")

    def record(self, db, tenant, action, bag=None, actor=None):
        db.execute("INSERT INTO audit(tenant,at,action,bag,actor) VALUES(?,?,?,?,?)",
                   (tenant, now(), action, bag, actor))

    def link(self, db, tenant, bag, sender):
        token = secrets.token_urlsafe(32)
        db.execute("INSERT INTO links VALUES(?,?,?,?,?,0)",
                   (tenant, digest(self.secret, token), bag, sender, now() + 900))
        return f"{self.base_url}/confirmar#{token}"

    def authorize_link(self, db, tenant, token):
        return db.execute("""
            SELECT bags.* FROM links JOIN bags
              ON bags.tenant=links.tenant AND bags.id=links.bag AND bags.owner=links.sender
            WHERE links.tenant=? AND digest=? AND revoked=0 AND expires>?
        """, (tenant, digest(self.secret, token), now())).fetchone()

    def confirm(self, db, tenant, bag, sender, source):
        changed = db.execute("""
            UPDATE bags SET confirmed=?,confirmation_source=?
            WHERE tenant=? AND id=? AND owner=? AND confirmed IS NULL
        """, (now(), source, tenant, bag, sender)).rowcount
        if changed:
            self.record(db, tenant, "confirmada", bag)
        return bool(changed)
