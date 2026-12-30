"""WebUI: the devices, what else is in the network, and the settings."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import logging
import os
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from . import __version__
from .assets import AssetClient, AssetError
from .config import DeviceConfig
from .core import CoreLink
from .manager import DeviceManager
from .mqtt import MqttLink
from .store import DeviceStore, Settings

log = logging.getLogger(__name__)

_STATIC = Path(__file__).parent / "static"

# The colours of the Hannah WebUI
_CSS = """
*{box-sizing:border-box}
body{margin:0;background:#030712;color:#f3f4f6;font:14px/1.45 ui-sans-serif,system-ui,sans-serif}
header{display:flex;align-items:center;gap:10px;padding:12px 24px;background:#111827;border-bottom:1px solid #1f2937}
header b{letter-spacing:-.01em}
header span.muted{font:12px ui-monospace,monospace}
nav{margin-left:auto;display:flex;gap:4px}
nav a{color:#9ca3af;text-decoration:none;padding:6px 12px;border-radius:8px}
nav a:hover{background:#1f2937}
nav a.active{background:#1f2937;color:#f3f4f6}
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
input[name=key],input[name=url],input[name=token],input[name=address],input[name=host]{width:19em}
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


def _valid_port(port: str) -> bool:
    return port.isdecimal() and 0 < int(port) < 65536


def _input(name: str, value, placeholder: str, fixed, extra: str = "") -> str:
    return (f'<input name="{name}" value="{escape(str(value))}" placeholder="{placeholder}"{extra}'
            f'{" disabled" if fixed else ""}>')


def _secret(name: str, label: str, value: str, fixed) -> str:
    """Never shows what is stored, only that something is."""
    hint = f"{label} gesetzt" if value else label
    return (f'<input type="password" name="{name}" placeholder="{hint}" autocomplete="new-password"'
            f'{" disabled" if fixed else ""}>')


def _save_error(exc: OSError) -> str:
    """Names the folder: a missing one means that no volume is mounted there."""
    folder = os.path.dirname(exc.filename or "") or "/config"
    return (f"Speichern fehlgeschlagen: {exc.strerror} ({folder}). "
            f"Ist auf {folder} ein Volume eingehängt und beschreibbar?")


def _status(connected: bool) -> str:
    return f'<span class="dot {"on" if connected else "problem"}"></span>{"Verbunden" if connected else "Nicht verbunden"}'


def _card(action: str, fields: str, all_fixed: bool, note: str, any_fixed: bool) -> str:
    button = "" if all_fixed else "<button>Speichern</button>"
    if any_fixed:
        note += '<span class="muted">Grau hinterlegte Werte kommen aus der config.yaml oder der Umgebung.</span>'
    return (f'<div class="card"><div class="row"><form method="post" action="{action}">{fields}{button}'
            f'</form></div><div class="row small muted">{note}</div></div>')


def _render(active: str, content: str, error: str = "") -> web.Response:
    flash = f'<div class="flash">{escape(error)}</div>' if error else ""
    tabs = ""
    for path, name in (("/", "Geräte"), ("/settings", "Einstellungen")):
        current = ' class="active"' if path == active else ""
        tabs += f'<a href="{path}"{current}>{name}</a>'
    body = f"""<!DOCTYPE html>
<html lang="de"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hannah – ESPHome Gateway</title><link rel="icon" type="image/png" href="/favicon.png">
<meta name="theme-color" content="#111827"><style>{_CSS}</style></head><body>
<header><span class="dot on"></span><b>Hannah</b><span class="muted">ESPHome Gateway v{escape(__version__)}</span><nav>{tabs}</nav></header>
<main>{flash}
{content}
</main></body></html>"""
    return web.Response(text=body, content_type="text/html", headers={"Cache-Control": "no-store"})


class WebUi:
    def __init__(self, password: str, port: int, store: DeviceStore, manager: DeviceManager, mdns,
                 settings: Settings, assets: AssetClient, core: CoreLink, mqtt: MqttLink):
        self._password = password
        self._port = port
        self._store = store
        self._manager = manager
        self._mdns = mdns
        self._settings = settings
        self._assets = assets
        self._core = core
        self._mqtt = mqtt
        self._runner: web.AppRunner | None = None

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._guard])
        app.router.add_get("/", self._index)
        app.router.add_get("/favicon.png", self._favicon)
        app.router.add_post("/device", self._save)
        app.router.add_post("/remove", self._remove)
        app.router.add_get("/settings", self._settings_index)
        app.router.add_post("/settings/core", self._save_core)
        app.router.add_post("/settings/mqtt", self._save_mqtt)
        app.router.add_post("/settings/assets", self._save_assets)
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
            return await self._page(_save_error(exc))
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
            return await self._page(_save_error(exc))
        await self._manager.remove(host)
        raise web.HTTPSeeOther("/")

    async def _save_core(self, request: web.Request) -> web.Response:
        if self._settings.configured_core_address:
            raise web.HTTPSeeOther("/settings")
        address = str((await request.post()).get("address", "")).strip()
        if address:
            host, _, port = address.rpartition(":")
            if not host or "/" in host or any(c.isspace() for c in host) or not _valid_port(port):
                return await self._settings_page("Die Core-Adresse braucht die Form host:port, z. B. 192.168.1.5:50051.")
        if error := self._save_settings(self._settings.save_core_address, address):
            return await self._settings_page(error)
        await self._core.set_address(self._settings.core_address)
        await self._settle(lambda: self._core.connected)
        raise web.HTTPSeeOther("/settings")

    async def _save_mqtt(self, request: web.Request) -> web.Response:
        form = await request.post()
        configured = self._settings.configured_mqtt
        host, username, password = (
            "" if getattr(configured, key) else str(form.get(key, "")).strip()
            for key in ("host", "username", "password"))
        port = "" if configured.port or configured.host else str(form.get("port", "")).strip()
        if "/" in host or any(c.isspace() for c in host):
            return await self._settings_page("Der MQTT-Broker ist nur ein Hostname oder eine IP, ohne mqtt://.")
        if port and not _valid_port(port):
            return await self._settings_page("Der MQTT-Port ist ungültig.")
        if error := self._save_settings(self._settings.save_mqtt, host, int(port or 0), username, password):
            return await self._settings_page(error)
        await self._mqtt.reconfigure(self._settings.mqtt)
        if self._settings.mqtt.host:
            await self._settle(lambda: self._mqtt.connected)
        raise web.HTTPSeeOther("/settings")

    async def _save_assets(self, request: web.Request) -> web.Response:
        form = await request.post()
        configured = self._settings.configured_assets
        url = "" if configured.url else str(form.get("url", "")).strip().rstrip("/")
        token = "" if configured.token else str(form.get("token", "")).strip()
        if url:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.netloc:
                return await self._settings_page("Die Adresse des Asset-Servers muss mit http:// oder https:// beginnen.")
        if error := self._save_settings(self._settings.save_assets, url, token):
            return await self._settings_page(error)
        if self._settings.url:
            try:
                await self._assets.check()
            except AssetError as exc:
                return await self._settings_page(f"Gespeichert, aber der Asset-Server antwortet nicht wie erwartet: {exc}")
        raise web.HTTPSeeOther("/settings")

    def _save_settings(self, save, *values) -> str:
        """What to tell the user if saving failed, else nothing."""
        try:
            save(*values)
        except OSError as exc:
            log.error("Cannot save the settings: %s", exc)
            return _save_error(exc)
        return ""

    async def _settle(self, connected) -> None:
        """Gives a changed connection a moment, so the page shows how it went."""
        for _ in range(30):
            if connected():
                return
            await asyncio.sleep(0.1)

    def _core_card(self) -> str:
        fixed = bool(self._settings.configured_core_address)
        field = _input("address", self._settings.core_address, "192.168.1.5:50051", fixed)
        return _card("/settings/core", field, fixed, _status(self._core.connected), fixed)

    def _mqtt_card(self) -> str:
        configured, mqtt = self._settings.configured_mqtt, self._settings.mqtt
        fixed_port = configured.port or configured.host
        fields = (_input("host", mqtt.host, "Broker", configured.host)
                  + _input("port", mqtt.port, "1883", fixed_port, ' size="6"')
                  + _input("username", mqtt.username, "Benutzer", configured.username)
                  + _secret("password", "Passwort", mqtt.password, configured.password))
        fixed = [configured.host, fixed_port, configured.username, configured.password]
        status = _status(self._mqtt.connected) if mqtt.host else (
            "Ohne Broker: keine Rückfragen, keine Lautstärke, kein Mute, keine Töne.")
        return _card("/settings/mqtt", fields, all(fixed), status, any(fixed))

    def _asset_card(self) -> str:
        configured = self._settings.configured_assets
        fields = (_input("url", self._settings.url, "http://192.168.1.5:8080", configured.url)
                  + _secret("token", "Token", self._settings.token, configured.token))
        return _card("/settings/assets", fields, bool(configured.url and configured.token),
                     "Für Timer-Jingle, Weckton und Hinweistöne. Braucht zusätzlich MQTT.",
                     bool(configured.url or configured.token))

    async def _settings_index(self, request: web.Request) -> web.Response:
        return await self._settings_page()

    async def _settings_page(self, error: str = "") -> web.Response:
        return _render("/settings", f"""<h2>Hannah Core<a class="button" href="/settings">Aktualisieren</a></h2>
{self._core_card()}
<h2>MQTT</h2>
{self._mqtt_card()}
<h2>Asset-Server</h2>
{self._asset_card()}""", error)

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
        return _render("/", f"""<h2>Geräte<a class="button" href="/">Aktualisieren</a></h2>
<div class="card">{devices or '<div class="row muted">Noch keine Geräte.</div>'}</div>
<h2>Im Netzwerk gefunden</h2>
<div class="card">{await self._new_devices()}</div>
<h2>Manuell hinzufügen</h2>
<div class="card"><div class="row"><form method="post" action="/device">
<input name="host" placeholder="IP oder Hostname" required><input name="port" placeholder="6053" size="6">
{_key_input("API-Key")}<button>Hinzufügen</button></form></div></div>""", error)
