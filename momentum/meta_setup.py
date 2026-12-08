"""Registro explícito de la cuenta aislada en el webhook de la app."""
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .transport import NoRedirect


def subscribe_test_account(cfg, app_id):
    if cfg.sim or not app_id.isascii() or not app_id.isdecimal():
        raise ValueError("La suscripción requiere una app y una cuenta de prueba")
    base = cfg.sender.url.rsplit("/", 2)[0]
    token = cfg.sender.token
    opener = build_opener(NoRedirect)

    def graph(path, *, bearer=token, post=False):
        request = Request(f"{base}/{path}", data=b"" if post else None,
                          headers={"Authorization": "Bearer " + bearer})
        with opener.open(request, timeout=8) as response:
            return json.load(response)

    def subscribed():
        return any(item.get("whatsapp_business_api_data", {}).get("id") == app_id
                   for item in graph(f"{cfg.waba}/subscribed_apps").get("data", []))

    try:
        debug = graph("debug_token?" + urlencode({"input_token": token}),
                      bearer=f"{app_id}|{cfg.app_secret}").get("data", {})
        if debug.get("app_id") != app_id or debug.get("is_valid") is not True:
            return "token_no_corresponde_a_la_app"
        phones = graph(f"{cfg.waba}/phone_numbers?fields=id")
        if (phones.get("paging", {}).get("next")
                or [item.get("id") for item in phones.get("data", [])] != [cfg.number]):
            return "cuenta_no_aislada"
        if not subscribed():
            result = graph(f"{cfg.waba}/subscribed_apps", post=True)
            if result.get("success") is not True or not subscribed():
                return "suscripcion_no_verificada"
    except HTTPError as error:
        return f"rechazada_http_{error.code}"
    except (URLError, OSError, ValueError, TypeError, AttributeError):
        return "no_verificada"
    return "verificada"
