<p align="center"><img src="docs/banner.png" alt="enCadence Room speaker" width="100%"></p>

# enCadence room speaker

A voice assistant for the kitchen or living room, on a small computer such as an Orange Pi or Raspberry Pi. It listens for its wake
word, talks with the AI on your own server, shows with a ring of lights what it's doing, and plays music through Music Assistant.

Only the wake word is recognized on the device. The rest happens on your
[speech2speech](https://github.com/winoiknow/encadence-speech2speech) server.

**[Wiki](https://github.com/winoiknow/enCadence-voice/wiki/Room-speakers)** · **[All settings](docs/GUIDE.md)** · **[Fix a problem](docs/GUIDE.md#operation--troubleshooting)**

## What you need

**Hardware**

| Part | |
|---|---|
| Computer | A 64-bit ARM board. It's in daily use on an Orange Pi Zero 2W with 4 GB of memory, where it uses about 310 MB |
| Microphone | A [reSpeaker XVF3800](https://wiki.seeedstudio.com/respeaker_xvf3800_introduction/), connected by USB. It removes the speaker's own sound, so you can interrupt it |
| Loudspeaker | Connected to the reSpeaker |

**On the board**

- [ ] Ubuntu or Debian for ARM, 64-bit, with Python 3.11 or later. It's in use on Ubuntu 24.04. It needs no screen and no desktop
- [ ] A normal user who may use `sudo`. Don't install it as root
- [ ] About 1 GB of free space, and an internet connection

**On your network**

- [ ] An [enCadence server](https://github.com/winoiknow/enCadence-voice/wiki/Install) with at least one [realtime model](https://github.com/winoiknow/enCadence-voice/wiki/Services-and-models#realtime-models). Any other speech2speech server works too, with its address and key
- [ ] For music: Music Assistant 2.11 or later
- [ ] So that the music gets quieter while you talk: Home Assistant with its Music Assistant integration, its address, and a [long-lived access token](https://www.home-assistant.io/docs/authentication/#your-account-profile). **Have the token ready before you start**

## Getting started

### 1. Run the installer

On the board, as your normal user:

```bash
curl -fsSL https://raw.githubusercontent.com/winoiknow/encadence-smart-speaker/main/install.sh | bash
```

It installs what's needed and asks for your password once. The first questions come after a few minutes.

### 2. Connect it with a setup code

<img src="docs/setup-code.png" alt="The setup code and the console's address for a room speaker" width="480">

First it asks for a name and a room. When it asks for a **setup code**, make one in the enCadence console: **Devices → Add device → Room speaker**.
Enter the code, and then the console's address.

The code works for 10 minutes and is used after the last question, so don't take a long break in between.

Without a console, leave it empty and enter your server's address and key instead.

### 3. Answer the other questions

They are about the wake word, sound, music and Home Assistant. If you're not sure, press Enter: the suggested answers are right for most
boards. The wake word is **"Belvedere"** unless you choose another.

After that, the installer builds the music player. That's slow on a small board, but it needs no more answers.

If it ends with **Restart the board once**, do that: `sudo reboot`. From then on, the speaker starts by itself with the board, also after a power cut.

### 4. Try it

Say the wake word. The lights show what it's doing:

| Lights | Meaning |
|---|---|
| Pulsing blue | It's connecting or thinking |
| Green | It's listening. Speak now |
| Rainbow, with a jingle | It has started and is ready for its wake word |

To stop, say "goodbye" or stay quiet.

### 5. Pair the music player

Music Assistant finds the player by itself, but has to be paired with it once:

1. In Music Assistant, open the new player's settings and start pairing. **Leave that window open.**
2. On the board, look up the code: `grep pairing_code ~/.local/state/voiceagent/voiceagent.log | tail -1`
3. Enter it in the same window. Every time the window opens, there's a new code.

With Home Assistant connected, the music gets quieter while you talk.

## Everyday tasks

| To | Do this |
|---|---|
| See if it runs | `systemctl --user status voiceagent` |
| Restart it | `systemctl --user restart voiceagent` |
| Follow its log | `journalctl --user -u voiceagent -f` |
| Update it | Run the installer again. It keeps your settings |
| Connect it to another server or model | `~/agent-voice-assistant/.venv/bin/voiceagent enroll console.example.com ABCD-EFGH-JKLM` with a new setup code |
| Answer all questions again | `~/agent-voice-assistant/.venv/bin/voiceagent init --force` |
| Uninstall it | `bash ~/agent-voice-assistant/uninstall.sh`. Add `--purge` to delete the settings, keys and pairing too |

Settings are in `~/.config/voiceagent/config.yaml`, and keys in `secrets.env` next to it.

> `enroll` keeps your other settings, but not the comments in `config.yaml`. The old files stay next to it, named `.before-enroll`. They
> contain the old key, so delete them once everything works.

**Is it lost or stolen?** Remove it in the console under **Devices**. Its key and certificate are on its memory card, so with certificates,
[revoke](https://github.com/winoiknow/enCadence-voice/wiki/Device-certificates#when-something-is-lost) that one too.

## More

| Page | What's in it |
|---|---|
| [docs/GUIDE.md](docs/GUIDE.md) | How it works, all settings, your own wake word, several speakers in one home, logs, commands, development |
| [The wiki](https://github.com/winoiknow/enCadence-voice/wiki) | The whole system: server, console, certificates, troubleshooting |

## License

Apache 2.0, see [LICENSE](LICENSE). © 2026 winoiknow (Eric Alborn, Anteon Group).
