"""The running devices, one per configured host."""
from __future__ import annotations

import asyncio
from typing import Callable, Iterator

from .config import DeviceConfig
from .device import VoiceDevice


class DeviceManager:
    def __init__(self, create: Callable[[DeviceConfig], VoiceDevice]):
        self._create = create
        self._devices: dict[str, VoiceDevice] = {}
        self._lock = asyncio.Lock()

    async def apply(self, config: DeviceConfig) -> None:
        """Starts a device, replacing the one already running for this host."""
        async with self._lock:
            await self._stop(config.host)
            device = self._create(config)
            self._devices[config.host] = device
            await device.start()

    async def remove(self, host: str) -> None:
        async with self._lock:
            await self._stop(host)

    async def stop(self) -> None:
        async with self._lock:
            for host in list(self._devices):
                await self._stop(host)

    async def _stop(self, host: str) -> None:
        device = self._devices.pop(host, None)
        if device:
            await device.stop()

    def get(self, host: str) -> VoiceDevice | None:
        return self._devices.get(host)

    def by_id(self, device_id: str) -> Iterator[VoiceDevice]:
        return (device for device in list(self._devices.values()) if device.device_id == device_id)

    def all(self) -> list[VoiceDevice]:
        return list(self._devices.values())
