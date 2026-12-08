"""Cuentas y asignación de casos para la instancia de prueba."""
import hashlib
import re
import secrets


ROLES = {"asesor", "supervisor"}
USERNAME = re.compile(r"[a-z][a-z0-9_-]{2,39}")


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_account(db, tenant, user, role):
    if not USERNAME.fullmatch(user) or role not in ROLES:
        raise ValueError("Alias o rol inválido")
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO team_accounts(tenant,username,role,token) VALUES(?,?,?,?)",
               (tenant, user, role, token_digest(token)))
    return token


def revoke_account(db, tenant, user):
    changed = db.execute("""
        UPDATE team_accounts SET active=0 WHERE tenant=? AND username=? AND active=1
    """, (tenant, user)).rowcount
    if changed:
        db.execute("DELETE FROM case_assignments WHERE tenant=? AND advisor=?", (tenant, user))
    return bool(changed)


def authenticate(db, tenant, authorization):
    scheme, _, token = authorization.partition(" ")
    if scheme != "Bearer" or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return None
    return db.execute("""
        SELECT username,role FROM team_accounts WHERE tenant=? AND token=? AND active=1
    """, (tenant, token_digest(token))).fetchone()


def list_cases(db, tenant, identity):
    return [dict(row) for row in db.execute("""
        SELECT chats.sender AS remitente, chats.reason AS motivo, case_assignments.advisor AS asesor
        FROM chats LEFT JOIN case_assignments USING (tenant, sender)
        WHERE chats.tenant=? AND chats.stage='team'
          AND (?='supervisor' OR case_assignments.advisor IS NULL OR case_assignments.advisor=?)
        ORDER BY chats.sender
    """, (tenant, identity["role"], identity["username"]))]


def claim_case(db, tenant, sender, advisor):
    return db.execute("""
        INSERT OR IGNORE INTO case_assignments (tenant,sender,advisor)
        SELECT tenant,sender,? FROM chats
        WHERE tenant=? AND sender=? AND stage='team'
    """, (advisor, tenant, sender)).rowcount == 1


def transfer_case(db, tenant, sender, current, target):
    return db.execute("""
        UPDATE case_assignments SET advisor=?
        WHERE tenant=? AND sender=? AND advisor=? AND advisor<>?
          AND EXISTS (SELECT 1 FROM chats WHERE tenant=? AND sender=? AND stage='team')
          AND EXISTS (SELECT 1 FROM team_accounts WHERE tenant=? AND username=? AND active=1)
    """, (target, tenant, sender, current, target, tenant, sender, tenant, target)).rowcount == 1
