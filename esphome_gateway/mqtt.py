"""MQTT connection to Hannah, with the same topics a Hannah satellite uses."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable, Optional

import paho.mqtt.client as paho

from .config import MqttConfig

log = logging.getLogger(__name__)

_PREFIX = "hannah/satellite/"

_COMMANDS = ("listen", "volume/set", "mute/set", "led_brightness/set", "notifications_pending",
             "play_asset")

# (device_id, command, payload)
CommandHandler = Callable[[str, str, str], Awaitable[None]]


class MqttLink:
    """Does nothing without a configured broker."""

    def __init__(self, config: MqttConfig, client_id: str):
        self._config = config
        self._client_id = client_id
        self._client: Optional[paho.Client] = None
        self._devices: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._on_command: Optional[CommandHandler] = None

    @property
    def connected(self) -> bool:
        return bool(self._client and self._client.is_connected())

    async def reconfigure(self, config: MqttConfig) -> None:
        """Changes the broker while running."""
        if config == self._config:
            return
        # Stopping waits for paho's thread, which may be busy connecting
        await asyncio.to_thread(self.stop)
        self._config = config
        if self._on_command:
            self.start(self._on_command)

    def start(self, on_command: CommandHandler) -> None:
        self._loop = asyncio.get_running_loop()
        self._on_command = on_command
        if not self._config.host:
            log.info("No MQTT broker configured: no follow-up questions, volume or mute")
            return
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
            self._subscribe(self._client, device_id)

    def unwatch(self, device_id: str) -> None:
        self._devices.discard(device_id)
        if self._client:
            self._client.unsubscribe([f"{_PREFIX}{device_id}/{command}" for command in _COMMANDS])

    def playback_done(self, device_id: str) -> None:
        self._publish(device_id, "playback_done", "")

    def ptt_pressed(self, device_id: str) -> None:
        """The talk button, as a Hannah satellite reports it. Core ends a ringing alarm then."""
        self._publish(device_id, "ptt_pressed", "{}")

    def play_asset_result(self, device_id: str, asset_id: str, ok: bool) -> None:
        self._publish(device_id, "play_asset/result", json.dumps({"asset_id": asset_id, "ok": ok}))

    def volume_state(self, device_id: str, percent: int) -> None:
        self._publish(device_id, "volume/state", str(percent), retain=True)

    def mute_state(self, device_id: str, muted: bool) -> None:
        self._publish(device_id, "mute/state", "true" if muted else "false", retain=True)

    def led_brightness_state(self, device_id: str, percent: int) -> None:
        self._publish(device_id, "led_brightness/state", str(percent), retain=True)

    def _publish(self, device_id: str, topic: str, payload: str, retain: bool = False) -> None:
        if self._client and self._client.is_connected():
            self._client.publish(f"{_PREFIX}{device_id}/{topic}", payload, qos=1, retain=retain)

    def _subscribe(self, client, device_id: str) -> None:
        client.subscribe([(f"{_PREFIX}{device_id}/{command}", 1) for command in _COMMANDS])

    # ── paho thread ──────────────────────────────────────────────────────

    def _connected(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.warning("MQTT broker %s refused the connection: %s", self._config.host, reason_code)
            return
        log.info("Connected to the MQTT broker %s", self._config.host)
        for device_id in list(self._devices):
            self._subscribe(client, device_id)

    def _disconnected(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.warning("Lost the MQTT broker: %s", reason_code)

    def _message(self, client, userdata, message) -> None:
        parts = message.topic.split("/", 3)
        if len(parts) != 4 or parts[2] not in self._devices or parts[3] not in _COMMANDS:
            return
        # Core never retains `listen` or `play_asset`; a retained one is stale and would open
        # the microphone or ring. `mute/set` is retained on purpose.
        if parts[3] in ("listen", "play_asset") and message.retain:
            return
        payload = message.payload.decode(errors="replace").strip()
        self._loop.call_soon_threadsafe(self._spawn, parts[2], parts[3], payload)

    def _spawn(self, device_id: str, command: str, payload: str) -> None:
        task = self._loop.create_task(self._on_command(device_id, command, payload))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
