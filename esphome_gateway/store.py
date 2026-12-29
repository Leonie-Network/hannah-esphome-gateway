"""Devices entered in the WebUI, kept in their own file. The config file stays untouched."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict

from .config import AssetsConfig, DeviceConfig

log = logging.getLogger(__name__)


class DeviceStore:
    def __init__(self, path: str, configured: list[DeviceConfig]):
        self._path = path
        self._configured = {device.host: device for device in configured}
        self._stored: dict[str, DeviceConfig] = {}
        try:
            with open(path, encoding="utf-8") as handle:
                self._stored = {entry["host"]: DeviceConfig(**entry) for entry in json.load(handle)}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError) as exc:
            log.error("Cannot read %s: %s", path, exc)

    def devices(self) -> list[DeviceConfig]:
        """Configured and stored devices; a stored entry wins, it is the newer one."""
        return list({**self._configured, **self._stored}.values())

    def get(self, host: str) -> DeviceConfig | None:
        return self._stored.get(host) or self._configured.get(host)

    def is_configured(self, host: str) -> bool:
        return host in self._configured

    def save(self, device: DeviceConfig) -> None:
        self._write({**self._stored, device.host: device})

    def remove(self, host: str) -> None:
        self._write({key: value for key, value in self._stored.items() if key != host})

    def _write(self, stored: dict[str, DeviceConfig]) -> None:
        """Raises OSError if the file cannot be written; nothing changes then."""
        _write_private(self._path, [asdict(device) for device in stored.values()])
        self._stored = stored


def _write_private(path: str, data) -> None:
    """Replaces a JSON file only its owner can read, as it holds keys."""
    temporary = f"{path}.tmp"
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
    os.replace(temporary, path)


class AssetSettings:
    """Where the asset server is. A value from the config or environment wins over the WebUI."""

    def __init__(self, path: str, configured: AssetsConfig):
        self._path = path
        self.configured = configured
        self._stored = AssetsConfig()
        try:
            with open(path, encoding="utf-8") as handle:
                self._stored = AssetsConfig(**json.load(handle)["assets"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError) as exc:
            log.error("Cannot read %s: %s", path, exc)

    @property
    def url(self) -> str:
        return (self.configured.url or self._stored.url).rstrip("/")

    @property
    def token(self) -> str:
        return self.configured.token or self._stored.token

    def save(self, url: str, token: str) -> None:
        """An empty token keeps the stored one; without any URL the token is dropped."""
        stored = AssetsConfig(url, token or self._stored.token)
        if not url and not self.configured.url:
            stored = AssetsConfig()
        _write_private(self._path, {"assets": asdict(stored)})
        self._stored = stored
