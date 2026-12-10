import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

from .catalog import SCHEMA as CATALOG_SCHEMA


SCHEMA = """
CREATE TABLE IF NOT EXISTS database_mode (id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bags (
    tenant TEXT, id TEXT, name TEXT, item TEXT, cop INTEGER,
    owner TEXT, code TEXT, code_expires INTEGER, confirmed INTEGER, confirmation_source TEXT,
    PRIMARY KEY (tenant, id)
);
CREATE TABLE IF NOT EXISTS form_orders (
    tenant TEXT NOT NULL, bag TEXT NOT NULL, PRIMARY KEY (tenant, bag)
);
CREATE TABLE IF NOT EXISTS order_details (
    tenant TEXT NOT NULL, bag TEXT NOT NULL, recipient TEXT NOT NULL,
    municipality TEXT NOT NULL, address TEXT NOT NULL,
    PRIMARY KEY (tenant, bag)
);
CREATE TABLE IF NOT EXISTS chats (
    tenant TEXT, sender TEXT, stage TEXT DEFAULT 'idle', candidate TEXT,
    tries INTEGER DEFAULT 0, shared TEXT, reason TEXT, priority TEXT DEFAULT 'normal', followup TEXT,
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
    state TEXT, attempts INTEGER DEFAULT 0, due INTEGER DEFAULT 0, provider TEXT, message_reference TEXT, attachment TEXT
);
CREATE TABLE IF NOT EXISTS team_accounts (
    tenant TEXT NOT NULL, username TEXT NOT NULL, role TEXT NOT NULL, token TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (tenant, username), UNIQUE (tenant, token)
);
CREATE TABLE IF NOT EXISTS team_sessions (
    tenant TEXT NOT NULL, token TEXT NOT NULL, username TEXT NOT NULL, expires INTEGER NOT NULL,
    tab_token TEXT,
    PRIMARY KEY (tenant, token)
);
CREATE TABLE IF NOT EXISTS staff_inbox_preferences (
    tenant TEXT NOT NULL, username TEXT NOT NULL, sender TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0,
    archived_through TEXT, read_through TEXT NOT NULL DEFAULT '', marked_unread INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant, username, sender)
);
CREATE TABLE IF NOT EXISTS team_quick_replies (
    tenant TEXT NOT NULL, shortcut TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY (tenant, shortcut)
);
CREATE TABLE IF NOT EXISTS case_assignments (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, advisor TEXT NOT NULL,
    PRIMARY KEY (tenant, sender)
);
CREATE TABLE IF NOT EXISTS conversation_takeovers (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, stage TEXT NOT NULL, reason TEXT,
    candidate TEXT, shared TEXT, PRIMARY KEY (tenant, sender)
);
CREATE TABLE IF NOT EXISTS conversation_history (
    seq INTEGER PRIMARY KEY, tenant TEXT NOT NULL, sender TEXT NOT NULL,
    author TEXT NOT NULL, body TEXT NOT NULL, recorded INTEGER NOT NULL, reference TEXT, attachment TEXT,
    provider_id TEXT, delivery_event INTEGER
);
CREATE INDEX IF NOT EXISTS chat_history_by_sender ON conversation_history(tenant,sender,seq);
CREATE INDEX IF NOT EXISTS chat_history_expiry ON conversation_history(tenant,recorded);
CREATE TABLE IF NOT EXISTS chat_attachments (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL,
    mime TEXT NOT NULL, content BLOB NOT NULL, recorded INTEGER NOT NULL,
    PRIMARY KEY (tenant,id)
);
CREATE INDEX IF NOT EXISTS chat_attachments_by_sender ON chat_attachments(tenant,sender);
CREATE INDEX IF NOT EXISTS chat_attachments_expiry ON chat_attachments(tenant,recorded);
CREATE TABLE IF NOT EXISTS staff_message_stars (
    tenant TEXT NOT NULL, username TEXT NOT NULL, sender TEXT NOT NULL, message_id TEXT NOT NULL,
    recorded INTEGER NOT NULL, PRIMARY KEY (tenant,username,sender,message_id)
);
CREATE INDEX IF NOT EXISTS staff_message_stars_by_sender ON staff_message_stars(tenant,sender);
CREATE TABLE IF NOT EXISTS crm_orders (
    tenant TEXT NOT NULL, order_id INTEGER NOT NULL, sender TEXT NOT NULL,
    name TEXT NOT NULL, items TEXT NOT NULL, amount INTEGER NOT NULL, recorded INTEGER NOT NULL,
    PRIMARY KEY (tenant,order_id)
);
CREATE INDEX IF NOT EXISTS crm_orders_by_sender ON crm_orders(tenant,sender);
CREATE TABLE IF NOT EXISTS crm_profiles (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, name TEXT NOT NULL, label TEXT NOT NULL,
    PRIMARY KEY (tenant,sender)
);
CREATE TABLE IF NOT EXISTS crm_contact_labels (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, label TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY (tenant, sender, label)
);
CREATE TABLE IF NOT EXISTS case_notes (
    seq INTEGER PRIMARY KEY, tenant TEXT NOT NULL, sender TEXT NOT NULL,
    actor TEXT NOT NULL, body TEXT NOT NULL, recorded INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS case_notes_by_sender ON case_notes(tenant,sender,seq);
CREATE INDEX IF NOT EXISTS case_notes_expiry ON case_notes(tenant,recorded);
CREATE TABLE IF NOT EXISTS sale_drafts (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, category TEXT, color TEXT, size TEXT,
    location TEXT, sku TEXT, price INTEGER, checkout TEXT, PRIMARY KEY (tenant,sender)
);
CREATE TABLE IF NOT EXISTS sale_cart_lines (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, sku TEXT NOT NULL, location TEXT NOT NULL,
    description TEXT NOT NULL, quantity INTEGER NOT NULL, price INTEGER NOT NULL,
    PRIMARY KEY (tenant,sender,sku,location)
);
CREATE TABLE IF NOT EXISTS sale_cart_followups (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, allowed INTEGER NOT NULL, activity INTEGER NOT NULL,
    reminded_at INTEGER, PRIMARY KEY (tenant,sender)
);
CREATE TABLE IF NOT EXISTS marketing_preferences (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, allowed INTEGER NOT NULL, changed_at INTEGER NOT NULL,
    PRIMARY KEY (tenant,sender)
);
CREATE TABLE IF NOT EXISTS simulated_promotions (
    tenant TEXT NOT NULL, campaign TEXT NOT NULL, sender TEXT NOT NULL, recorded INTEGER NOT NULL,
    PRIMARY KEY (tenant,campaign,sender)
);
CREATE INDEX IF NOT EXISTS simulated_promotions_recent ON simulated_promotions(tenant,sender,recorded);
CREATE TABLE IF NOT EXISTS operational_metrics (
    tenant TEXT NOT NULL, key TEXT NOT NULL, metric TEXT NOT NULL, channel TEXT NOT NULL,
    location TEXT NOT NULL, amount INTEGER NOT NULL, recorded INTEGER NOT NULL, PRIMARY KEY (tenant,key)
);
CREATE INDEX IF NOT EXISTS operational_metrics_by_date ON operational_metrics(tenant,recorded);
CREATE TABLE IF NOT EXISTS internal_alerts (
    tenant TEXT NOT NULL, activity TEXT NOT NULL, PRIMARY KEY (tenant,activity)
);
CREATE TABLE IF NOT EXISTS instagram_comment_drafts (
    tenant TEXT NOT NULL, comment TEXT NOT NULL, original TEXT NOT NULL, draft TEXT NOT NULL,
    state TEXT NOT NULL, recorded INTEGER NOT NULL, reviewed_by TEXT, PRIMARY KEY (tenant,comment)
);
CREATE INDEX IF NOT EXISTS instagram_comment_expiry ON instagram_comment_drafts(tenant,recorded);
CREATE TABLE IF NOT EXISTS social_reply_windows (
    tenant TEXT NOT NULL, sender TEXT NOT NULL, received_at INTEGER NOT NULL,
    PRIMARY KEY (tenant,sender)
);
CREATE TABLE IF NOT EXISTS verified_panel_payments (
    tenant TEXT NOT NULL, day TEXT NOT NULL, order_id INTEGER NOT NULL, recorded INTEGER NOT NULL,
    channel TEXT NOT NULL, location TEXT NOT NULL, kind TEXT NOT NULL, goods INTEGER NOT NULL,
    freight INTEGER NOT NULL, cash_on_delivery INTEGER NOT NULL, PRIMARY KEY (tenant,day,order_id)
);
CREATE TABLE IF NOT EXISTS verified_panel_refunds (
    tenant TEXT NOT NULL, movement TEXT NOT NULL, order_id INTEGER NOT NULL, payment_day TEXT NOT NULL,
    recorded INTEGER NOT NULL, day TEXT NOT NULL, goods INTEGER NOT NULL CHECK(goods>0),
    PRIMARY KEY (tenant,movement)
);
CREATE INDEX IF NOT EXISTS panel_refunds_by_payment ON verified_panel_refunds(tenant,payment_day,order_id);
CREATE INDEX IF NOT EXISTS panel_refunds_by_date ON verified_panel_refunds(tenant,day);
CREATE TABLE IF NOT EXISTS settings (tenant TEXT PRIMARY KEY, paused INTEGER);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY, tenant TEXT, at INTEGER, action TEXT, bag TEXT, actor TEXT
);
"""


