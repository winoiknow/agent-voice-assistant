<p align="center"><img src="docs/banner.png" alt="enCadence Room speaker" width="100%"></p>

# agent-voice-assistant

A light but capable, **headless** wake-word voice assistant for ARM64 single-board
computers (Raspberry Pi, Banana Pi, Orange Pi, …). It is a **client** of an
OpenAI-Realtime-compatible [speech2speech](https://github.com/winoiknow/encadence-speech2speech)
server: all STT / LLM / TTS happen off-device. On the SBC it runs wake-word
detection (openWakeWord), a reSpeaker XVF3800 4-mic array (on-board AEC +
beamforming), and can play and announce media via Music Assistant / Home Assistant.

## Install (on the SBC)

One line — installs system deps, the package, the reSpeaker `xvf_host` binary, a
udev rule, runs a config wizard, and registers a systemd user service:

```bash
curl -fsSL https://raw.githubusercontent.com/winoiknow/encadence-smart-speaker/main/install.sh | bash
```

The wizard asks for a setup code from the
[enCadence console](#connecting-with-a-setup-code) or your speech2speech URL/API key, the wake word (defaults to the
bundled **`Belvedere`** model), and optional Music Assistant / Home Assistant
control. Make the setup code when the wizard asks for it, a few minutes in, because it works for
10 minutes. The music player is built after that, which is slow on a small board but needs no more
answers. Secrets go to `~/.config/voiceagent/secrets.env` (mode 600), never into
`config.yaml`. Manage it with:

```bash
systemctl --user status voiceagent
journalctl --user -u voiceagent -f
voiceagent init --force          # re-run the wizard
```

> ### ⏱️ Time sync is essential
> the sendspin player's multi-room playback is **clock-driven**: the SBC and your
> **Music Assistant** host **must share the same time source**, or playback sync drifts and
> start/resume buffering gets worse. Install **chrony** (the installer does) and
> point both machines at the **same NTP server**.

> ### Audio routing note
> If the device runs a desktop/PulseAudio session, the XVF3800 is the pulse default
> source/sink — capture via `default` and keep **CH0 only**
> (`audio.capture_channels: 2`, `capture_pick_channel: 0`); the wizard sets this.
> CH0 is the hardware-AEC'd/beamformed channel; capturing the raw stereo downmix
> reintroduces speaker echo (false wakes, barge-ins, STT hallucinations).

### Music player (sendspin-cpp)

The device is a [sendspin](https://github.com/Sendspin/sendspin-cpp) player so Music
Assistant can stream to it (and the assistant can act as a DJ). The installer builds
the native **sendspin-cpp `basic_client`** from source via
`scripts/build-sendspin-cpp.sh` — installed to `~/.local/bin/sendspin-cpp` — and the
app supervises it as a sidecar (`media.sendspin.enabled`). It:

- advertises over **mDNS** (`_sendspin._tcp`), so MA auto-discovers it and mirrors it
  into Home Assistant as a `media_player` entity — **requires the system
  `avahi-daemon`** (the installer installs and enables it);
- plays to the **PortAudio default sink** (the XVF3800) with **music-only software
  volume** — ducking the music never touches the assistant's TTS;
- implements the protocol's **volume role**, so MA's `volume_set` (and the agent's
  Music-Assistant volume tool) land directly and audibly. *(This replaces an earlier
  Python `sendspin` CLI that didn't truly implement volume, which forced a turn-end
  replay workaround — now removed.)*

**Music Assistant 2.11 or newer** is required, and it has to **pair** with the player once:

1. In Music Assistant, open the new player's settings and start pairing. Leave the window open.
2. On the device, look up the code: `grep pairing_code ~/.local/state/voiceagent/voiceagent.log | tail -1`
3. Enter it in that same window. Every time the window opens, there's a new code.

The player's identity and the pairing are in `~/.sendspin.json`. Keep that file private; without it,
the player is a new one that has to be paired again. Point
`media.home_assistant.media_player_entity` at the entity MA assigns it.

> **Updating from sendspin-cpp 0.6:** Music Assistant sees a new player. Pair it, remove the old
> player, and give the new one's entity the old name in Home Assistant.

The player re-registers at **volume `0.0` (silent) every time it (re)connects** to
Music Assistant, so a reboot or service restart would otherwise leave music muted.
On startup we wait for the player to come up and, if it's at `0.0`, restore the
**last-known listening level** (persisted next to the log file) — falling back to
`media.startup_volume` (default `0.25`) when there's no record. A player that comes
up with a real volume is left untouched.

## Connecting with a setup code

If you manage your devices with the enCadence console, add a room speaker there. It shows a setup
code that works once, for 10 minutes. The install wizard asks for it. On a device that's already
installed, run:

```bash
~/agent-voice-assistant/.venv/bin/voiceagent enroll console.example.com ABCD-EFGH-JKLM
```

It fills in the server's address, this device's own key and its model, gets a certificate, and
restarts the assistant. The rest of your configuration stays, but comments in `config.yaml` are lost;
the old files are kept next to it, named `.before-enroll`. They contain the old key, so delete them
once everything works.

### Certificates (mTLS)

With a certificate, the key alone is no longer enough, so a key copied from this device is useless
elsewhere. `enroll` turns it on; without the console, set `realtime.certificate_file`. The server
decides whether they're used, see speech2speech's
[CERTIFICATES.md](https://github.com/winoiknow/encadence-speech2speech/blob/main/docs/CERTIFICATES.md).

- The device makes its private key itself and never sends it. It's in the certificate file, readable
  only by its user. Someone who takes the device or its SD card has it too: then remove the device on
  the server and revoke its certificate at the CA.
- It checks once a day, and renews when fewer than 30 days are left. The old certificate stays until
  the server has accepted the new one, and the assistant isn't restarted.
- If a certificate is lost, expired or revoked, an admin has to reset it on the server. The device
  then gets a new one within an hour, or right away after
  `systemctl --user restart voiceagent`.
- In the log, look for `certificate_ready`, `certificate_failed` and `connection_verified`.

## Updating & uninstalling

**Update** — just re-run the installer; it's idempotent. It stops the service,
fast-forwards the repo, reinstalls deps, regenerates the unit, and **restarts** (so
the new code actually takes effect), printing the new revision:

```bash
curl -fsSL https://raw.githubusercontent.com/winoiknow/encadence-smart-speaker/main/install.sh | bash
```

Your `config.yaml` is kept (the wizard is skipped when one exists). New options ship
with safe defaults, so an old config keeps validating — run `voiceagent check-config`
after updating to confirm and print the resolved values. Config is strict (an unknown
key is an error), so if a future release ever *renames* a key, `check-config` points
right at it.

**Uninstall** — removes the systemd service, the PulseAudio pin, the udev rule, and the
music player, then deletes the install dir. Your config/secrets, the player's pairing, and state are
kept unless you add `--purge`; system packages (git, chrony, …) are left alone:

```bash
bash ~/agent-voice-assistant/uninstall.sh            # keep config + state
bash ~/agent-voice-assistant/uninstall.sh --purge    # remove config, secrets, pairing, state too
```

## Develop without hardware

The audio and reSpeaker subsystems have dependency-free mock backends, so the
bring-up commands run on any machine:

```bash
# point at a dev config, or just use env overrides:
VOICEAGENT_AUDIO__BACKEND=mock VOICEAGENT_RESPEAKER__SIMULATE=true \
  voiceagent audio-test          # capture → playback → cue → duck demo
VOICEAGENT_AUDIO__BACKEND=mock VOICEAGENT_RESPEAKER__SIMULATE=true \
  voiceagent led-test            # cycle the LED-ring cues (or: led-test thinking)
VOICEAGENT_RESPEAKER__SIMULATE=true \
  voiceagent respeaker-tune      # apply DSP tuning and read it back
```

On the SBC, set `audio.backend: pipewire`/`alsa` and `respeaker.simulate: false`,
and install the on-device extras:

```bash
pip install -e ".[audio,wakeword]"
pip install --no-deps openwakeword     # see note below
```

> **openWakeWord install note:** openWakeWord hard-requires `tflite-runtime` on
> Linux, which has no aarch64/Python-3.12 wheel. We use its **ONNX** inference path,
> so it's installed `--no-deps`; the `wakeword` extra provides the deps it actually
> needs (`onnxruntime`, `numpy`, `scipy`, `scikit-learn`, `tqdm`, `requests`).
> Models download automatically on first run.

### Custom wake word

`wakeword.models` accepts built-in names **or paths to a custom-trained `.onnx`
model**:

```yaml
wakeword:
  models: ["/home/orangepi/models/hey_panel.onnx"]   # your own phrase
```

Train one with [openWakeWord](https://github.com/dscripka/openWakeWord) and export
to ONNX (the `.tflite` export won't load on our ONNX inference path). Path entries
are validated at startup; built-in names (`alexa`, `hey_jarvis`, …) still work.

## Quick start (development)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

cp config.example.yaml config.yaml      # edit for your network
voiceagent check-config --config config.yaml   # validate + print resolved config
voiceagent run --config config.yaml             # runs until Ctrl-C / SIGTERM
```

## Configuration

A single `config.yaml` drives everything (see `config.example.yaml` for every
documented option). Any value can be overridden by an environment variable using
the `VOICEAGENT_` prefix and `__` between levels:

```bash
VOICEAGENT_REALTIME__HOST=10.0.0.5 VOICEAGENT_LOGGING__LEVEL=DEBUG voiceagent run
```

Precedence: **env > YAML file > defaults**. Secrets (`realtime.api_key`,
`media.home_assistant.token`) use `SecretStr` and are never printed or logged.

The config file path is chosen by `--config PATH`, else `VA_CONFIG`, else
`./config.yaml`, else `/etc/voiceagent/config.yaml`.

## How a turn works (wake → reply)

1. **Wake word** fires → LED ring shows a **pulsing-blue "connecting"** cue and any
   playing music is ducked.
2. The realtime connection is opened and the **instructions prompt is sent first**
   to warm it up. The prompt should end with a line telling the model *not* to reply
   yet, e.g. *"…Do not reply to this prompt; the next instruction is the user request."*
   The **wake word itself is never streamed to the model.**
3. Once the connection is live, the **`acknowledge.wav` earcon plays** and the LED
   turns **green ("speak now")** — only then does the mic start streaming your request.
4. Normal turn-taking follows (listening ⇄ thinking ⇄ speaking), with a follow-up
   window for multi-turn, closing on a closer phrase (e.g. "goodbye") or timeout.

This is controlled by `realtime.warmup_handshake` (default on) and the
`wakeword.wake_sound` earcon (the installer points it at the bundled
`assets/acknowledge.wav`).

## Operation & troubleshooting

**Manage the service**

```bash
systemctl --user status voiceagent
systemctl --user restart voiceagent
systemctl --user stop voiceagent          # stops cleanly in ~2-3 s (see below)
journalctl --user -u voiceagent -f        # follow logs (state= lines track the turn)
```

The state machine logs each transition as `state value=<idle|engaging|listening|
thinking|speaking>`; following the log is the quickest way to see where a turn is.

**A turn hangs in `thinking` (LED stuck pulsing blue).** If the s2s server accepts
the connection but never produces a response, the turn no longer hangs forever: a
**watchdog** (`realtime.turn_watchdog_s`, default 75 s) aborts the turn, plays the
error earcon, and returns to idle (`turn_watchdog_fired` in the log).

The whole stretch from the user finishing to the first audio is **silent on the wire**
— STT, then the Hermes agent's LLM/tool loop (tools run *inside* the agent, so their
latency is invisible to the client), then TTS. The s2s server emits `response.created`
only on the first audio chunk, so a long agent turn looks identical to a dead one. The
watchdog must therefore exceed your backend's *entire* response envelope; tool-free
turns already run ~25–30 s, so keep it generous. The proper fix is **server-side**: have
s2s (or the Hermes adapter) emit an early `response.created`/in-progress or a periodic
keepalive during the gap, so the client can both refresh the watchdog and show honest
"working" feedback — then this can be tightened again.

**The service won't stop / `systemctl stop` hangs.** The app now shuts down
gracefully on `SIGTERM`, interrupting an in-flight (or stalled) turn, so stop
completes in a couple of seconds. The unit also sets `TimeoutStopSec=15` and
`KillMode=mixed` as a backstop. A clean stop logs `orchestrator_stopped → audio_stopped
→ sendspin_stopped → stopped`.

**Audio output flips to HDMI/another card after a reboot.** PulseAudio's
`module-switch-on-connect` grabs whichever sink appears first at boot. The installer
pins the XVF3800 as the default sink/source via `~/.config/pulse/default.pa`
(`# voiceagent-managed`) and unloads that module. To re-pin manually after hardware
changes, re-run `install.sh`, or delete that file to manage PulseAudio yourself.
Verify with `pactl get-default-sink` / `pactl get-default-source`.

**Rapid close→re-wake misbehaves.** After a turn closes, the mic keeps flowing for
`realtime.post_close_grace_s` (default 2.5 s, wake detection suppressed) so the
XVF3800 AEC re-converges after music resume before the next wake is honored.

**Wake→reply feels slow on the first wake after idle.** Opening the s2s connection
costs ~5 s cold. Set `realtime.warm_connection: true` to keep one connection warm
during idle: a wake then reuses it (skipping the connect) and it's recycled on close
and re-opened in the background, so each wake-session still gets a fresh conversation.
If the warm connection isn't ready (a rapid re-wake while it's re-warming) the turn
falls back to an inline connect, so it never regresses. Logs `warm_connection_ready`
/ `realtime_using_warm_connection`. **Single device only** — the s2s server allows
one concurrent session.

## Observability

For a soak run or just to keep an eye on a unit, turn on the heartbeat and a log
file. The orchestrator tracks counters (`wakes_detected`, `wakes_suppressed`,
`conversations_started/closed/failed`, `turn_watchdog_fired`, `barge_ins`,
`realtime_errors`) and latencies (`wake_to_listen_s`, `think_to_speak_s`):

```yaml
logging:
  file: ~/.local/state/voiceagent/voiceagent.log   # rotating structured JSON
observability:
  heartbeat_interval_s: 60        # a 'heartbeat' log line every minute
  metrics_file: ~/.local/state/voiceagent/metrics.json
```

The heartbeat lands in journald and the log file; `metrics.json` holds the latest
snapshot (atomically rewritten, safe to `cat`/scrape) — no open port:

```bash
journalctl --user -u voiceagent | grep heartbeat
cat ~/.local/state/voiceagent/metrics.json
```

### Reading the structured log

With `logging.file` set, every log line is written as **one JSON object per line**
(`logging.file_format: json`, the default — set `console` for the human-readable
format instead). The file **rotates** at `logging.file_max_bytes` (default 5 MB,
`0` disables) keeping `logging.file_backups` old files (default 3, e.g.
`voiceagent.log.1`). Secrets are **redacted** before writing: any field whose key
contains `token`/`api_key`/`secret`/`password`, and token-like string values, are
masked as `***redacted***`.

Every object has `timestamp` (UTC ISO-8601), `level`, and `event` (the message
name); the rest of the keys are event-specific context. Parse it with `jq`:

```bash
LOG=~/.local/state/voiceagent/voiceagent.log

tail -n 50 "$LOG" | jq .                          # pretty-print recent lines
jq 'select(.level=="warning" or .level=="error")' "$LOG"   # only problems

# follow a turn live: just the state transitions
tail -f "$LOG" | jq -r 'select(.event=="state") | "\(.timestamp)  \(.value)"'

# everything for one event, e.g. ducking decisions
jq -c 'select(.event|startswith("music_"))' "$LOG"

# latest heartbeat snapshot (counters + latencies)
jq 'select(.event=="heartbeat")' "$LOG" | tail -1
```

Events worth grepping when something looks wrong:

| `event`                     | Means                                                              |
| --------------------------- | ----------------------------------------------------------------- |
| `state` (`value=…`)         | Turn state machine: `engaging→listening→thinking→speaking→idle`.  |
| `turn_watchdog_fired`       | A turn got no response within `realtime.turn_watchdog_s`; aborted. |
| `realtime_error`            | The s2s server returned an error frame (`type`, `message`).        |
| `closer_detected`           | A closer phrase ended the turn.                                    |
| `music_ducked` / `music_unducked` | Player attenuated at engage / restored at close (`to=`, `agent_changed=` — kept the agent's mid-turn volume change instead of restoring). |
| `tool_call` (`name=…`)      | An agent tool call s2s forwarded (most run invisibly in the agent). |
| `warm_connection_ready` / `realtime_using_warm_connection` | Warm s2s connection armed / reused for a wake. |
| `heartbeat`                 | Periodic metrics snapshot (mirrors `metrics.json`).               |

A quick sanity sweep after a session:

```bash
jq -r 'select(.event|IN("turn_watchdog_fired","realtime_error","music_restore_failed"))
       | "\(.timestamp) \(.event) \(.message // .error // "")"' "$LOG"
```

> **"Set the volume" gets confirmed but doesn't change.** With the sendspin-cpp
> player, MA's `volume_set` lands directly on the audible player, so this should just
> work (the agent's Music-Assistant volume tool too). If it doesn't: confirm the
> player is the cpp one (`media_player.*` shows a real `volume_level`, not `null`) and
> that `avahi-daemon` is running so MA actually reached it. *(The old Python
> `sendspin` CLI didn't implement volume — MA dropped the command as "unavailable
> player" — which is exactly why we moved to sendspin-cpp.)*

## Multi-device wake arbitration

When several units are within earshot, you don't want them all answering one wake
word. Turn on `arbitration.enabled` and give the units the same `community` string:
on wake, each unit broadcasts a tiny UDP message — `{community, device_id, ts,
strength}` where **strength = wake score + the wake's audio energy (RMS)** — collects
peers' announcements for `window_ms`, and the **strongest (closest/loudest) wins**
(ties broken by `device_id`, so every unit agrees). The rest suppress and stay idle.

Periodic presence beacons let a unit know whether any peers exist, so a **solo unit
answers immediately** — the arbitration window only costs latency when peers are
actually present. Correlating "the same wake" across units leans on the shared clock,
so keep chrony/NTP in sync (you already need it for media). It fails *open*: any error
or no peers ⇒ handle the wake. Disabled by default.

Verify two units see each other on the LAN before relying on it:

```bash
voiceagent arbitration-test -s 30      # run on each unit; they should list each
                                       # other as peers and trade synthetic wakes
```

## Commands

All take `--config PATH` (else `VA_CONFIG`, else the standard locations). The
hardware test commands run against the mock backends when `audio.backend: mock`
and `respeaker.simulate: true`, so they work on a laptop too.

| Command | What it does |
| --- | --- |
| `voiceagent run` | Start the assistant (the systemd service runs this). |
| `voiceagent check-config` | Validate config and print the resolved values (secrets redacted). |
| `voiceagent init [--force]` | Interactive setup wizard → `config.yaml` + `secrets.env`. |
| `voiceagent enroll [server] [code]` | Connect with a setup code from the enCadence console. |
| `voiceagent audio-test` | Capture → playback → wake cue → duck demo. |
| `voiceagent led-test [state]` | Drive the LED ring (a state, or cycle all). |
| `voiceagent respeaker-tune` | Apply the configured XVF3800 DSP tuning and read it back. |
| `voiceagent wake-test [-s N]` | Listen for the wake word and print detections + latency. |
| `voiceagent realtime-test [-s N]` | One full conversation against the s2s server. |
| `voiceagent media-test [-s N]` | Run the sendspin-cpp player for Music Assistant discovery. |
| `voiceagent arbitration-test [-s N]` | Multi-device wake arbitration over UDP (run on each unit). |

## Feature knobs at a glance

Everything below is in `config.yaml` (see `config.example.yaml` for the full set);
each links to the section above:

| Feature | Enable / tune | Default |
| --- | --- | --- |
| Warm-up handshake (wake word never sent) | `realtime.warmup_handshake` | on |
| Turn-stall watchdog | `realtime.turn_watchdog_s` | 75 s |
| Warm s2s connection (kills cold-connect latency) | `realtime.warm_connection` | off |
| This device's certificate (mTLS) | `realtime.certificate_file` | off |
| Music duck vs. pause on a turn | `media.on_turn` | duck |
| Multi-device wake arbitration | `arbitration.enabled` + `community` | off |
| Heartbeat metrics + `metrics.json` | `observability.heartbeat_interval_s` / `metrics_file` | 60 s / off |
| Structured log file | `logging.file` | off |

## Development

```bash
ruff check .          # lint
mypy                  # type-check (strict)
pytest                # tests
```

## License

Apache 2.0, see [LICENSE](LICENSE). © 2026 winoiknow (Eric Alborn, Anteon Group).
