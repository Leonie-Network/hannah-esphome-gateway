"""Listens for ESPHome devices the whole time: their names resolve from the cache, and the
WebUI lists what it has seen."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

_SERVICE = "_esphomelib._tcp.local."
# Time for the devices to answer the first query
_SETTLE_S = 3.0


@dataclass
class Discovered:
    name: str
    host: str
    port: int
    address: str
    mac: str
    version: str
    friendly_name: str


class Mdns:
    def __init__(self):
        self.zeroconf: AsyncZeroconf | None = None
        self._browser: AsyncServiceBrowser | None = None
        self._names: set[str] = set()

    async def start(self) -> None:
        self.zeroconf = AsyncZeroconf()
        self._browser = AsyncServiceBrowser(
            self.zeroconf.zeroconf, _SERVICE, handlers=[self._changed])
        await asyncio.sleep(_SETTLE_S)

    def _changed(self, zeroconf, service_type: str, name: str, state_change: ServiceStateChange) -> None:
        if state_change is ServiceStateChange.Removed:
            self._names.discard(name)
        else:
            self._names.add(name)

    async def discovered(self) -> list[Discovered]:
        found = []
        for full_name in sorted(self._names):
            info = AsyncServiceInfo(_SERVICE, full_name)
            if not info.load_from_cache(self.zeroconf.zeroconf):
                if not await info.async_request(self.zeroconf.zeroconf, 1000):
                    continue
            txt = {key: value or "" for key, value in info.decoded_properties.items()}
            name = full_name.removesuffix(f".{_SERVICE}")
            addresses = info.parsed_addresses()
            found.append(Discovered(
                name=name, host=f"{name}.local", port=info.port or 6053,
                address=addresses[0] if addresses else "", mac=txt.get("mac", "").lower(),
                version=txt.get("version", ""), friendly_name=txt.get("friendly_name", "")))
        return found

    async def stop(self) -> None:
        if self._browser:
            await self._browser.async_cancel()
        if self.zeroconf:
            await self.zeroconf.async_close()
