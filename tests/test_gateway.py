import asyncio
import hashlib
import io
import logging
import math
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import encode_basic_auth
from aiohttp.test_utils import TestClient, TestServer
from aioesphomeapi import VoiceAssistantEventType as Event
from aioesphomeapi import InvalidEncryptionKeyAPIError, VoiceAssistantFeature as Feature
from aioesphomeapi import MediaPlayerEntityState, NumberState, SwitchState

from esphome_gateway import config
from esphome_gateway.audio import (Endpoint, Endpointer, from_esphome_volume, levels, resample,
                                   to_esphome_volume)
from esphome_gateway.core import CoreLink
from esphome_gateway.device import VoiceDevice, device_id_from_mac
from esphome_gateway.media import MediaServer, local_address_towards
from esphome_gateway.mqtt import MqttLink
from esphome_gateway.store import DeviceStore, Settings
from esphome_gateway.assets import AssetClient, AssetError
from aiohttp import web
from esphome_gateway.audio import to_wav
from esphome_gateway.web import WebUi

FRAME = 960  # 30 ms
SPEECH = b"\x01" * FRAME
SILENCE = b"\x00" * FRAME


def endpointer(**kwargs):
    return Endpointer(lambda frame, rate: frame[0] == 1, **kwargs)


def test_silence_after_speech_ends_the_command():
    detector = endpointer(silence_ms=90)
    assert detector.feed(SPEECH * 3) is Endpoint.LISTENING
    assert detector.feed(SILENCE * 2) is Endpoint.LISTENING
    assert detector.feed(SILENCE) is Endpoint.FINISHED


def test_nobody_speaking_gives_up():
    assert endpointer(no_speech_s=0.09).feed(SILENCE * 3) is Endpoint.NO_SPEECH


def test_long_speech_is_cut_off():
    assert endpointer(max_s=0.15).feed(SPEECH * 5) is Endpoint.FINISHED


def test_resample_changes_the_length():
    assert len(resample(b"\x00\x00" * 24000, 24000)) == 32000


def test_media_server_serves_wav():
    server = MediaServer("192.168.1.10", 8098)
    url = server.add(b"\x00\x00" * 160, 16000)
    assert url.startswith("http://192.168.1.10:8098/audio/")
    with wave.open(io.BytesIO(server.get(url.rsplit("/", 1)[1]))) as wav:
        assert (wav.getframerate(), wav.getnframes()) == (16000, 160)


def test_config_needs_devices_but_no_advertise_host():
    with pytest.raises(ValueError):
        config.parse({"http": {"advertise_host": "h"}})
    assert config.parse({"devices": [{"host": "d"}]}).advertise_host == ""


def test_media_url_uses_the_detected_address_unless_configured():
    address = local_address_towards("127.0.0.1")
    assert address == "127.0.0.1"
    assert MediaServer("", 8098).add(b"", 16000, address).startswith("http://127.0.0.1:8098/")
    assert MediaServer("gw", 8098).add(b"", 16000, address).startswith("http://gw:8098/")


def test_device_id_matches_hannah_satellites():
    assert device_id_from_mac("E0:72:A1:D0:1A:DC") == "e072a1d01adc"


def make_device(features=Feature.VOICE_ASSISTANT, reply=None):
    core = MagicMock()
    core.submit_audio = AsyncMock(return_value=reply)
    media = MagicMock()
    media.add.return_value = "http://gateway/audio/a.wav"
    client = MagicMock()
    device = VoiceDevice(config.DeviceConfig("d"), config.SpeechConfig(), core, media, client=client)
    device.device_id, device.features = "aabb", features
    return device, core, client


def events(client):
    return [call.args[0] for call in client.send_voice_assistant_event.call_args_list]


def test_a_command_is_answered_with_a_url():
    reply = SimpleNamespace(transcript="Licht an", answer="Ok", audio_pcm=b"\x00\x00", sample_rate=24000)

    async def scenario():
        device, core, client = make_device(reply=reply)
        await device.handle_start("c", 0, None, "hey")
        await device.handle_audio(b"\x00\x00" * 160)
        await device.handle_stop(False)  # the device ended the audio
        await device._turn
        return core, client

    core, client = asyncio.run(scenario())
    core.submit_audio.assert_awaited_once_with("aabb", b"\x00\x00" * 160)
    assert events(client)[-3:] == [
        Event.VOICE_ASSISTANT_TTS_START, Event.VOICE_ASSISTANT_TTS_END, Event.VOICE_ASSISTANT_RUN_END]
    assert client.send_voice_assistant_event.call_args_list[-2].args[1] == {"url": "http://gateway/audio/a.wav"}


