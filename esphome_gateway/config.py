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
    port: int = 0  # 0: 1883
    username: str = ""
    password: str = ""


@dataclass
class HannahConfig:
    address: str = ""  # empty: enter it in the WebUI, or Core on this host


@dataclass
class AssetsConfig:
    url: str = ""  # empty: enter it in the WebUI, or go without sounds
    token: str = ""


@dataclass
class WebConfig:
    password: str = ""  # empty: the WebUI is off
    port: int = 8099


@dataclass
class Config:
    hannah_address: str  # empty: not set in the file or environment
    devices: list[DeviceConfig]
    advertise_host: str = ""  # empty: detected per device
    gateway_id: str = "esphome-gateway"
    listen_port: int = 8098
    speech: SpeechConfig = field(default_factory=SpeechConfig)
    mqtt: MqttConfig = field(default_factory=MqttConfig)
    web: WebConfig = field(default_factory=WebConfig)
    assets: AssetsConfig = field(default_factory=AssetsConfig)
    devices_file: str = ""  # empty: devices.json next to the config file


def parse_block(cls, name: str, raw: dict, env):
    """A config block; a set environment variable wins over the file."""
    values = dict(raw)
    values.pop("devices_file", None)
    for key in cls.__dataclass_fields__:
        value = env.get(f"HANNAH_GATEWAY_{name.upper()}__{key.upper()}")
        if value:
            values[key] = value
    config = cls(**values)
    for key, spec in cls.__dataclass_fields__.items():
        value = getattr(config, key)
        setattr(config, key, int(value) if spec.type == "int" else str(value or ""))
    return config


def parse(raw: dict, env=os.environ) -> Config:
    http = raw.get("http") or {}
    devices = [DeviceConfig(**entry) for entry in raw.get("devices") or []]
    web = parse_block(WebConfig, "web", raw.get("web") or {}, env)
    if not devices and not web.password:
        raise ValueError("config: configure devices, or set web.password to add them in the WebUI")
    return Config(
        hannah_address=parse_block(HannahConfig, "hannah", raw.get("hannah") or {}, env).address,
        advertise_host=http.get("advertise_host") or "",
        listen_port=int(http.get("listen_port", 8098)),
        gateway_id=(raw.get("gateway") or {}).get("id", "esphome-gateway"),
        devices=devices,
        speech=SpeechConfig(**(raw.get("speech") or {})),
        mqtt=parse_block(MqttConfig, "mqtt", raw.get("mqtt") or {}, env),
        web=web,
        assets=parse_block(AssetsConfig, "assets", raw.get("assets") or {}, env),
        devices_file=(raw.get("web") or {}).get("devices_file") or "",
    )


def load(path: str) -> Config:
    """Without a file the environment has to say enough on its own."""
    try:
        with open(path, encoding="utf-8") as handle:
            return parse(yaml.safe_load(handle) or {})
    except FileNotFoundError:
        return parse({})
