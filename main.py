"""Hannah ESPHome gateway."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os

from aioesphomeapi import APIClient, APIConnectionError
from hannah_grpc import identity

from esphome_gateway import __version__, config as config_file
from esphome_gateway.assets import AssetClient
from esphome_gateway.core import CoreLink
from esphome_gateway.device import VoiceDevice
from esphome_gateway.manager import DeviceManager
from esphome_gateway.mdns import Mdns
from esphome_gateway.media import MediaServer
from esphome_gateway.mqtt import MqttLink
from esphome_gateway.store import DeviceStore, Settings
from esphome_gateway.web import WebUi

log = logging.getLogger("esphome_gateway")


async def probe(store: DeviceStore, mdns: Mdns) -> None:
    """Connects to every configured device and prints what it can do. Needs no Hannah Core."""
    for device in store.devices():
        client = APIClient(device.host, device.port, "", noise_psk=device.encryption_key or None,
                           zeroconf_instance=mdns.zeroconf)
        try:
            await client.connect(login=True)
            info = await client.device_info()
            flags = info.voice_assistant_feature_flags_compat(client.api_version)
            print(f"{device.host}: {info.name}, MAC {info.mac_address}, ESPHome {info.esphome_version}, "
                  f"voice assistant: {'yes, flags ' + str(flags) if flags else 'no'}")
        except APIConnectionError as exc:
            print(f"{device.host}: connection failed: {exc}")
        finally:
            await client.disconnect()


async def run(cfg: config_file.Config, store: DeviceStore, settings: Settings, mdns: Mdns) -> None:
    identity.set_identity("esphome-gateway", version=__version__)
    core = CoreLink(settings.core_address, cfg.gateway_id)
    assets = AssetClient(settings)
    media = MediaServer(cfg.advertise_host, cfg.listen_port, assets)
    await media.start()
    mqtt = MqttLink(settings.mqtt, cfg.gateway_id)
    devices = DeviceManager(
        lambda device: VoiceDevice(device, cfg.speech, core, media, zeroconf=mdns.zeroconf, mqtt=mqtt))
    web = WebUi(cfg.web.password, cfg.web.port, store, devices, mdns, settings, assets, core, mqtt)

    async def play(device_id: str, pcm: bytes, sample_rate: int) -> None:
        for device in devices.by_id(device_id):
            await device.play(pcm, sample_rate)

    async def command(device_id: str, name: str, payload: str) -> None:
        for device in devices.by_id(device_id):
            if name == "listen":
                await device.listen()
            elif name == "volume/set":
                device.set_volume(payload)
            elif name == "mute/set":
                device.set_mute(payload)
            elif name == "led_brightness/set":
                device.set_led_brightness(payload)
            elif name == "notifications_pending":
                device.set_notifications(payload)
            elif name == "play_asset":
                await device.play_asset(payload, assets)

    try:
        mqtt.start(command)
        for device in store.devices():
            await devices.apply(device)
        await web.start()
        await core.run(play)
    finally:
        await web.stop()
        await devices.stop()
        await core.close()
        mqtt.stop()
        await media.stop()


async def start(cfg: config_file.Config, store: DeviceStore, settings: Settings,
                only_probe: bool) -> None:
    mdns = Mdns()
    await mdns.start()
    try:
        await (probe(store, mdns) if only_probe else run(cfg, store, settings, mdns))
    finally:
        await mdns.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--probe", action="store_true", help="only show what the configured devices can do")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config_file.load(args.config)
    devices_file = cfg.devices_file or os.path.join(os.path.dirname(os.path.abspath(args.config)), "devices.json")
    store = DeviceStore(devices_file, cfg.devices)
    settings = Settings(os.path.join(os.path.dirname(devices_file), "settings.json"),
                        cfg.assets, cfg.mqtt, cfg.hannah_address)
    try:
        asyncio.run(start(cfg, store, settings, args.probe))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
