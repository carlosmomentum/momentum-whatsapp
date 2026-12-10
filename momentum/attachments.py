"""Private attachments stored with the test conversation."""
import base64
import binascii
import re
import secrets
from pathlib import PurePath

from .store import now

MAX_BYTES = 5 * 1024 * 1024
MAX_ENCODED = ((MAX_BYTES + 2) // 3) * 4
REQUEST_LIMIT = MAX_ENCODED + 16384
FILE_ID = re.compile(r"[A-Za-z0-9_-]{24}")
FORMATS = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
    ".pdf": "application/pdf", ".mp4": "video/mp4",
}


def matches_format(content, mime):
    if mime == "image/jpeg":
        return content.startswith(b"\xff\xd8\xff") and content.endswith(b"\xff\xd9")
    if mime == "image/png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/webp":
        return content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    if mime == "application/pdf":
        return re.match(rb"%PDF-[12]\.[0-9]", content) is not None
    if mime == "video/mp4":
        return len(content) >= 16 and content[4:8] == b"ftyp" and 16 <= int.from_bytes(content[:4], "big") <= len(content)
    if mime == "audio/ogg":
        return content.startswith(b"OggS")
    if mime == "audio/mpeg":
        return content.startswith(b"ID3") or (len(content) >= 2 and content[0] == 255 and content[1] & 224 == 224)
    if mime == "audio/mp4":
        return len(content) >= 16 and content[4:8] == b"ftyp"
    return False


def decode(payload):
    if not isinstance(payload, dict):
        raise ValueError("Adjunto inválido")
    name, encoded = payload.get("nombre"), payload.get("base64")
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 160 or not name.strip().isprintable()
            or any(char in name for char in "/\\") or not isinstance(encoded, str) or len(encoded) > MAX_ENCODED):
        raise ValueError("Adjunto inválido")
    name = name.strip()
    mime = FORMATS.get(PurePath(name).suffix.lower())
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("Adjunto inválido") from error
    if not 0 < len(content) <= MAX_BYTES or not matches_format(content, mime):
        raise ValueError("Adjunto inválido")
    return name, mime, content


def save(db, tenant, sender, file):
    identifier = secrets.token_urlsafe(18)
    db.execute("INSERT INTO chat_attachments VALUES(?,?,?,?,?,?,?)", (tenant, sender, identifier, *file, now()))
    return identifier


def get(db, tenant, sender, identifier, cutoff):
    if not FILE_ID.fullmatch(identifier):
        return None
    return db.execute("""
        SELECT a.name,a.content FROM chat_attachments a
        JOIN conversation_history h ON h.tenant=a.tenant AND h.sender=a.sender AND h.attachment=a.id
        WHERE a.tenant=? AND a.sender=? AND a.id=? AND h.recorded>=?
    """, (tenant, sender, identifier, cutoff)).fetchone()


def discard_unlinked(db, tenant):
    db.execute("""DELETE FROM chat_attachments AS a WHERE a.tenant=?
        AND NOT EXISTS (SELECT 1 FROM conversation_history h
                        WHERE h.tenant=a.tenant AND h.sender=a.sender AND h.attachment=a.id)
        AND NOT EXISTS (SELECT 1 FROM outbound o WHERE o.tenant=a.tenant AND o.sender=a.sender
                        AND o.attachment=a.id AND o.state IN ('pending','sending'))
    """, (tenant,))
