"""One ESPHome voice device."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import wave

import webrtcvad
from aioesphomeapi import (APIClient, APIConnectionError, InvalidEncryptionKeyAPIError,
                           ReconnectLogic, RequiresEncryptionAPIError, ResolveAPIError)
from aioesphomeapi import VoiceAssistantEventType as Event
from aioesphomeapi import VoiceAssistantFeature as Feature
from aioesphomeapi import (MediaPlayerEntityState, MediaPlayerInfo, NumberInfo, NumberState,
                           SwitchInfo, SwitchState)

from . import __version__
from .assets import AssetClient, AssetError
from .audio import (SAMPLE_RATE, Endpoint, Endpointer, from_esphome_volume, from_wav, levels, resample,
                    to_esphome_volume)
from .config import DeviceConfig, SpeechConfig
from .core import CoreLink
from .media import MediaServer, local_address_towards
from .mqtt import MqttLink

log = logging.getLogger(__name__)

_ANNOUNCE_TIMEOUT_S = 120.0
_SPEAKER_CHUNK = 1024
# Slack on the audio-based limits before the clock ends a turn
_WATCHDOG_MARGIN_S = 2.0
# A device fetches its audio right away, or not at all
_FETCH_CHECK_S = 10.0
# Speech that stays below this peak is hardly recognisable
_QUIET_PEAK_DBFS = -30.0
# Silence announced to open the microphone
_LISTEN_SILENCE = bytes(SAMPLE_RATE // 5 * 2)
_LISTEN_TIMEOUT_S = 15.0
# The sound Core repeats until someone says stop
_ALARM_SOUND = "alarm_ring"
# A device may report the end a little before the audio's length has passed
_SOUND_SLACK_S = 0.5


def explain(error: Exception) -> str:
    """What the user can do about a failed connection."""
    if isinstance(error, InvalidEncryptionKeyAPIError):
        return "wrong encryption key: use api.encryption.key from the device's ESPHome config"
    if isinstance(error, RequiresEncryptionAPIError):
        return "the device needs an encryption key: set encryption_key in the gateway config"
    if isinstance(error, ResolveAPIError):
        return "the name does not resolve: try the IP address"
    return str(error)


def device_id_from_mac(mac: str) -> str:
    """The same form Hannah satellites use: lower case, no separators."""
    return mac.replace(":", "").replace("-", "").lower()


class VoiceDevice:
    def __init__(self, config: DeviceConfig, speech: SpeechConfig, core: CoreLink, media: MediaServer,
                 client: APIClient | None = None, zeroconf=None, mqtt: MqttLink | None = None):
        self._config = config
        self._speech = speech
        self._core = core
        self._media = media
        self._mqtt = mqtt
        self._opening_mic = False
        self._follow_up_until = 0.0
        self._sending_sound = False
        self._sound_ends = 0.0
        self._announcing = asyncio.Lock()
        self._media_key: int | None = None
        self._mute_key: int | None = None
        self._volume: int | None = None
        self._muted = False
        self._switch_on: bool | None = None
        self._brightness_key: int | None = None
        self._notification_key: int | None = None
        self._brightness: int | None = None
        self._zeroconf = zeroconf
        self.client = client or APIClient(
            config.host, config.port, "", noise_psk=config.encryption_key or None,
            client_info=f"hannah-esphome-gateway {__version__}", zeroconf_instance=zeroconf)
        self.device_id = ""
        self.features = 0
        self._endpointer: Endpointer | None = None
        self._audio = bytearray()
        self._turn: asyncio.Task | None = None
        self._watchdog: asyncio.Task | None = None
        self._local_address = ""
        self.problem = ""
        self.connected = False
        self.name = ""
        self.version = ""
        self._unsubscribe = None
        self._reconnect: ReconnectLogic | None = None

    async def start(self) -> None:
        self._reconnect = ReconnectLogic(
            client=self.client, on_connect=self.on_connect, on_disconnect=self.on_disconnect,
            zeroconf_instance=self._zeroconf, on_connect_error=self.on_connect_error)
        await self._reconnect.start()

    async def stop(self) -> None:
        if self._reconnect:
            await self._reconnect.stop()
        await self.client.disconnect()
        await self.on_disconnect(True)

    async def on_connect_error(self, error: Exception) -> None:
        problem = explain(error)
        if problem != self.problem:  # it retries forever, say it once
            self.problem = problem
            log.warning("%s: cannot connect: %s", self._config.host, problem)

    async def on_connect(self) -> None:
        self.problem = ""
        try:
            info = await self.client.device_info()
        except APIConnectionError as exc:
            log.warning("%s: no device info: %s", self._config.host, exc)
            return
        self.features = info.voice_assistant_feature_flags_compat(self.client.api_version)
        if not self.features & Feature.VOICE_ASSISTANT:
            log.warning("%s (%s, ESPHome %s) has no voice assistant, ignoring it",
                        info.name, self._config.host, info.esphome_version)
            self.problem = "no voice assistant on this device"
            return
        self.connected, self.name, self.version = True, info.name, info.esphome_version
        self.device_id = device_id_from_mac(info.mac_address)
        self._local_address = local_address_towards(self.client.connected_address)
        self._unsubscribe = self.client.subscribe_voice_assistant(
            handle_start=self.handle_start,
            handle_stop=self.handle_stop,
            handle_audio=self.handle_audio,
            handle_announcement_finished=self.handle_announcement_finished,
        )
        log.info("%s connected: %s, ESPHome %s", info.name, self.device_id, info.esphome_version)
        await self._find_controls()
        if self._mqtt:
            self._mqtt.watch(self.device_id)
        await self._core.satellite_online(self.device_id, self._config.host)

    async def on_disconnect(self, expected: bool) -> None:
        self.connected = False
        self._cancel_turn()
        self._unsubscribe = None
        if self.device_id:
            log.info("%s disconnected", self.device_id)
            if self._mqtt:
                self._mqtt.unwatch(self.device_id)
            await self._core.satellite_gone(self.device_id)

    # ── Volume, mute and LEDs ────────────────────────────────────────────

    async def _find_controls(self) -> None:
        """The entities Hannah can use, found by type and name. All of them are optional."""
        self._media_key = self._mute_key = self._volume = self._switch_on = None
        self._brightness_key = self._notification_key = self._brightness = None
        try:
            entities, _ = await self.client.list_entities_services()
        except APIConnectionError as exc:
            log.warning("%s: no entity list: %s", self.device_id, exc)
            return
        for entity in entities:
            name = f"{getattr(entity, 'object_id', '')} {entity.name}".lower()
            if isinstance(entity, MediaPlayerInfo) and self._media_key is None:
                self._media_key = entity.key
            elif isinstance(entity, SwitchInfo) and "mute" in name:
                self._mute_key = entity.key
            elif isinstance(entity, SwitchInfo) and "notification" in name:
                self._notification_key = entity.key
            elif isinstance(entity, NumberInfo) and "brightness" in name:
                self._brightness_key = entity.key
        self.client.subscribe_states(self.handle_state)

    def handle_state(self, state) -> None:
        if isinstance(state, MediaPlayerEntityState) and state.key == self._media_key:
            percent = from_esphome_volume(state.volume)
            if percent != self._volume:
                self._volume = percent
                if self._mqtt:
                    self._mqtt.volume_state(self.device_id, percent)
        elif isinstance(state, NumberState) and state.key == self._brightness_key:
            percent = round(state.state)
            # Like the switch: the first state is what the device had, not a change
            if self._brightness is not None and percent != self._brightness and self._mqtt:
                self._mqtt.led_brightness_state(self.device_id, percent)
            self._brightness = percent
        elif isinstance(state, SwitchState) and state.key == self._mute_key:
            # The first state is not a change: what Core asked for must not be overwritten by it
            changed = self._switch_on is not None and state.state != self._switch_on
            self._switch_on = state.state
            if changed:
                self._muted = state.state
                if self._mqtt:
                    self._mqtt.mute_state(self.device_id, state.state)

    def set_volume(self, payload: str) -> None:
        try:
            percent = max(0, min(100, int(payload)))
        except ValueError:
            log.warning("%s: invalid volume %r", self.device_id, payload)
            return
        if self._media_key is None:
            log.warning("%s: no media_player, cannot set the volume", self.device_id)
            return
        log.info("%s: volume %d %%", self.device_id, percent)
        self.client.media_player_command(self._media_key, volume=to_esphome_volume(percent))

    def set_mute(self, payload: str) -> None:
        self._muted = payload.lower() in ("true", "1")
        log.info("%s: %s", self.device_id, "muted" if self._muted else "unmuted")
        if self._muted:
            self._cancel_turn()
        if self._mute_key is not None:
            self._switch_on = self._muted
            self.client.switch_command(self._mute_key, self._muted)
        if self._mqtt:
            self._mqtt.mute_state(self.device_id, self._muted)

    def set_led_brightness(self, payload: str) -> None:
        if self._brightness_key is None:
            return
        try:
            percent = max(0, min(100, int(payload)))
        except ValueError:
            log.warning("%s: invalid LED brightness %r", self.device_id, payload)
            return
        self._brightness = percent
        self.client.number_command(self._brightness_key, percent)
        if self._mqtt:
            self._mqtt.led_brightness_state(self.device_id, percent)

    def set_notifications(self, payload: str) -> None:
        if self._notification_key is not None:
            self.client.switch_command(self._notification_key, payload.lower() in ("true", "1"))

    # ── Voice pipeline ───────────────────────────────────────────────────

    async def handle_start(self, conversation_id, flags, audio_settings, wake_word_phrase) -> int:
        self._cancel_turn()
        # Without a wake word it is the talk button, unless Core has just asked for the microphone
        follow_up = asyncio.get_running_loop().time() < self._follow_up_until
        self._follow_up_until = 0.0
        if not wake_word_phrase and not follow_up and self._mqtt:
            self._mqtt.ptt_pressed(self.device_id)
        if self._muted:
            log.info("%s: muted, ignoring %s", self.device_id, wake_word_phrase or "the button")
            self.client.send_voice_assistant_event(Event.VOICE_ASSISTANT_RUN_START, None)
            self.client.send_voice_assistant_event(Event.VOICE_ASSISTANT_RUN_END, None)
            return 0
        vad = webrtcvad.Vad(self._speech.vad_aggressiveness)
        self._endpointer = Endpointer(
            vad.is_speech, self._speech.silence_ms, self._speech.no_speech_s, self._speech.max_s)
        self._audio = bytearray()
        self.client.send_voice_assistant_event(Event.VOICE_ASSISTANT_RUN_START, None)
        self.client.send_voice_assistant_event(Event.VOICE_ASSISTANT_STT_START, None)
        log.info("%s: listening (%s)", self.device_id, wake_word_phrase or "button")
        self._watchdog = asyncio.create_task(self._watch(self._endpointer))
        return 0  # no UDP port: audio comes over the API connection

    async def handle_audio(self, data: bytes, data2: bytes | None = None) -> None:
        if self._endpointer is None:
            return
        self._audio += data
        state = self._endpointer.feed(data)
        if state is not Endpoint.LISTENING:
            self._finish(state)

    async def handle_stop(self, abort: bool) -> None:
        if abort:
            self._cancel_turn()
        elif self._endpointer is not None:
            self._finish(Endpoint.FINISHED)

    async def _watch(self, endpointer: Endpointer) -> None:
        """The endpointer only counts received audio; if that stops, the clock has to end the turn."""
        await asyncio.sleep(self._speech.no_speech_s + _WATCHDOG_MARGIN_S)
        if self._endpointer is not endpointer:
            return
        if self._audio:
            await asyncio.sleep(max(self._speech.max_s - self._speech.no_speech_s, 0))
            if self._endpointer is not endpointer:
                return
        log.warning("%s: the audio stopped coming after %d bytes", self.device_id, len(self._audio))
        self._finish(Endpoint.FINISHED if endpointer.heard_speech else Endpoint.NO_SPEECH)

    def _finish(self, state: Endpoint) -> None:
        self._endpointer = None
        self._report_audio(state)
        if state is Endpoint.NO_SPEECH:
            self._error("stt-no-text-recognized", "no speech")
            return
        self.client.send_voice_assistant_event(Event.VOICE_ASSISTANT_STT_VAD_END, None)
        self._turn = asyncio.create_task(self._answer(bytes(self._audio)))

    def _report_audio(self, state: Endpoint) -> None:
        peak, average = levels(self._audio)
        log.info("%s: %.1f s of audio, peak %.0f dBFS, average %.0f dBFS", self.device_id,
                 len(self._audio) / 2 / SAMPLE_RATE, peak, average)
        if state is not Endpoint.NO_SPEECH or not self._audio:
            return
        if peak == -math.inf:
            log.warning("%s: only silence, check the microphone pins and channel", self.device_id)
        elif peak < _QUIET_PEAK_DBFS:
            log.warning("%s: no speech and very quiet, try a higher gain_factor for the microphone",
                        self.device_id)

    def _expect_fetch(self, url: str) -> None:
        def check() -> None:
            if not self._media.was_fetched(url):
                log.warning("%s: the device did not fetch %s; if it cannot reach that address, "
                            "set http.advertise_host", self.device_id, url)

        asyncio.get_running_loop().call_later(_FETCH_CHECK_S, check)

    def _cancel_turn(self) -> None:
        self._endpointer = None
        if self._watchdog:
            self._watchdog.cancel()
            self._watchdog = None
        if self._turn and not self._turn.done():
            self._turn.cancel()
        self._turn = None

    def _error(self, code: str, message: str) -> None:
        send = self.client.send_voice_assistant_event
        send(Event.VOICE_ASSISTANT_ERROR, {"code": code, "message": message})
        send(Event.VOICE_ASSISTANT_RUN_END, None)

    async def _answer(self, pcm: bytes) -> None:
        send = self.client.send_voice_assistant_event
        try:
            reply = await self._core.submit_audio(self.device_id, pcm)
        except Exception as exc:  # the device must leave its "thinking" state in any case
            log.error("%s: Core did not answer: %s", self.device_id, exc)
            self._error("intent-failed", "Hannah did not answer")
            return
        send(Event.VOICE_ASSISTANT_STT_END, {"text": reply.transcript})
        send(Event.VOICE_ASSISTANT_INTENT_START, None)
        send(Event.VOICE_ASSISTANT_INTENT_END, None)
        if reply.audio_pcm:
            send(Event.VOICE_ASSISTANT_TTS_START, {"text": reply.answer})
            if self.features & Feature.SPEAKER:
                await self._stream(reply.audio_pcm, reply.sample_rate)
            else:
                url = self._media.add(reply.audio_pcm, reply.sample_rate, self._local_address)
                send(Event.VOICE_ASSISTANT_TTS_END, {"url": url})
                self._expect_fetch(url)
        send(Event.VOICE_ASSISTANT_RUN_END, None)

    # ── Audio output ─────────────────────────────────────────────────────

    async def _stream(self, pcm: bytes, sample_rate: int) -> None:
        """For devices with a plain speaker: send the audio over the API, at playback speed."""
        send = self.client.send_voice_assistant_event
        pcm = resample(pcm, sample_rate)
        send(Event.VOICE_ASSISTANT_TTS_STREAM_START, None)
        for offset in range(0, len(pcm), _SPEAKER_CHUNK):
            self.client.send_voice_assistant_audio(pcm[offset:offset + _SPEAKER_CHUNK])
            await asyncio.sleep(_SPEAKER_CHUNK / 2 / SAMPLE_RATE * 0.9)
        send(Event.VOICE_ASSISTANT_TTS_STREAM_END, None)
        # Chunks go out slightly ahead of playback
        await asyncio.sleep(len(pcm) / 2 / SAMPLE_RATE * 0.1)
        self._playback_done()

    async def play_asset(self, payload: str, assets: AssetClient) -> None:
        """A sound from the asset server. Core is told if it failed, an alarm then speaks instead."""
        try:
            asset_id = str(json.loads(payload)["asset_id"])
        except (ValueError, TypeError, KeyError):
            log.warning("%s: invalid play_asset message %r", self.device_id, payload)
            return
        # An ESPHome device queues what it is sent. Core repeats the alarm when it hears nothing back,
        # so a queue would keep ringing long after "stop" and never report its end.
        loop = asyncio.get_running_loop()
        if self._sending_sound or loop.time() < self._sound_ends:
            log.info("%s: still playing, skipping %r", self.device_id, asset_id)
            return
        # Also while Core is still working on what was said: it may well be "stop"
        in_a_turn = self._endpointer is not None or (self._turn is not None and not self._turn.done())
        if asset_id == _ALARM_SOUND and in_a_turn:
            log.info("%s: someone is talking, the alarm waits", self.device_id)
            return
        # Not behind an announcement either: Core sends the alarm again once that has ended
        if asset_id == _ALARM_SOUND and self._announcing.locked():
            log.info("%s: an announcement is playing, the alarm waits", self.device_id)
            return
        ok = False
        self._sending_sound = True
        try:
            pcm, sample_rate = from_wav(await assets.get(asset_id))
        except (AssetError, wave.Error, EOFError, ValueError) as exc:
            log.warning("%s: cannot play the sound %r: %s", self.device_id, asset_id, exc)
        else:
            log.info("%s: playing the sound %r", self.device_id, asset_id)
            ok = await self.play(pcm, sample_rate)
        finally:
            self._sending_sound = False
        if self._mqtt:
            self._mqtt.play_asset_result(self.device_id, asset_id, ok)

    async def play(self, pcm: bytes, sample_rate: int) -> bool:
        """An announcement Core started on its own. False if the device did not play it."""
        try:
            if self.features & Feature.SPEAKER:
                await self._stream(pcm, sample_rate)
            elif self.features & Feature.ANNOUNCE:
                # One at a time: the device would queue them, and nothing would tell when which one ran
                async with self._announcing:
                    url = self._media.add(pcm, sample_rate, self._local_address)
                    self._expect_fetch(url)
                    length = len(pcm) / 2 / sample_rate
                    self._sound_ends = asyncio.get_running_loop().time() + max(length - _SOUND_SLACK_S, 0)
                    await self.client.send_voice_assistant_announcement_await_response(
                        url, _ANNOUNCE_TIMEOUT_S)
            else:
                log.warning("%s: this device cannot play announcements", self.device_id)
                return False
        except (APIConnectionError, asyncio.TimeoutError) as exc:
            log.warning("%s: announcement failed: %s", self.device_id, exc)
            return False
        return True

    async def handle_announcement_finished(self, finished) -> None:
        """Sent after announcements and after spoken answers fetched by URL."""
        log.debug("%s: announcement finished", self.device_id)
        if asyncio.get_running_loop().time() < self._sound_ends:
            # Someone cut a sound short to talk. Reported as done, Core would send the next alarm
            # right away, into the microphone that is just opening.
            self._sound_ends = 0.0
            return
        if not self._opening_mic:
            self._playback_done()

    def _playback_done(self) -> None:
        if self._mqtt:
            log.info("%s: playback done", self.device_id)
            self._mqtt.playback_done(self.device_id)

    async def listen(self) -> None:
        """Core asked a question: open the microphone without a wake word."""
        if self._muted:
            return
        needed = Feature.ANNOUNCE | Feature.START_CONVERSATION
        if self.features & needed != needed:
            log.warning("%s: this device cannot open its microphone on request (needs a media_player "
                        "and a current ESPHome)", self.device_id)
            return
        log.info("%s: Core asked for the microphone", self.device_id)
        url = self._media.add(_LISTEN_SILENCE, SAMPLE_RATE, self._local_address)
        self._expect_fetch(url)
        self._opening_mic = True
        # The device starts the pipeline right after the silence, which may be after this call returns
        self._follow_up_until = asyncio.get_running_loop().time() + _LISTEN_TIMEOUT_S
        try:
            await self.client.send_voice_assistant_announcement_await_response(
                url, _LISTEN_TIMEOUT_S, start_conversation=True)
        except (APIConnectionError, asyncio.TimeoutError) as exc:
            log.warning("%s: could not open the microphone: %s", self.device_id, exc)
            self._follow_up_until = 0.0
        finally:
            self._opening_mic = False
