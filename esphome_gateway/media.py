"""Serves spoken answers to the devices, which fetch them by URL, and the wake word model."""
from __future__ import annotations

import logging
import secrets
import socket
from collections import OrderedDict
from pathlib import Path

from aiohttp import web

from .assets import AssetClient, AssetError
from .audio import to_wav

log = logging.getLogger(__name__)

# Only the latest answers are kept, a device fetches its URL right away
_KEEP = 32
# "Hey Hannah" for ESPHome's micro_wake_word; ESPHome downloads it while building the firmware
_WAKEWORD = Path(__file__).parent / "wakeword"
# The asset under which a newer model replaces the built-in one, as on a Hannah satellite
_WAKEWORD_ASSET = "wakeword"


def local_address_towards(peer: str) -> str:
    """Our own IP on the route to a device. Connecting a UDP socket sends nothing."""
    family = socket.AF_INET6 if ":" in peer else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.connect((peer, 9))
        return sock.getsockname()[0]


class MediaServer:
    def __init__(self, advertise_host: str, port: int, assets: AssetClient | None = None):
        self._assets = assets
        self._advertise_host = advertise_host
        self._port = port
        self._files: OrderedDict[str, bytes] = OrderedDict()
        self._fetched: set[str] = set()
        self._runner: web.AppRunner | None = None

    def add(self, pcm: bytes, sample_rate: int, local_address: str = "") -> str:
        """Returns the URL of the audio. A configured advertise_host wins over local_address."""
        name = f"{secrets.token_urlsafe(16)}.wav"
        self._files[name] = to_wav(pcm, sample_rate)
        while len(self._files) > _KEEP:
            old, _ = self._files.popitem(last=False)
            self._fetched.discard(old)
        host = self._advertise_host or local_address
        if ":" in host:
            host = f"[{host}]"
        return f"http://{host}:{self._port}/audio/{name}"

    def get(self, name: str) -> bytes | None:
        return self._files.get(name)

    def was_fetched(self, url: str) -> bool:
        return url.rsplit("/", 1)[-1] in self._fetched

    async def _handle(self, request: web.Request) -> web.Response:
        data = self.get(request.match_info["name"])
        if data is None:
            raise web.HTTPNotFound()
        self._fetched.add(request.match_info["name"])
        return web.Response(body=data, content_type="audio/wav")

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/audio/{name}", self._handle)
        app.router.add_get("/wakeword/hey_hannah.json", self._manifest)
        app.router.add_get("/wakeword/hey_hannah.tflite", self._model)
        return app

    async def _manifest(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(_WAKEWORD / "hey_hannah.json")

    async def _model(self, request: web.Request) -> web.Response:
        if self._assets:
            try:
                data = await self._assets.get(_WAKEWORD_ASSET)
            except AssetError as exc:
                log.info("Serving the built-in wake word model: %s", exc)
            else:
                if data[4:8] == b"TFL3":
                    log.info("Serving the wake word model from the asset server")
                    return web.Response(body=data, content_type="application/octet-stream")
                log.warning("The asset %r is not a TFLite model, serving the built-in one", _WAKEWORD_ASSET)
        return web.Response(body=(_WAKEWORD / "hey_hannah.tflite").read_bytes(),
                            content_type="application/octet-stream")

    async def start(self) -> None:
        app = self.app()
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, port=self._port).start()

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
