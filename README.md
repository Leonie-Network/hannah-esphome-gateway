# Hannah ESPHome Gateway

Use ESPHome voice devices (for example the Home Assistant Voice PE) as satellites of
[Hannah](https://github.com/NurPech/hannah).

> **Experimental.** Tried with a single device so far (a Hannah PCB Rev.4 running ESPHome).
> If you have an ESPHome voice device, please try it and open an issue with the log (`--debug`),
> whether it works or not.

```
ESPHome device  <── native API ──  gateway  ── gRPC ──>  Hannah Core
                <── HTTP (audio) ──
```

## Requirements

- **A Hannah Core release newer than 0.111.1.** Older versions switch off their own UDP server
  as soon as the gateway connects, and your Hannah satellites stop working.
- An ESPHome device with the `voice_assistant` component and its API encryption key.
- Python 3.12 or newer, or Docker.

A device serves only one voice client: remove it from Home Assistant, or disable its assistant there.

## Setup

```bash
python -m venv venv && . venv/bin/activate
pip install -r requirements.txt
cp config.example.yaml config.yaml   # edit it
python main.py --probe               # checks the connection to your devices, needs no Hannah
python main.py
```

With Docker, using the published image (`latest` is the last release, `dev` the last build from a branch):

```bash
docker run -d --restart unless-stopped -p 8098:8098 -p 8099:8099 -v /path/to/config:/config ghcr.io/leonie-network/hannah-esphome-gateway
```

The `config.yaml` is optional if `HANNAH_GATEWAY_WEB__PASSWORD` is set. Put it into `/path/to/config`; the WebUI writes its devices there, so do not mount it
read-only. mDNS discovery needs the container in the devices' network, a bridge network does not see it. In a bridge network like this, set
`http.advertise_host` to the address under which the devices reach the host. If the container has its
own address in the devices' network, leave it out: the gateway detects it. Use IP addresses for the
devices: `.local` names are slow or do not resolve inside a container.

After the first start, assign each device a room in Hannah, as for any other satellite.

## MQTT

With the broker Hannah uses (entered in the WebUI, or an `mqtt` block), Hannah can ask a question and the device
listens for the answer without a new wake word, and volume and mute can be set from Hannah. The device
needs a `media_player` for follow-ups and volume. Mute uses a switch with "mute" in its name if the
device has one; in any case the gateway ignores a muted device. Each value
can also be set by environment variable, which wins over the file: `HANNAH_GATEWAY_MQTT__HOST`,
`HANNAH_GATEWAY_MQTT__PORT`, `HANNAH_GATEWAY_MQTT__USERNAME`, `HANNAH_GATEWAY_MQTT__PASSWORD`.

## WebUI

With a `web.password` the gateway serves a page on port 8099: the devices and their state, the ESPHome
devices it finds in the network (mDNS), and a form to add one by address. Log in with any user name and
that password. The page uses plain HTTP, so keep it inside your network.

The settings tab takes the address of Hannah Core, the MQTT broker and the asset server. Changes apply
at once. What is set in `config.yaml` or the environment is only shown there, so leave out what you want to
enter in the WebUI. The address of Core can also be set with `HANNAH_GATEWAY_HANNAH__ADDRESS`. Values
entered in the WebUI are stored in `settings.json` next to `devices.json`, passwords and tokens included;
those are never shown again.

Devices added there are stored in `devices.json` next to the config file, keys included; keys are never
shown again. Devices from `config.yaml` can get a new key in the WebUI, but are removed only in the file.
`devices:` may be left out entirely. Password and port can also be set with `HANNAH_GATEWAY_WEB__PASSWORD`
and `HANNAH_GATEWAY_WEB__PORT`.

## "Hey Hannah"

The gateway brings the wake word of the Hannah satellites as a model for ESPHome. Point your device at it:

```yaml
micro_wake_word:
  models:
    - model: http://<gateway>:8098/wakeword.json
```

ESPHome downloads it while building, so the gateway has to run and be reachable from wherever you build.
Like a satellite, the gateway prefers a model uploaded to the asset server as `wakeword` over the built-in
one. After uploading a new one, build the device again.
If it reacts too rarely or too often, change `probability_cutoff` (0.9) by setting it next to `model:`.

## Sounds

The timer jingle, the alarm tone and the other short sounds come from Hannah's asset server, like on a
Hannah satellite. They need MQTT, the device a `media_player`. Enter address and token of the asset
server in the WebUI, or in an `assets` block (`HANNAH_GATEWAY_ASSETS__URL`,
`HANNAH_GATEWAY_ASSETS__TOKEN`); what is set there cannot be changed in the WebUI. A token entered in
the WebUI is stored in `settings.json` next to `devices.json` and is never shown again. If a sound cannot
be played, Hannah is told, and an alarm speaks instead.

## LEDs and the example config

[esphome/example.yaml](esphome/example.yaml) is a neutral starting point for a device of your own, with
the ring colours of a Hannah satellite. It needs ESPHome 2026.9 or newer. The states while talking (listening, thinking, speaking, error,
muted) are pure ESPHome. From Hannah the gateway passes on unread messages (a switch with
"notification" in its name) and the ring brightness (a number with "brightness" in its name). The
example also has a talk button, which the gateway reports to Hannah: a ringing alarm or timer ends with
one press. Like the wake word it stops a playing sound first (so "stop" can be
said to a ringing alarm), and two volume keys, which change the volume in steps of 10 % like on a Hannah satellite
and show it as a white bar on the ring. All of this is optional, a device without LEDs or keys works
just as well.

## What works

| | |
|---|---|
| Wake word or button, spoken command, spoken answer | implemented |
| Announcements and notifications | implemented |
| Volume and mute | implemented, needs MQTT |
| Do-not-disturb | handled by Hannah Core |
| Follow-up questions without a new wake word | implemented, needs MQTT and a `media_player` |
| Device discovery (mDNS) and WebUI | implemented |
| LED states | see the example config |
| Timer jingle, alarm tone, chimes | implemented, needs MQTT and the asset server |
| "Hey Hannah" wake word | implemented, a model for the device |

Without MQTT the gateway cannot report the end of a playback: Hannah then waits for a safety timeout
after an announcement, and may skip a second one that follows right away.

## Development

```bash
pip install -r requirements-dev.txt
python -m pytest
```
