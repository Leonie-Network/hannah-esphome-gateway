"""WebUI: which devices there are, how they are doing, and what else is in the network."""
from __future__ import annotations

import base64
import binascii
import hmac
import logging
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from . import __version__
from .assets import AssetClient, AssetError
from .config import DeviceConfig
from .manager import DeviceManager
from .store import AssetSettings, DeviceStore

log = logging.getLogger(__name__)

_STATIC = Path(__file__).parent / "static"

# The colours of the Hannah WebUI
_CSS = """
*{box-sizing:border-box}
body{margin:0;background:#030712;color:#f3f4f6;font:14px/1.45 ui-sans-serif,system-ui,sans-serif}
header{display:flex;align-items:center;gap:10px;padding:12px 24px;background:#111827;border-bottom:1px solid #1f2937}
header b{letter-spacing:-.01em}
header span.muted{font:12px ui-monospace,monospace}
main{max-width:960px;margin:0 auto;padding:24px 16px}
h2{font-size:18px;margin:28px 0 12px;display:flex;justify-content:space-between;align-items:center}
h2:first-child{margin-top:0}
.card{background:#111827;border:1px solid #1f2937;border-radius:12px;overflow:hidden}
.row{display:flex;flex-wrap:wrap;gap:12px;align-items:center;padding:12px 16px;border-bottom:1px solid #1f293780}
.row:last-child{border-bottom:0}
.info{flex:1;min-width:220px}
.muted{color:#6b7280}
.small{font-size:12px}
.warn{color:#fbbf24}
.dot{width:8px;height:8px;border-radius:50%;background:#4b5563;flex:none}
.on{background:#34d399;box-shadow:0 0 6px 2px #34d39966}
.problem{background:#fbbf24;box-shadow:0 0 6px 2px #fbbf2466}
form{display:flex;flex-wrap:wrap;gap:6px;margin:0}
input{background:#1f2937;border:1px solid #374151;border-radius:8px;color:inherit;padding:6px 8px;font:12px ui-sans-serif,system-ui,sans-serif}
input:focus{outline:0;border-color:#10b981}
input[name=key],input[name=url],input[name=token]{width:19em}
input:disabled{color:#6b7280}
button,.button{background:#059669;border:0;border-radius:8px;color:#fff;padding:6px 12px;font:500 12px ui-sans-serif,system-ui,sans-serif;cursor:pointer;text-decoration:none}
button:hover{background:#10b981}
.secondary,.button{background:#1f2937;border:1px solid #374151;color:#d1d5db}
.secondary:hover,.button:hover{background:#374151}
.flash{margin-bottom:16px;border:1px solid #f43f5e40;background:#f43f5e1a;color:#fda4af;border-radius:8px;padding:10px 16px}
"""


def _valid_key(key: str) -> bool:
    try:
        return not key or len(base64.b64decode(key, validate=True)) == 32
    except (binascii.Error, ValueError):
        return False


def _hidden(name: str, value) -> str:
    return f'<input type="hidden" name="{name}" value="{escape(str(value))}">'


def _key_input(placeholder: str) -> str:
    return f'<input type="password" name="key" placeholder="{placeholder}" autocomplete="new-password">'


