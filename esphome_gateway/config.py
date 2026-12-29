"""Configuration file."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

import yaml


@dataclass
class DeviceConfig:
    host: str
    port: int = 6053
    encryption_key: str = ""


@dataclass
class SpeechConfig:
    silence_ms: int = 800
    no_speech_s: float = 5.0
    max_s: float = 15.0
    vad_aggressiveness: int = 2


@dataclass
class MqttConfig:
    host: str = ""  # empty: MQTT is off
    port: int = 1883
    username: str = ""
    password: str = ""


@dataclass
class Config:
    hannah_address: str
    devices: list[DeviceConfig]
    advertise_host: str = ""  # empty: detected per device
    gateway_id: str = "esphome-gateway"
    listen_port: int = 8098
    speech: SpeechConfig = field(default_factory=SpeechConfig)
    mqtt: MqttConfig = field(default_factory=MqttConfig)


def parse_mqtt(raw: dict, env) -> MqttConfig:
    """The `mqtt` block; a set environment variable wins over the file."""
    values = dict(raw)
    for key in ("host", "port", "username", "password"):
        value = env.get(f"HANNAH_GATEWAY_MQTT__{key.upper()}")
        if value:
            values[key] = value
    config = MqttConfig(**values)
    config.port = int(config.port)
    return config


def parse(raw: dict, env=os.environ) -> Config:
    http = raw.get("http") or {}
    devices = [DeviceConfig(**entry) for entry in raw.get("devices") or []]
    if not devices:
        raise ValueError("config: no devices configured")
    return Config(
        hannah_address=(raw.get("hannah") or {}).get("address", "127.0.0.1:50051"),
        advertise_host=http.get("advertise_host") or "",
        listen_port=int(http.get("listen_port", 8098)),
        gateway_id=(raw.get("gateway") or {}).get("id", "esphome-gateway"),
        devices=devices,
        speech=SpeechConfig(**(raw.get("speech") or {})),
        mqtt=parse_mqtt(raw.get("mqtt") or {}, env),
    )


def load(path: str) -> Config:
    with open(path, encoding="utf-8") as handle:
        return parse(yaml.safe_load(handle) or {})
