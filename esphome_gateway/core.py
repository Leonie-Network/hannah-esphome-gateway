"""Connection to Hannah Core. Towards Core the gateway is a satellite proxy without a UDP address."""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Optional

import grpc
import grpc.aio
from hannah_grpc import client as hannah_client
from hannah_proto.v2 import hannah_pb2 as pb

log = logging.getLogger(__name__)

_HEARTBEAT_S = 10.0
_RECONNECT_S = 5.0

# (device_id, pcm, sample_rate) of a complete announcement
PlayHandler = Callable[[str, bytes, int], Awaitable[None]]


class CoreLink:
    def __init__(self, address: str, gateway_id: str):
        self._address = address
        self._gateway_id = gateway_id
        self._channel: Optional[grpc.aio.Channel] = None
        self._stubs: Optional[hannah_client.VersionedStub] = None
        self._online: dict[str, str] = {}  # device_id -> address
        self._chunks: dict[str, bytearray] = {}
        self._tasks: set[asyncio.Task] = set()

    async def _stub(self):
        if self._stubs is None:
            self._channel = grpc.aio.insecure_channel(
                self._address, interceptors=hannah_client.aio_interceptors())
            self._stubs = hannah_client.VersionedStub(self._channel)
        stub = await self._stubs.resolve()
        if self._stubs.previous:
            self._stubs.reset()
            raise RuntimeError("Hannah Core is too old for this gateway (no hannah.v2 API)")
        return stub

    async def satellite_online(self, device_id: str, address: str) -> None:
        self._online[device_id] = address
        await self._notify_registered(device_id, address)

    async def _notify_registered(self, device_id: str, address: str) -> None:
        try:
            stub = await self._stub()
            response = await stub.NotifySatelliteRegistered(
                pb.SatelliteRegistration(device_id=device_id, address=address))
            log.info("Core: %s %s", device_id, response.message)
        except (grpc.aio.AioRpcError, RuntimeError) as exc:
            log.warning("Could not register %s with Core: %s", device_id, exc)

    async def satellite_gone(self, device_id: str) -> None:
        if self._online.pop(device_id, None) is None:
            return
        try:
            stub = await self._stub()
            await stub.NotifySatelliteGone(pb.SatelliteRegistration(device_id=device_id))
        except (grpc.aio.AioRpcError, RuntimeError) as exc:
            log.warning("Could not tell Core that %s is gone: %s", device_id, exc)

    async def submit_audio(self, device_id: str, pcm: bytes) -> pb.SubmitSatelliteAudioResponse:
        stub = await self._stub()
        return await stub.SubmitSatelliteAudio(
            pb.SubmitSatelliteAudioRequest(device_id=device_id, audio_pcm=pcm, sample_rate=16000))

    def collect(self, command, on_play: PlayHandler) -> None:
        """One chunk of an announcement. Plays once the last one is there."""
        device_id = command.device_id
        if device_id not in self._online:
            return
        buffer = self._chunks.setdefault(device_id, bytearray())
        buffer += command.audio_pcm
        if not command.is_last:
            return
        del self._chunks[device_id]
        task = asyncio.create_task(on_play(device_id, bytes(buffer), command.sample_rate))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def run(self, on_play: PlayHandler) -> None:
        """Keeps the RegisterProxy stream open, reconnecting until cancelled."""
        while True:
            try:
                await self._run_once(on_play)
                log.warning("Core closed the proxy stream")
            except (grpc.aio.AioRpcError, RuntimeError) as exc:
                log.warning("No connection to Core: %s", exc)
            self._chunks.clear()
            if self._stubs is not None:
                self._stubs.reset()
            await asyncio.sleep(_RECONNECT_S)

    async def _run_once(self, on_play: PlayHandler) -> None:
        stub = await self._stub()

        async def heartbeats():
            while True:
                yield pb.ProxyHeartbeat(proxy_id=self._gateway_id)
                await asyncio.sleep(_HEARTBEAT_S)

        call = stub.RegisterProxy(
            heartbeats(),
            metadata=hannah_client.stream_metadata(self._stubs.service, "RegisterProxy"))
        async for command in call:
            kind = command.WhichOneof("command")
            if kind == "ack":
                log.info("Connected to Hannah Core at %s", self._address)
                # A restarted Core has forgotten the satellites
                for device_id, address in list(self._online.items()):
                    await self._notify_registered(device_id, address)
            elif kind == "play_audio":
                self.collect(command.play_audio, on_play)

    async def close(self) -> None:
        for device_id in list(self._online):
            await self.satellite_gone(device_id)
        if self._channel:
            await self._channel.close()
