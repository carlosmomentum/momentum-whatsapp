import os
import re
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import build_opener

from .effi_stock import EffiArticleInventory, EffiStockFeed
from .intents import OpenAIIntents
from .media import MEDIA_ID, TestMedia, load_references
from .panel import PanelOrders
from .social_delivery import SocialTestSender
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
        self.effi_inventory = None
        effi_url = get("MOM_EFFI_INVENTORY_URL", "")
        effi_token = get("MOM_EFFI_INVENTORY_TOKEN", "")
        effi_key = get("MOM_EFFI_API_KEY", "")
        cotizador = get("MOM_EFFI_COTIZADOR_URL", "")
        cotizador_token = get("MOM_EFFI_COTIZADOR_TOKEN", "")
        if effi_url or effi_token or effi_key or cotizador or cotizador_token:
            if self.demo:
                raise ValueError("La demostración pública requiere inventario ficticio")
            if sum(map(bool, (effi_key, effi_url or effi_token, cotizador or cotizador_token))) > 1:
                raise ValueError("Configura una sola fuente de inventario para Effi")
            if bool(cotizador) != bool(cotizador_token):
                raise ValueError("El cotizador de inventario requiere origen y credencial propios")
            opener = build_opener(NoRedirect)
            if effi_key or cotizador_token:
                self.effi_inventory = EffiArticleInventory(
                    cotizador_token or effi_key, opener, principal=get("MOM_EFFI_BRANCH_PRINCIPAL", "Principal"),
                    la_14=get("MOM_EFFI_BRANCH_LA_14", "Local la 14" if cotizador else "La 14"),
                    catalog_path=get("MOM_EFFI_CATALOG_PATH"), cotizador=cotizador or None,
                )
            else:
                self.effi_inventory = EffiStockFeed(effi_url, effi_token, opener)
        self.cart_followup_test = self.sim and get("MOM_CART_FOLLOWUP_TEST") == "yes"
        self.instagram_account = get("MOM_INSTAGRAM_TEST_ACCOUNT", "") if self.sim else ""
        self.instagram_secret = get("MOM_INSTAGRAM_TEST_SECRET", "") if self.sim else ""
        self.instagram_verify = get("MOM_INSTAGRAM_TEST_VERIFY", "") if self.sim else ""
        if self.instagram_account or self.instagram_secret or self.instagram_verify:
            if (not re.fullmatch(r"[0-9]{1,32}", self.instagram_account)
                    or len(self.instagram_secret) < 20 or len(self.instagram_verify) < 20):
                raise ValueError("Configuración incompleta de Instagram de prueba")
        self.facebook_account = get("MOM_FACEBOOK_TEST_PAGE", "") if self.sim else ""
        self.facebook_secret = get("MOM_FACEBOOK_TEST_SECRET", "") if self.sim else ""
        self.facebook_verify = get("MOM_FACEBOOK_TEST_VERIFY", "") if self.sim else ""
        if self.facebook_account or self.facebook_secret or self.facebook_verify:
            if (not re.fullmatch(r"[0-9]{1,32}", self.facebook_account)
                    or len(self.facebook_secret) < 20 or len(self.facebook_verify) < 20):
                raise ValueError("Configuración incompleta de Facebook Messenger de prueba")
        self.web_chat = self.sim and get("MOM_WEB_CHAT") == "yes"
        self.team_test = self.sim and not self.demo and get("MOM_TEAM_TEST") == "yes"
        origin = urlsplit(self.base)
        if (self.team_test or self.web_chat) and origin.scheme != "https" and self.host not in {"127.0.0.1", "::1"}:
            raise ValueError("Las cuentas de prueba necesitan HTTPS o un servidor local")
        self.recipients = set(filter(None, get("META_TEST_RECIPIENTS", "").split(",")))
        self.classifier = None
        if get("MOM_OPENAI_TEST") == "yes":
            key = get("OPENAI_API_KEY", "")
            model = get("MOM_OPENAI_MODEL", "")
            if not key or not model:
                raise ValueError("Falta el acceso de OpenAI o el modelo de prueba")
            self.classifier = OpenAIIntents(model, key, build_opener(NoRedirect))
        self.panel = None
        self.panel_pilot = not self.sim and get("MOM_META_PANEL_TEST") == "yes"
        panel_url = get("MOM_PANEL_TEST_URL", "")
        panel_secret = get("MOM_PANEL_TEST_SECRET", "")
        sale_secret = get("MOM_PANEL_SALE_TEST_SECRET", "")
        if self.sim and (panel_url or panel_secret or sale_secret):
            self.panel = PanelOrders(panel_url, panel_secret, build_opener(NoRedirect), sale_secret)
        if not self.sim and not self.panel_pilot and (panel_url or panel_secret or sale_secret):
            raise ValueError("La conexión del panel requiere activar el piloto de prueba")
        self.sender = None
        self.media = None
        self.test_video = None
        self.social_senders = {}
        if self.sim:
            self.waba = "SIM-WABA"
            self.number = "SIM-NUMBER"
            self.verify = "sim-verificacion"
            self.app_secret = "sim-firma-solo-ficticia"
            self.data_secret = "sim-datos-solo-ficticios"
            for platform in ("instagram", "facebook"):
                tag = "MOM_" + platform.upper() + "_TEST_"
                if get(tag + "DELIVERY") != "yes":
                    continue
                self.social_senders[platform] = SocialTestSender(
                    platform, get(tag + "VERSION", ""), getattr(self, platform + "_account"),
                    get(tag + "RECIPIENT", ""), get(tag + "TOKEN", ""), self.tenant, self.data_secret,
                    build_opener(NoRedirect),
                )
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
        self.team_test = get("MOM_META_TEAM_TEST") == "yes"
        if self.team_test and self.trial_until <= 0:
            raise ValueError("La bandeja de WhatsApp de prueba requiere una fecha de cierre")
        if self.effi_inventory and not self.team_test:
            raise ValueError("La consulta de Effi por WhatsApp requiere la bandeja de prueba activa")
        if self.panel_pilot:
            if not self.team_test or not re.fullmatch(r"573[0-9]{9}", next(iter(self.recipients))):
                raise ValueError("El panel piloto requiere la bandeja de prueba y un número colombiano autorizado")
            self.panel = PanelOrders(panel_url, panel_secret, build_opener(NoRedirect), sale_secret)
        if get("MOM_META_MEDIA_TEST") == "yes":
            key = get("OPENAI_API_KEY", "")
            vision = get("MOM_VISION_TEST_MODEL", "")
            audio = get("MOM_AUDIO_TEST_MODEL", "")
            if not key or not all(re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", model) for model in (vision, audio)):
                raise ValueError("Faltan los modelos o la clave de OpenAI para adjuntos")
            manifest = get("MOM_IMAGE_REFERENCE_MANIFEST")
            references = load_references(manifest) if manifest else ()
            self.media = TestMedia(version, self.number, token, key, vision, audio,
                                  build_opener(NoRedirect), references)
        elif self.team_test:
            self.media = TestMedia(version, self.number, token, "", "", "", build_opener(NoRedirect))
        self.test_video = get("MOM_META_TEST_VIDEO_ID") or None
        if self.test_video and not MEDIA_ID.fullmatch(self.test_video):
            raise ValueError("Identificador de video de prueba inválido")
        self.sender = MetaTestSender(version, self.number, token, self.recipients)
