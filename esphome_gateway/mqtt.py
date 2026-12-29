"""MQTT connection to Hannah: Core asks for the microphone, the gateway reports ended playbacks."""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Optional

import paho.mqtt.client as paho

from .config import MqttConfig

log = logging.getLogger(__name__)

_PREFIX = "hannah/satellite/"

# called with the device_id whose microphone Core wants open
ListenHandler = Callable[[str], Awaitable[None]]


class MqttLink:
    """Does nothing without a configured broker."""

    def __init__(self, config: MqttConfig, client_id: str):
        self._config = config
        self._client_id = client_id
        self._client: Optional[paho.Client] = None
        self._devices: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._on_listen: Optional[ListenHandler] = None

    def start(self, on_listen: ListenHandler) -> None:
        if not self._config.host:
            log.info("No MQTT broker configured: no follow-up questions")
            return
        self._loop = asyncio.get_running_loop()
        self._on_listen = on_listen
        self._client = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id=self._client_id)
        if self._config.username:
            self._client.username_pw_set(self._config.username, self._config.password)
        self._client.on_connect = self._connected
        self._client.on_disconnect = self._disconnected
        self._client.on_message = self._message
        # Connects in paho's own thread and keeps retrying
        self._client.connect_async(self._config.host, self._config.port)
        self._client.loop_start()

    def stop(self) -> None:
        if self._client:
            self._client.disconnect()
            self._client.loop_stop()
            self._client = None

    def watch(self, device_id: str) -> None:
        self._devices.add(device_id)
        if self._client:
            self._client.subscribe(f"{_PREFIX}{device_id}/listen", qos=1)

    def unwatch(self, device_id: str) -> None:
        self._devices.discard(device_id)
        if self._client:
            self._client.unsubscribe(f"{_PREFIX}{device_id}/listen")

    def playback_done(self, device_id: str) -> None:
        if self._client and self._client.is_connected():
            self._client.publish(f"{_PREFIX}{device_id}/playback_done", "", qos=1)

    # ── paho thread ──────────────────────────────────────────────────────

    def _connected(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.warning("MQTT broker %s refused the connection: %s", self._config.host, reason_code)
            return
        log.info("Connected to the MQTT broker %s", self._config.host)
        for device_id in list(self._devices):
            client.subscribe(f"{_PREFIX}{device_id}/listen", qos=1)

    def _disconnected(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.warning("Lost the MQTT broker: %s", reason_code)

    def _message(self, client, userdata, message) -> None:
        # Core never retains `listen`; a retained one is stale and would open the microphone
        if message.retain:
            return
        parts = message.topic.split("/")
        if len(parts) == 4 and parts[3] == "listen" and parts[2] in self._devices:
            self._loop.call_soon_threadsafe(self._spawn, parts[2])

    def _spawn(self, device_id: str) -> None:
        task = self._loop.create_task(self._on_listen(device_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