def test_an_aborted_command_is_not_sent_to_core():
    async def scenario():
        device, core, _ = make_device()
        await device.handle_start("c", 0, None, None)
        await device.handle_audio(b"\x00\x00" * 160)
        await device.handle_stop(True)
        return core

    asyncio.run(scenario()).submit_audio.assert_not_called()


def test_announcements_play_once_complete():
    async def scenario():
        link = CoreLink("core:50051", "gw")
        link._online["aabb"] = "d"
        on_play = AsyncMock()
        for chunk, last in ((b"ab", False), (b"cd", True)):
            link.collect(SimpleNamespace(device_id="aabb", audio_pcm=chunk, is_last=last, sample_rate=16000), on_play)
        link.collect(SimpleNamespace(device_id="other", audio_pcm=b"x", is_last=True, sample_rate=16000), on_play)
        await asyncio.sleep(0)
        return on_play

    asyncio.run(scenario()).assert_awaited_once_with("aabb", b"abcd", 16000)


@pytest.mark.parametrize("audio", [b"", b"\x00\x00" * 160])
def test_a_turn_ends_even_if_the_audio_stops(monkeypatch, audio):
    monkeypatch.setattr("esphome_gateway.device._WATCHDOG_MARGIN_S", 0.0)

    async def scenario():
        device, core, client = make_device()
        device._speech = config.SpeechConfig(no_speech_s=0.01, max_s=0.02)
        await device.handle_start("c", 0, None, None)
        if audio:
            await device.handle_audio(audio)
        await device._watchdog
        return core, client

    core, client = asyncio.run(scenario())
    core.submit_audio.assert_not_called()
    assert events(client)[-2:] == [Event.VOICE_ASSISTANT_ERROR, Event.VOICE_ASSISTANT_RUN_END]


def test_levels_in_dbfs():
    assert levels(b"\x00\x00" * 4) == (-math.inf, -math.inf)
    peak, average = levels(b"\x00\x40\x00\xc0")  # +-16384, half of full scale
    assert round(peak) == round(average) == -6


def test_a_connection_problem_is_explained_once(caplog):
    async def scenario():
        device, _, _ = make_device()
        for _ in range(3):
            await device.on_connect_error(InvalidEncryptionKeyAPIError("nope"))

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert len(caplog.records) == 1
    assert "wrong encryption key" in caplog.text


@pytest.mark.parametrize("fetched", [True, False])
def test_an_unfetched_answer_is_reported(caplog, monkeypatch, fetched):
    monkeypatch.setattr("esphome_gateway.device._FETCH_CHECK_S", 0.0)

    async def scenario():
        device, _, _ = make_device()
        device._media.was_fetched.return_value = fetched
        device._expect_fetch("http://gateway/audio/a.wav")
        await asyncio.sleep(0.01)

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert ("did not fetch" in caplog.text) is not fetched


def test_mqtt_config_and_environment_override():
    raw = {"devices": [{"host": "d"}], "mqtt": {"host": "file", "username": "u"}}
    mqtt = config.parse(raw, env={"HANNAH_GATEWAY_MQTT__HOST": "env", "HANNAH_GATEWAY_MQTT__PORT": "1884"}).mqtt
    assert (mqtt.host, mqtt.port, mqtt.username) == ("env", 1884, "u")
    assert config.parse({"devices": [{"host": "d"}]}, env={}).mqtt.host == ""


@pytest.mark.parametrize("retain,topic,expected", [
    (False, "hannah/satellite/aabb/listen", ["aabb"]),
    (True, "hannah/satellite/aabb/listen", []),
    (False, "hannah/satellite/other/listen", []),
])
def test_only_a_fresh_listen_for_a_known_device_counts(retain, topic, expected):
    async def scenario():
        heard = []

        async def on_command(device_id, command, payload):
            heard.append(device_id)

        link = MqttLink(config.MqttConfig(), "gw")
        link._loop, link._on_command = asyncio.get_running_loop(), on_command
        link.watch("aabb")
        link._message(None, None, SimpleNamespace(topic=topic, retain=retain, payload=b""))
        await asyncio.sleep(0.01)
        return heard

    assert asyncio.run(scenario()) == expected