def now():
    return int(time.time())


def digest(secret, value):
    return hmac.new(secret.encode(), value.encode(), hashlib.sha256).hexdigest()


def backup_database(source, destination):
    source_uri = Path(source).resolve().as_uri() + "?mode=ro"
    destination = Path(destination)
    with NamedTemporaryFile(dir=destination.parent, prefix=".momentum-backup-", delete=False) as temporary:
        staged = Path(temporary.name)
    try:
        with closing(sqlite3.connect(source_uri, uri=True)) as original:
            with closing(sqlite3.connect(staged)) as copy:
                original.backup(copy, pages=128)
                if copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError("La copia de la base no superó la verificación")
        os.link(staged, destination)
    finally:
        staged.unlink()


class Store:
    def __init__(self, path, secret, base_url, mode="sim"):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.mode = mode
        self.secret = secret
        self.base_url = base_url.rstrip("/")
        with self.transaction() as db:
            db.executescript(SCHEMA + CATALOG_SCHEMA)
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO database_mode VALUES(1,?)", (mode,))
            if db.execute("SELECT mode FROM database_mode WHERE id=1").fetchone()[0] != mode:
                raise ValueError("La base pertenece a otro modo de operación")
            for table, column in (("bags", "confirmation_source"), ("chats", "reason"), ("chats", "priority"), ("chats", "followup"),
                                  ("audit", "actor"), ("outbound", "video_id"), ("outbound", "message_reference"),
                                  ("outbound", "attachment"), ("conversation_history", "reference"),
                                  ("conversation_history", "attachment"), ("conversation_history", "provider_id"),
                                  ("conversation_history", "delivery_event"), ("team_sessions", "tab_token")):
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                if column not in columns:
                    default = " DEFAULT 'normal'" if column == "priority" else ""
                    datatype = "INTEGER" if column == "delivery_event" else "TEXT"
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {datatype}{default}")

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

    def link(self, db, tenant, bag, sender, *, form=False):
        token = ("f." if form else "") + secrets.token_urlsafe(32)
        db.execute("INSERT INTO links VALUES(?,?,?,?,?,0)",
                   (tenant, digest(self.secret, token), bag, sender, now() + 900))
        return f"{self.base_url}/confirmar#{token}"

    def form_code(self, token):
        return digest(self.secret, "form-code:" + token)[:16].upper()

    def form_invitation(self, db, tenant, bag, sender):
        db.execute("INSERT OR IGNORE INTO form_orders VALUES(?,?)", (tenant, bag))
        url = self.link(db, tenant, bag, sender, form=True)
        code = self.form_code(url.split("#", 1)[1])
        self.record(db, tenant, "formulario_emitido", bag)
        return f"Revisá tu bolsa del LIVE y completá tus datos en {url}\nCódigo: {code}"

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