class WebUi:
    def __init__(self, password: str, port: int, store: DeviceStore, manager: DeviceManager, mdns,
                 settings: AssetSettings, assets: AssetClient):
        self._password = password
        self._port = port
        self._store = store
        self._manager = manager
        self._mdns = mdns
        self._settings = settings
        self._assets = assets
        self._runner: web.AppRunner | None = None

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._guard])
        app.router.add_get("/", self._index)
        app.router.add_get("/favicon.png", self._favicon)
        app.router.add_post("/device", self._save)
        app.router.add_post("/remove", self._remove)
        app.router.add_post("/assets", self._save_assets)
        return app

    async def start(self) -> None:
        if not self._password:
            log.info("No web.password set: the WebUI is off")
            return
        self._runner = web.AppRunner(self.app())
        await self._runner.setup()
        await web.TCPSite(self._runner, port=self._port).start()
        log.info("WebUI on port %d", self._port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    @web.middleware
    async def _guard(self, request: web.Request, handler):
        if not self._authorized(request.headers.get("Authorization", "")):
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="Hannah ESPHome Gateway"'})
        # Browsers send the login along with forms from other sites, so those are refused
        if request.method == "POST":
            origin = request.headers.get("Origin") or request.headers.get("Referer", "")
            if urlsplit(origin).netloc != request.host:
                raise web.HTTPForbidden(text="cross-site request refused")
        return await handler(request)

    def _authorized(self, header: str) -> bool:
        kind, _, token = header.partition(" ")
        if kind.lower() != "basic":
            return False
        try:
            password = base64.b64decode(token).partition(b":")[2]
        except (binascii.Error, ValueError):
            return False
        return hmac.compare_digest(password, self._password.encode())

    async def _favicon(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(_STATIC / "favicon-32.png")

    async def _save(self, request: web.Request) -> web.Response:
        """Adds a device or gives a known one a new key."""
        form = await request.post()
        host = str(form.get("host", "")).strip()
        key = str(form.get("key", "")).strip()
        known = self._store.get(host)
        try:
            port = int(str(form.get("port") or (known.port if known else 6053)))
        except ValueError:
            port = 0
        if not host or any(c.isspace() or c == "/" for c in host) or not 0 < port < 65536:
            return await self._page("Host oder Port ist ungültig.")
        if not _valid_key(key):
            return await self._page("Der API-Key ist ungültig. Er steht im ESPHome-YAML unter api.encryption.key.")
        device = DeviceConfig(host, port, key)
        try:
            self._store.save(device)
        except OSError as exc:
            log.error("Cannot save the device: %s", exc)
            return await self._page(f"Speichern fehlgeschlagen: {exc.strerror}. Ist das Volume beschreibbar?")
        await self._manager.apply(device)
        raise web.HTTPSeeOther("/")

    async def _remove(self, request: web.Request) -> web.Response:
        host = str((await request.post()).get("host", ""))
        if self._store.is_configured(host):
            return await self._page("Dieses Gerät steht in der config.yaml und lässt sich nur dort entfernen.")
        try:
            self._store.remove(host)
        except OSError as exc:
            log.error("Cannot remove the device: %s", exc)
            return await self._page(f"Speichern fehlgeschlagen: {exc.strerror}. Ist das Volume beschreibbar?")
        await self._manager.remove(host)
        raise web.HTTPSeeOther("/")

    async def _save_assets(self, request: web.Request) -> web.Response:
        form = await request.post()
        configured = self._settings.configured
        url = "" if configured.url else str(form.get("url", "")).strip().rstrip("/")
        token = "" if configured.token else str(form.get("token", "")).strip()
        if url:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.netloc:
                return await self._page("Die Adresse des Asset-Servers muss mit http:// oder https:// beginnen.")
        try:
            self._settings.save(url, token)
        except OSError as exc:
            log.error("Cannot save the settings: %s", exc)
            return await self._page(f"Speichern fehlgeschlagen: {exc.strerror}. Ist das Volume beschreibbar?")
        if self._settings.url:
            try:
                await self._assets.check()
            except AssetError as exc:
                return await self._page(f"Gespeichert, aber der Asset-Server antwortet nicht wie erwartet: {exc}")
        raise web.HTTPSeeOther("/")

    def _asset_card(self) -> str:
        configured = self._settings.configured
        url = (f'<input name="url" value="{escape(self._settings.url)}" placeholder="http://192.168.1.5:8080"'
               f'{" disabled" if configured.url else ""}>')
        hint = "Token gesetzt" if self._settings.token else "Token"
        token = (f'<input type="password" name="token" placeholder="{hint}" autocomplete="new-password"'
                 f'{" disabled" if configured.token else ""}>')
        both = configured.url and configured.token
        button = "" if both else "<button>Speichern</button>"
        note = ("Grau hinterlegte Werte kommen aus der config.yaml oder der Umgebung."
                if configured.url or configured.token else
                "Für Timer-Jingle, Weckton und Hinweistöne. Braucht zusätzlich MQTT.")
        return (f'<div class="card"><div class="row"><form method="post" action="/assets">{url}{token}{button}'
                f'</form></div><div class="row small muted">{note}</div></div>')

    async def _index(self, request: web.Request) -> web.Response:
        return await self._page()

    def _device_row(self, config: DeviceConfig) -> str:
        device = self._manager.get(config.host)
        connected = bool(device and device.connected)
        problem = device.problem if device else ""
        dot = "on" if connected else "problem" if problem else ""
        title = escape((device.name if device else "") or config.host)
        details = [escape(f"{config.host}:{config.port}")]
        if connected:
            details += [escape(device.device_id), f"ESPHome {escape(device.version)}"]
        state = f'<div class="small warn">{escape(problem)}</div>' if problem else (
            "" if connected else '<div class="small muted">nicht verbunden</div>')
        remove = "" if self._store.is_configured(config.host) else (
            f'<form method="post" action="/remove">{_hidden("host", config.host)}'
            '<button class="secondary">Entfernen</button></form>')
        return (f'<div class="row"><span class="dot {dot}"></span><div class="info"><div>{title}</div>'
                f'<div class="small muted">{" · ".join(details)}</div>{state}</div>'
                f'<form method="post" action="/device">{_hidden("host", config.host)}'
                f'{_key_input("neuer API-Key")}<button>Setzen</button></form>{remove}</div>')

    async def _new_devices(self) -> str:
        hosts = {config.host.lower() for config in self._store.devices()}
        ids = {device.device_id for device in self._manager.all() if device.device_id}
        rows = []
        for found in await self._mdns.discovered():
            if found.host.lower() in hosts or found.address in hosts or found.mac in ids:
                continue
            details = [escape(found.address), escape(found.mac), f"ESPHome {escape(found.version)}"]
            rows.append(
                f'<div class="row"><div class="info"><div>{escape(found.friendly_name or found.name)}</div>'
                f'<div class="small muted">{" · ".join(details)}</div></div>'
                f'<form method="post" action="/device">{_hidden("host", found.host)}{_hidden("port", found.port)}'
                f'{_key_input("API-Key")}<button>Hinzufügen</button></form></div>')
        return "".join(rows) or '<div class="row muted">Keine weiteren ESPHome-Geräte gefunden.</div>'

    async def _page(self, error: str = "") -> web.Response:
        devices = "".join(self._device_row(config) for config in self._store.devices())
        flash = f'<div class="flash">{escape(error)}</div>' if error else ""
        body = f"""<!DOCTYPE html>
<html lang="de"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hannah – ESPHome Gateway</title><link rel="icon" type="image/png" href="/favicon.png">
<meta name="theme-color" content="#111827"><style>{_CSS}</style></head><body>
<header><span class="dot on"></span><b>Hannah</b><span class="muted">ESPHome Gateway v{escape(__version__)}</span></header>
<main>{flash}
<h2>Geräte<a class="button" href="/">Aktualisieren</a></h2>
<div class="card">{devices or '<div class="row muted">Noch keine Geräte.</div>'}</div>
<h2>Im Netzwerk gefunden</h2>
<div class="card">{await self._new_devices()}</div>
<h2>Manuell hinzufügen</h2>
<div class="card"><div class="row"><form method="post" action="/device">
<input name="host" placeholder="IP oder Hostname" required><input name="port" placeholder="6053" size="6">
{_key_input("API-Key")}<button>Hinzufügen</button></form></div></div>
<h2>Asset-Server</h2>
{self._asset_card()}
</main></body></html>"""
        return web.Response(text=body, content_type="text/html",
                            headers={"Cache-Control": "no-store"})