def test_listen_opens_the_microphone_without_reporting_a_playback():
    async def scenario():
        device, _, client = make_device(
            Feature.VOICE_ASSISTANT | Feature.ANNOUNCE | Feature.START_CONVERSATION)
        device._mqtt = MagicMock()

        async def announce(url, timeout, start_conversation):
            assert start_conversation
            await device.handle_announcement_finished(None)

        client.send_voice_assistant_announcement_await_response = announce
        await device.listen()
        device._mqtt.playback_done.assert_not_called()
        await device.handle_announcement_finished(None)
        device._mqtt.playback_done.assert_called_once_with("aabb")

    asyncio.run(scenario())


def test_the_talk_button_is_reported_but_not_a_wake_word_or_a_follow_up():
    async def scenario():
        device, _, client = make_device(
            Feature.VOICE_ASSISTANT | Feature.ANNOUNCE | Feature.START_CONVERSATION)
        device._mqtt = MagicMock()
        client.send_voice_assistant_announcement_await_response = AsyncMock()
        await device.handle_start("c", 0, None, "hey")
        await device.listen()
        await device.handle_start("c", 0, None, None)  # the follow-up Core asked for
        device._mqtt.ptt_pressed.assert_not_called()
        await device.handle_start("c", 0, None, None)
        device._mqtt.ptt_pressed.assert_called_once_with("aabb")
        device._mqtt.reset_mock()
        device._muted = True
        await device.handle_start("c", 0, None, None)  # still ends an alarm
        device._mqtt.ptt_pressed.assert_called_once_with("aabb")
        device._cancel_turn()

    asyncio.run(scenario())


def test_volume_and_mute_reach_the_device():
    async def scenario():
        device, core, client = make_device()
        device._mqtt = MagicMock()
        device._media_key, device._mute_key = 1, 2
        device.set_volume("40")
        device.set_volume("loud")
        device.set_mute("true")
        await device.handle_start("c", 0, None, "hey")
        await device.handle_audio(b"\x00\x00" * 160)
        return device, core, client

    device, core, client = asyncio.run(scenario())
    client.media_player_command.assert_called_once_with(1, volume=to_esphome_volume(40))
    client.switch_command.assert_called_once_with(2, True)
    device._mqtt.mute_state.assert_called_once_with("aabb", True)
    core.submit_audio.assert_not_called()


def test_states_are_reported_but_not_the_first_switch_state():
    device, _, _ = make_device()
    device._mqtt = MagicMock()
    device._media_key, device._mute_key = 1, 2
    device.handle_state(SwitchState(key=2, state=False))
    device._mqtt.mute_state.assert_not_called()
    device.handle_state(SwitchState(key=2, state=True))
    device._mqtt.mute_state.assert_called_once_with("aabb", True)
    device.handle_state(MediaPlayerEntityState(key=1, volume=to_esphome_volume(60)))
    device._mqtt.volume_state.assert_called_once_with("aabb", 60)


def test_volume_keeps_hannahs_loudness_curve():
    assert (to_esphome_volume(0), to_esphome_volume(100)) == (0.0, 1.0)
    assert to_esphome_volume(40) == pytest.approx(0.838, abs=0.001)  # -8 dB
    assert all(from_esphome_volume(to_esphome_volume(p)) == p for p in range(101))


KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


def test_web_password_allows_a_config_without_devices():
    cfg = config.parse({}, env={"HANNAH_GATEWAY_WEB__PASSWORD": "secret"})
    assert (cfg.devices, cfg.web.password, cfg.web.port) == ([], "secret", 8099)


def test_stored_devices_survive_a_restart_and_override_the_config(tmp_path):
    path = str(tmp_path / "devices.json")
    configured = [config.DeviceConfig("a", encryption_key="old")]
    store = DeviceStore(path, configured)
    store.save(config.DeviceConfig("a", encryption_key="new"))
    store.save(config.DeviceConfig("b"))
    again = DeviceStore(path, configured)
    assert [(d.host, d.encryption_key) for d in again.devices()] == [("a", "new"), ("b", "")]
    again.remove("b")
    assert [d.host for d in DeviceStore(path, configured).devices()] == ["a"]


