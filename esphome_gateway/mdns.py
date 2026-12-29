"""Listens for ESPHome devices the whole time, so that their names resolve from the cache."""
from __future__ import annotations

import asyncio

from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf

_SERVICE = "_esphomelib._tcp.local."
# Time for the devices to answer the first query
_SETTLE_S = 3.0


class Mdns:
    def __init__(self):
        self.zeroconf: AsyncZeroconf | None = None
        self._browser: AsyncServiceBrowser | None = None

    async def start(self) -> None:
        self.zeroconf = AsyncZeroconf()
        # The browser fills the zeroconf cache; we don't need its events yet
        self._browser = AsyncServiceBrowser(
            self.zeroconf.zeroconf, _SERVICE, handlers=[lambda **_: None])
        await asyncio.sleep(_SETTLE_S)

    async def stop(self) -> None:
        if self._browser:
            await self._browser.async_cancel()
        if self.zeroconf:
            await self.zeroconf.async_close()
