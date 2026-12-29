"""Configuration file."""
from __future__ import annotations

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
class Config:
    hannah_address: str
    advertise_host: str
    devices: list[DeviceConfig]
    gateway_id: str = "esphome-gateway"
    listen_port: int = 8098
    speech: SpeechConfig = field(default_factory=SpeechConfig)


def parse(raw: dict) -> Config:
    http = raw.get("http") or {}
    devices = [DeviceConfig(**entry) for entry in raw.get("devices") or []]
    if not devices:
        raise ValueError("config: no devices configured")
    if not http.get("advertise_host"):
        raise ValueError("config: http.advertise_host is missing")
    return Config(
        hannah_address=(raw.get("hannah") or {}).get("address", "127.0.0.1:50051"),
        advertise_host=http["advertise_host"],
        listen_port=int(http.get("listen_port", 8098)),
        gateway_id=(raw.get("gateway") or {}).get("id", "esphome-gateway"),
        devices=devices,
        speech=SpeechConfig(**(raw.get("speech") or {})),
    )


def load(path: str) -> Config:
    with open(path, encoding="utf-8") as handle:
        return parse(yaml.safe_load(handle) or {})