def test_webui_needs_the_password_adds_devices_and_hides_keys(tmp_path):
    async def scenario():
        store = DeviceStore(str(tmp_path / "devices.json"), [])
        manager = MagicMock()
        manager.apply, manager.remove = AsyncMock(), AsyncMock()
        manager.get.return_value, manager.all.return_value = None, []
        mdns = MagicMock()
        mdns.discovered = AsyncMock(return_value=[])
        async with TestClient(TestServer(WebUi("secret", 0, store, manager, mdns, Settings(str(tmp_path / "settings.json")),
                                             MagicMock(), MagicMock(), MagicMock()).app())) as client:
            login = encode_basic_auth("x", "secret")
            auth = {"Authorization": login}
            origin = {**auth, "Origin": f"http://{client.host}:{client.port}"}
            assert (await client.get("/")).status == 401
            assert (await client.get("/", headers={"Authorization": encode_basic_auth("x", "wrong")})).status == 401
            form = {"host": "d.local", "key": KEY}
            foreign = await client.post("/device", data=form, headers={**auth, "Origin": "http://evil"})
            assert foreign.status == 403
            bad = await client.post("/device", data={"host": "d.local", "key": "nope"}, headers=origin)
            assert "ungültig" in await bad.text()
            assert not store.devices()
            page = await (await client.post("/device", data=form, headers=origin)).text()
            assert "d.local" in page and KEY not in page
            manager.apply.assert_awaited_once_with(config.DeviceConfig("d.local", 6053, KEY))
            await client.post("/remove", data={"host": "d.local"}, headers=origin)
            manager.remove.assert_awaited_once_with("d.local")
            assert not store.devices()

    asyncio.run(scenario())


def test_led_entities_are_optional():
    device, _, client = make_device()
    device.set_led_brightness("50")
    device.set_notifications("true")
    client.number_command.assert_not_called()
    client.switch_command.assert_not_called()


def test_brightness_and_notifications_reach_the_device():
    device, _, client = make_device()
    device._mqtt = MagicMock()
    device._brightness_key, device._notification_key = 3, 4
    device.handle_state(NumberState(key=3, state=100.0))
    device._mqtt.led_brightness_state.assert_not_called()
    device.set_led_brightness("50")
    device.handle_state(NumberState(key=3, state=50.0))
    device.set_notifications("true")
    client.number_command.assert_called_once_with(3, 50)
    client.switch_command.assert_called_once_with(4, True)
    device._mqtt.led_brightness_state.assert_called_once_with("aabb", 50)


WAV = to_wav(b"\x01\x00" * 160, 16000)


def asset_server(requests, data=WAV):
    async def manifest(request):
        requests.append(("manifest", request.headers.get("Authorization")))
        return web.json_response({"assets": {"timer_jingle": {"sha256": hashlib.sha256(WAV).hexdigest()}}})

    async def asset(request):
        requests.append(("asset", request.match_info["name"]))
        return web.Response(body=data)

    app = web.Application()
    app.router.add_get("/manifest", manifest)
    app.router.add_get("/assets/{name}", asset)
    return TestServer(app)


def asset_settings(tmp_path, **configured):
    return Settings(str(tmp_path / "settings.json"), config.AssetsConfig(**configured))


def test_a_sound_is_fetched_once_and_survives_a_server_outage(tmp_path):
    async def scenario():
        requests = []
        async with asset_server(requests) as server:
            assets = AssetClient(asset_settings(tmp_path, url=str(server.make_url("")), token="t"))
            assert await assets.get("timer_jingle") == WAV
            assert await assets.get("timer_jingle") == WAV
            with pytest.raises(AssetError):
                await assets.get("../secret")
            with pytest.raises(AssetError):
                await assets.get("unknown")
        assert requests[:2] == [("manifest", "Bearer t"), ("asset", "timer_jingle")]
        assert [kind for kind, _ in requests].count("asset") == 1
        assets._checked = -1e9  # the manifest is due again, the server is gone
        assert await assets.get("timer_jingle") == WAV

    asyncio.run(scenario())


@pytest.mark.parametrize("data,ok", [(WAV, True), (b"damaged", False)])
def test_core_learns_whether_a_sound_was_played(tmp_path, data, ok):
    async def scenario():
        device, _, _ = make_device(Feature.VOICE_ASSISTANT | Feature.ANNOUNCE)
        device._mqtt = MagicMock()
        device.play = AsyncMock(return_value=True)
        async with asset_server([], data) as server:
            await device.play_asset('{"asset_id": "timer_jingle"}',
                                    AssetClient(asset_settings(tmp_path, url=str(server.make_url("")))))
        device._mqtt.play_asset_result.assert_called_once_with("aabb", "timer_jingle", ok)
        assert device.play.await_count == int(ok)

    asyncio.run(scenario())


