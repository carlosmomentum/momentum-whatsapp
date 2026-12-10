"""Capability-limited test delivery to Instagram and Facebook Messenger."""
import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request

from .store import digest, now

CHANNELS = {"instagram": ("ig", "graph.instagram.com"), "facebook": ("fb", "graph.facebook.com")}
WINDOW = 24 * 3600


def scoped_sender(secret, tenant, platform, account, origin):
    prefix = CHANNELS[platform][0]
    return prefix + ":" + digest(secret, f"{prefix}:{tenant}:{account}:{origin}")


def window_deadline(db, tenant, sender):
    row = db.execute("""SELECT received_at FROM social_reply_windows
        WHERE tenant=? AND sender=? AND received_at<=?
    """, (tenant, sender, now())).fetchone()
    return row[0] + WINDOW if row else 0


def window_open(db, tenant, sender):
    return window_deadline(db, tenant, sender) > now()


class SocialTestSender:
    def __init__(self, platform, version, account, recipient, token, tenant, data_secret, opener):
        if (platform not in CHANNELS or not re.fullmatch(r"v[0-9]+\.[0-9]+", version)
                or not all(re.fullmatch(r"[0-9]{1,32}", item) for item in (account, recipient))
                or account == recipient or not token):
            raise ValueError("Configuración incompleta de envío social de prueba")
        self.platform = platform
        self.url = f"https://{CHANNELS[platform][1]}/{version}/{account}/messages"
        self.recipient = recipient
        self.token = token
        self.opener = opener
        self.identity = scoped_sender(data_secret, tenant, platform, account, recipient)

    def permits(self, sender):
        return sender == self.identity

    def send(self, sender, body):
        if not self.permits(sender) or not 1 <= len(body) <= 1000:
            return "blocked", None
        payload = {"recipient": {"id": self.recipient}, "message": {"text": body}}
        if self.platform == "facebook":
            payload["messaging_type"] = "RESPONSE"
        request = Request(self.url, data=json.dumps(payload).encode(),
                          headers={"Authorization": "Bearer " + self.token,
                                   "Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=8) as response:
                identifier = json.loads(response.read(8192)).get("message_id")
            return ("sent", identifier) if isinstance(identifier, str) and identifier else ("uncertain", None)
        except HTTPError as error:
            if error.code == 429:
                return "retry", None
            return ("failed" if 400 <= error.code < 500 else "uncertain"), None
        except (URLError, OSError, ValueError, AttributeError):
            return "uncertain", None
