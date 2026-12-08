import os
import re
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import build_opener

from .intents import OpenAIIntents
from .transport import PHONE, MetaTestSender, NoRedirect


class Config:
    def __init__(self):
        if Path(".env").is_file():
            for line in Path(".env").read_text().splitlines():
                key, sep, value = line.strip().partition("=")
                if sep and key and not key.startswith("#"):
                    os.environ.setdefault(key, value.strip())
        get = os.getenv
        self.mode = get("MOM_MODE", "sim")
        if self.mode not in {"sim", "meta-test"}:
            raise ValueError("MOM_MODE debe ser sim o meta-test")
        self.sim = self.mode == "sim"
        self.tenant = get("MOM_TENANT", "momentum")
        default = "var/simulacion.sqlite" if self.sim else "var/meta-prueba.sqlite"
        self.path = get("MOM_DB") or default
        self.host = get("MOM_HOST") or "127.0.0.1"
        self.port = int(get("MOM_PORT") or 3000)
        self.base = get("MOM_BASE_URL") or f"http://127.0.0.1:{self.port}"
        self.demo = self.sim and get("MOM_DEMO_WEB") == "1"
        self.team_test = self.sim and not self.demo and get("MOM_TEAM_TEST") == "yes"
        origin = urlsplit(self.base)
        if self.team_test and origin.scheme != "https" and self.host not in {"127.0.0.1", "::1"}:
            raise ValueError("Las cuentas de prueba necesitan HTTPS o un servidor local")
        self.recipients = set(filter(None, get("META_TEST_RECIPIENTS", "").split(",")))
        self.classifier = None
        if get("MOM_OPENAI_TEST") == "yes":
            key = get("OPENAI_API_KEY", "")
            model = get("MOM_OPENAI_MODEL", "")
            if not key or not model:
                raise ValueError("Falta el acceso de OpenAI o el modelo de prueba")
            self.classifier = OpenAIIntents(model, key, build_opener(NoRedirect))
        self.sender = None
        if self.sim:
            self.waba = "SIM-WABA"
            self.number = "SIM-NUMBER"
            self.verify = "sim-verificacion"
            self.app_secret = "sim-firma-solo-ficticia"
            self.data_secret = "sim-datos-solo-ficticios"
            return

        if Path(self.path).resolve() == Path("var/simulacion.sqlite").resolve():
            raise ValueError("Usá una base dedicada al número de prueba")
        if get("META_TEST_APPROVED") != "yes":
            raise ValueError("Meta de prueba exige autorización explícita")
        self.waba = get("META_TEST_WABA_ID", "")
        self.number = get("META_TEST_PHONE_NUMBER_ID", "")
        self.verify = get("META_VERIFY_TOKEN", "")
        self.app_secret = get("META_APP_SECRET", "")
        self.data_secret = get("MOM_DATA_SECRET", "")
        version = get("META_GRAPH_VERSION", "")
        token = get("META_TEST_ACCESS_TOKEN", "")
        base = urlsplit(self.base)
        if (not self.waba.isdecimal() or not self.number.isdecimal()
                or len(self.verify) < 20 or len(self.app_secret) < 20 or len(self.data_secret) < 32
                or not re.fullmatch(r"v[0-9]+\.[0-9]+", version) or not token
                or not self.recipients or not all(PHONE.fullmatch(n) for n in self.recipients)
                or base.scheme != "https" or not base.hostname or base.username
                or base.path not in {"", "/"} or base.query or base.fragment):
            raise ValueError("Configuración incompleta del número de prueba")
        self.trial_until = int(get("MOM_META_TRIAL_UNTIL") or 0)
        if self.trial_until and len(self.recipients) != 1:
            raise ValueError("La prueba controlada requiere un solo destinatario")
        self.sender = MetaTestSender(version, self.number, token, self.recipients)