def test_configured_asset_values_win_over_the_webui(tmp_path):
    asset_settings(tmp_path).save_assets("http://ui", "from-ui")
    assert (asset_settings(tmp_path).url, asset_settings(tmp_path).token) == ("http://ui", "from-ui")
    settings = asset_settings(tmp_path, token="from-env")
    settings.save_assets("http://other", "")
    assert (settings.url, settings.token) == ("http://other", "from-env")
    assert asset_settings(tmp_path).token == "from-ui"
    asset_settings(tmp_path).save_assets("", "")
    assert (asset_settings(tmp_path).url, asset_settings(tmp_path).token) == ("", "")


def test_webui_saves_the_asset_server_and_hides_the_token(tmp_path):
    async def scenario():
        settings = asset_settings(tmp_path)
        assets = MagicMock()
        assets.check = AsyncMock(return_value=1)
        manager, mdns = MagicMock(), MagicMock()
        manager.all.return_value = []
        mdns.discovered = AsyncMock(return_value=[])
        store = DeviceStore(str(tmp_path / "devices.json"), [])
        async with TestClient(TestServer(WebUi("secret", 0, store, manager, mdns, settings, assets,
                                             MagicMock(), MagicMock()).app())) as client:
            auth = {"Authorization": encode_basic_auth("x", "secret")}
            origin = {**auth, "Origin": f"http://{client.host}:{client.port}"}
            bad = await client.post("/settings/assets", data={"url": "assets", "token": ""}, headers=origin)
            assert "http://" in await bad.text() and not settings.url
            form = {"url": "http://assets:8080/", "token": "very-secret"}
            page = await (await client.post("/settings/assets", data=form, headers=origin)).text()
            assert "http://assets:8080" in page and "very-secret" not in page
            assert (settings.url, settings.token) == ("http://assets:8080", "very-secret")
            assets.check.assert_awaited_once()

    asyncio.run(scenario())


def test_assets_config_from_the_environment():
    cfg = config.parse({"devices": [{"host": "d"}], "assets": {"url": "file"}},
                       env={"HANNAH_GATEWAY_ASSETS__TOKEN": "t"})
    assert (cfg.assets.url, cfg.assets.token) == ("file", "t")


def test_sounds_are_not_queued_and_the_alarm_waits_while_listening():
    async def scenario():
        device, _, client = make_device(Feature.VOICE_ASSISTANT | Feature.ANNOUNCE)
        sent = client.send_voice_assistant_announcement_await_response = AsyncMock()
        assets = MagicMock()
        assets.get = AsyncMock(return_value=to_wav(b"\x01\x00" * 16000 * 5, 16000))
        ring = '{"asset_id": "alarm_ring"}'
        await device.play_asset(ring, assets)
        await device.play_asset(ring, assets)  # five seconds of sound are still running
        assert sent.await_count == 1
        device._sound_ends = 0
        device._endpointer = object()
        await device.play_asset(ring, assets)
        assert sent.await_count == 1
        await device.play_asset('{"asset_id": "timer_jingle"}', assets)
        assert sent.await_count == 2

    asyncio.run(scenario())


def test_a_sound_cut_short_is_not_reported_as_played():
    async def scenario():
        device, _, _ = make_device()
        device._mqtt = MagicMock()
        device._sound_ends = asyncio.get_running_loop().time() + 4
        await device.handle_announcement_finished(None)
        device._mqtt.playback_done.assert_not_called()
        await device.handle_announcement_finished(None)  # whatever ends next counts again
        device._mqtt.playback_done.assert_called_once_with("aabb")

    asyncio.run(scenario())


def test_the_alarm_waits_while_core_works_on_the_answer():
    async def scenario():
        device, _, _ = make_device(Feature.VOICE_ASSISTANT | Feature.ANNOUNCE)
        device.play = AsyncMock(return_value=True)
        device._turn = asyncio.create_task(asyncio.sleep(1))
        await device.play_asset('{"asset_id": "alarm_ring"}', MagicMock())
        device.play.assert_not_awaited()
        device._turn.cancel()

    asyncio.run(scenario())


def test_the_alarm_is_not_queued_behind_an_announcement():
    async def scenario():
        device, _, client = make_device(Feature.VOICE_ASSISTANT | Feature.ANNOUNCE)
        device._mqtt = MagicMock()
        ended = asyncio.Event()

        async def announce(url, timeout):
            await ended.wait()

        client.send_voice_assistant_announcement_await_response = announce
        speaking = asyncio.create_task(device.play(b"\x01\x00" * 16000 * 4, 16000))
        await asyncio.sleep(0)
        assets = MagicMock()
        await device.play_asset('{"asset_id": "alarm_ring"}', assets)
        assets.get.assert_not_called()
        await device.handle_announcement_finished(None)  # the button cut the announcement short
        device._mqtt.playback_done.assert_not_called()
        ended.set()
        await speaking

    asyncio.run(scenario())


