"""Serves spoken answers to the devices, which fetch them by URL."""
from __future__ import annotations

import secrets
from collections import OrderedDict

from aiohttp import web

from .audio import to_wav

# Only the latest answers are kept, a device fetches its URL right away
_KEEP = 32


class MediaServer:
    def __init__(self, advertise_host: str, port: int):
        self._base = f"http://{advertise_host}:{port}"
        self._port = port
        self._files: OrderedDict[str, bytes] = OrderedDict()
        self._runner: web.AppRunner | None = None

    def add(self, pcm: bytes, sample_rate: int) -> str:
        name = f"{secrets.token_urlsafe(16)}.wav"
        self._files[name] = to_wav(pcm, sample_rate)
        while len(self._files) > _KEEP:
            self._files.popitem(last=False)
        return f"{self._base}/audio/{name}"

    def get(self, name: str) -> bytes | None:
        return self._files.get(name)

    async def _handle(self, request: web.Request) -> web.Response:
        data = self.get(request.match_info["name"])
        if data is None:
            raise web.HTTPNotFound()
        return web.Response(body=data, content_type="audio/wav")

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/audio/{name}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, port=self._port).start()

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
