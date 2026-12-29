"""Devices entered in the WebUI, kept in their own file. The config file stays untouched."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict

from .config import AssetsConfig, DeviceConfig, MqttConfig

log = logging.getLogger(__name__)

DEFAULT_CORE_ADDRESS = "127.0.0.1:50051"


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


class Settings:
    """What the WebUI can set. A value from the config or environment wins over it."""

    def __init__(self, path: str, assets: AssetsConfig | None = None, mqtt: MqttConfig | None = None,
                 core_address: str = ""):
        self._path = path
        self.configured_assets = assets or AssetsConfig()
        self.configured_mqtt = mqtt or MqttConfig()
        self.configured_core_address = core_address
        self._assets = AssetsConfig()
        self._mqtt = MqttConfig()
        self._core_address = ""
        try:
            with open(path, encoding="utf-8") as handle:
                stored = json.load(handle)
            self._assets = AssetsConfig(**stored.get("assets", {}))
            self._mqtt = MqttConfig(**stored.get("mqtt", {}))
            self._core_address = str(stored.get("core_address", ""))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            log.error("Cannot read %s: %s", path, exc)

    @property
    def url(self) -> str:
        return (self.configured_assets.url or self._assets.url).rstrip("/")

    @property
    def token(self) -> str:
        return self.configured_assets.token or self._assets.token

    @property
    def mqtt(self) -> MqttConfig:
        configured, stored = self.configured_mqtt, self._mqtt
        # A broker from the config brings its port along
        port = configured.port or (0 if configured.host else stored.port) or 1883
        return MqttConfig(configured.host or stored.host, port,
                          configured.username or stored.username, configured.password or stored.password)

    @property
    def core_address(self) -> str:
        return self.configured_core_address or self._core_address or DEFAULT_CORE_ADDRESS

    def save_assets(self, url: str, token: str) -> None:
        """An empty token keeps the stored one; without any URL the token is dropped."""
        assets = AssetsConfig(url, token or self._assets.token)
        if not url and not self.configured_assets.url:
            assets = AssetsConfig()
        self._write(assets, self._mqtt, self._core_address)

    def save_mqtt(self, host: str, port: int, username: str, password: str) -> None:
        """An empty password keeps the stored one; without a user name or broker it is dropped."""
        mqtt = MqttConfig(host, port, username, password or self._mqtt.password)
        if not username and not self.configured_mqtt.username:
            mqtt.password = ""
        if not host and not self.configured_mqtt.host:
            mqtt = MqttConfig()
        self._write(self._assets, mqtt, self._core_address)

    def save_core_address(self, address: str) -> None:
        self._write(self._assets, self._mqtt, address)

    def _write(self, assets: AssetsConfig, mqtt: MqttConfig, core_address: str) -> None:
        """Raises OSError if the file cannot be written; nothing changes then."""
        _write_private(self._path, {"assets": asdict(assets), "mqtt": asdict(mqtt), "core_address": core_address})
        self._assets, self._mqtt, self._core_address = assets, mqtt, core_address