def test_the_wake_word_model_is_served():
    async def scenario():
        async with TestClient(TestServer(MediaServer("", 0).app())) as client:
            manifest = await (await client.get("/wakeword.json")).json(content_type=None)
            assert manifest["wake_word"] == "Hey Hannah"
            model = await client.get(f"/{manifest['model']}")
            assert (await model.read())[4:8] == b"TFL3"

    asyncio.run(scenario())


@pytest.mark.parametrize("stored,expected", [(b"0000TFL3new", True), (b"broken file", False), (None, False)])
def test_a_wake_word_model_on_the_asset_server_wins(stored, expected):
    async def scenario():
        assets = MagicMock()
        assets.get = AsyncMock(return_value=stored, side_effect=None if stored else AssetError("none"))
        async with TestClient(TestServer(MediaServer("", 0, assets).app())) as client:
            served = await (await client.get("/wakeword.tflite")).read()
        assets.get.assert_awaited_once_with("wakeword")
        assert (served == stored) is expected and served[4:8] == b"TFL3"

    asyncio.run(scenario())


def test_mqtt_and_core_address_from_the_webui(tmp_path):
    def stored(**configured):
        return Settings(str(tmp_path / "settings.json"), **configured)

    assert (stored().core_address, stored().mqtt.host, stored().mqtt.port) == ("127.0.0.1:50051", "", 1883)
    stored().save_mqtt("broker", 1884, "u", "secret")
    stored().save_core_address("core:50051")
    assert stored().mqtt == config.MqttConfig("broker", 1884, "u", "secret")
    assert stored().core_address == "core:50051"
    fixed = stored(mqtt=config.MqttConfig(host="env"), core_address="env:1")
    assert (fixed.mqtt.host, fixed.mqtt.password, fixed.core_address) == ("env", "secret", "env:1")
    assert stored(mqtt=config.MqttConfig(host="env")).mqtt.port == 1883
    stored().save_mqtt("broker", 0, "", "")
    assert stored().mqtt.password == ""


def test_webui_applies_the_connections_at_once(tmp_path):
    async def scenario():
        settings = Settings(str(tmp_path / "settings.json"))
        core, mqtt = MagicMock(connected=True), MagicMock(connected=True)
        core.set_address, mqtt.reconfigure = AsyncMock(), AsyncMock()
        app = WebUi("secret", 0, DeviceStore(str(tmp_path / "devices.json"), []), MagicMock(), MagicMock(),
                    settings, MagicMock(), core, mqtt).app()
        async with TestClient(TestServer(app)) as client:
            auth = {"Authorization": encode_basic_auth("x", "secret")}
            origin = {**auth, "Origin": f"http://{client.host}:{client.port}"}
            bad = await client.post("/settings/core", data={"address": "core"}, headers=origin)
            assert "host:port" in await bad.text()
            core.set_address.assert_not_awaited()
            await client.post("/settings/core", data={"address": "core:50051"}, headers=origin)
            core.set_address.assert_awaited_once_with("core:50051")
            form = {"host": "broker", "port": "", "username": "u", "password": "very-secret"}
            page = await (await client.post("/settings/mqtt", data=form, headers=origin)).text()
            assert "broker" in page and "very-secret" not in page
            mqtt.reconfigure.assert_awaited_once_with(config.MqttConfig("broker", 1883, "u", "very-secret"))

    asyncio.run(scenario())


def test_a_new_core_address_restarts_the_stream():
    async def scenario():
        link = CoreLink("old:1", "gw")
        seen = []

        async def run_once(on_play):
            seen.append(link._address)
            await asyncio.Event().wait()

        link._run_once = run_once
        task = asyncio.create_task(link.run(AsyncMock()))
        await asyncio.sleep(0.05)
        await link.set_address("new:2")
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return seen

    assert asyncio.run(scenario()) == ["old:1", "new:2"]


def test_the_environment_is_enough_without_a_config_file(tmp_path, monkeypatch):
    path = str(tmp_path / "config.yaml")
    with pytest.raises(ValueError):
        config.load(path)
    monkeypatch.setenv("HANNAH_GATEWAY_WEB__PASSWORD", "secret")
    assert config.load(path).web.password == "secret"
