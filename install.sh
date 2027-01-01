#!/usr/bin/env bash
# agent-voice-assistant installer.
#   curl -fsSL https://raw.githubusercontent.com/winoiknow/encadence-smart-speaker/main/install.sh | bash
#
# Installs system deps, the package + on-device extras, the reSpeaker xvf_host
# control binary and a udev rule, runs the config wizard, builds the sendspin-cpp
# music player, and registers a systemd user service. Idempotent — re-run to update.
set -euo pipefail

REPO_URL="${VOICEAGENT_REPO:-https://github.com/winoiknow/encadence-smart-speaker.git}"
BRANCH="${VOICEAGENT_BRANCH:-main}"
INSTALL_DIR="${VOICEAGENT_DIR:-$HOME/agent-voice-assistant}"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/voiceagent"

say() { printf '\n\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m WARN:\033[0m %s\n' "$*"; }

arch="$(uname -m)"
[ "$arch" = "aarch64" ] || warn "architecture is '$arch'; the vendored xvf_host is aarch64 only."

# 1. System packages. chrony: the player's playback sync is clock-driven.
#    cmake/build-essential/portaudio19-dev: build the sendspin-cpp player.
#    libavahi-compat-libdnssd-dev + avahi-daemon: the player advertises over mDNS
#    via the Avahi compat layer, so the daemon must be installed AND running for
#    Music Assistant to discover it.
say "Installing system packages (sudo may prompt)"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
  git python3-venv python3-pip alsa-utils curl chrony \
  cmake build-essential portaudio19-dev libavahi-compat-libdnssd-dev avahi-daemon
sudo systemctl enable --now avahi-daemon 2>/dev/null || \
  warn "could not enable avahi-daemon; sendspin-cpp mDNS discovery needs it running."

# 1b. A sound service. Systems without a desktop often have none. PulseAudio, because that's what this
#     is tested with; a system that already has PulseAudio or PipeWire keeps it.
if ! command -v pulseaudio >/dev/null 2>&1 && ! command -v pipewire-pulse >/dev/null 2>&1; then
  say "Installing a sound service (PulseAudio)"
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
    pulseaudio pulseaudio-utils libasound2-plugins dbus-user-session
  systemctl --user daemon-reload || true
  systemctl --user enable --now pulseaudio.socket 2>/dev/null || true
elif ! command -v pactl >/dev/null 2>&1; then
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y pulseaudio-utils
fi

# 1c. Start at boot, without anyone logging in. A user who is logged in at the screen may use the sound
#     hardware; without a screen, that takes membership of the audio group.
ME="$(id -un)"
NEEDS_REBOOT=0
if ! id -nG "$ME" | tr ' ' '\n' | grep -qx audio; then
  say "Letting $ME use the sound hardware"
  sudo usermod -aG audio "$ME"
fi
# The user's services keep the groups from when they were first started, usually at login.
MANAGER="$(systemctl show "user@$(id -u).service" -p MainPID --value 2>/dev/null || echo 0)"
AUDIO_GID="$(getent group audio | cut -d: -f3)"
if [ "${MANAGER:-0}" != 0 ] && ! grep -qwE "^Groups:.*[[:space:]]$AUDIO_GID" "/proc/$MANAGER/status"; then
  NEEDS_REBOOT=1
fi
if [ "$(loginctl show-user "$ME" -p Linger --value 2>/dev/null)" != yes ]; then
  say "Starting $ME's services at boot"
  sudo loginctl enable-linger "$ME" ||
    warn "could not turn that on; the assistant only starts once $ME is logged in."
fi

# 2. Clone or update the repo. When updating, stop a running service first so we
#    don't swap the venv / code (and the sendspin child) out from under it.
SERVICE_UNIT="voiceagent.service"
if [ -d "$INSTALL_DIR/.git" ]; then
  if systemctl --user is-active --quiet "$SERVICE_UNIT" 2>/dev/null; then
    say "Stopping the running service for the update"
    systemctl --user stop "$SERVICE_UNIT" || true
  fi
  OLD_REV="$(git -C "$INSTALL_DIR" rev-parse --short HEAD 2>/dev/null || echo none)"
  say "Updating $INSTALL_DIR (at $OLD_REV)"
  git -C "$INSTALL_DIR" pull --ff-only --quiet || {
    warn "git pull --ff-only failed (local changes or diverged history)."
    warn "Resolve it in $INSTALL_DIR, or remove that dir and re-run for a fresh clone."
    exit 1
  }
else
  say "Cloning into $INSTALL_DIR"
  git clone --quiet --branch "$BRANCH" "$REPO_URL" "$INSTALL_DIR"
fi
cd "$INSTALL_DIR"
NEW_REV="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"

# 3. venv + package (+ on-device extras). openWakeWord is --no-deps because it
#    hard-requires tflite-runtime on Linux (no aarch64/py3.12 wheel); we use ONNX.
say "Creating virtualenv and installing the package"
python3 -m venv .venv
# shellcheck disable=SC1091
. .venv/bin/activate
pip install --quiet --upgrade pip
pip install --quiet -e ".[audio,wakeword,realtime,media]"
pip install --quiet --no-deps openwakeword

# 4. Vendor the reSpeaker xvf_host control binary (aarch64 build), at the version we tested
#    with firmware 2.0.6 and 2.0.10.
XVF_TOOLS="725f38464e73477a30aba9f5c220f1cfdc66d682"
if [ "$arch" = "aarch64" ] && [ ! -x "vendor/xvf_host/xvf_host" ]; then
  say "Fetching xvf_host (reSpeaker rpi_64bit)"
  tmp="$(mktemp -d)"
  git clone --quiet --no-checkout --filter=blob:none --sparse \
    https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY.git "$tmp"
  git -C "$tmp" sparse-checkout set host_control/rpi_64bit >/dev/null
  git -C "$tmp" -c advice.detachedHead=false checkout --quiet "$XVF_TOOLS"
  mkdir -p vendor/xvf_host
  cp -f "$tmp"/host_control/rpi_64bit/* vendor/xvf_host/
  chmod +x vendor/xvf_host/xvf_host vendor/xvf_host/xvf_i2c_dfu
  rm -rf "$tmp"
fi
XVF_HOST="$INSTALL_DIR/vendor/xvf_host/xvf_host"
[ -x "$XVF_HOST" ] || XVF_HOST="xvf_host"

# 5. udev rule so xvf_host reaches the XVF3800 without root.
if [ -f packaging/udev/99-respeaker-xvf3800.rules ]; then
  say "Installing udev rule for the XVF3800"
  sudo install -m0644 packaging/udev/99-respeaker-xvf3800.rules /etc/udev/rules.d/
  sudo udevadm control --reload-rules
  sudo udevadm trigger --attr-match=idVendor=2886 || true
fi

# 5b. Pin the XVF3800 as the PulseAudio default sink + source so the output
#     doesn't flip-flop to the HDMI/codec card on restart (module-switch-on-connect
#     otherwise grabs whichever device appears first at boot). Written to the
#     per-user default.pa; safe to skip if it isn't classic PulseAudio.
PULSE_CFG="${XDG_CONFIG_HOME:-$HOME/.config}/pulse/default.pa"
PULSE_MARKER="# voiceagent-managed"
if command -v pactl >/dev/null 2>&1 && pactl info 2>/dev/null | grep -q "Server Name: pulseaudio"; then
  XVF_SINK="$(pactl list short sinks 2>/dev/null | awk '/XVF3800/{print $2; exit}')"
  XVF_SOURCE="$(pactl list short sources 2>/dev/null | awk '!/\.monitor/ && /XVF3800/{print $2; exit}')"
  if [ -n "$XVF_SINK" ] && [ -n "$XVF_SOURCE" ]; then
    if [ -f "$PULSE_CFG" ] && ! grep -q "$PULSE_MARKER" "$PULSE_CFG"; then
      warn "$PULSE_CFG exists and isn't voiceagent-managed; not pinning the default sink."
    else
      say "Pinning the XVF3800 as the PulseAudio default sink/source"
      mkdir -p "$(dirname "$PULSE_CFG")"
      cat > "$PULSE_CFG" <<EOF
$PULSE_MARKER — regenerated by install.sh; delete to manage PulseAudio yourself.
.include /etc/pulse/default.pa
# Stop auto-switching the default away from the XVF3800 when other sinks appear.
.nofail
unload-module module-switch-on-connect
.fail
set-default-sink $XVF_SINK
set-default-source $XVF_SOURCE
EOF
      pactl set-default-sink "$XVF_SINK" 2>/dev/null || true
      pactl set-default-source "$XVF_SOURCE" 2>/dev/null || true
    fi
  else
    warn "XVF3800 sink/source not found via pactl; skipping default-sink pin."
  fi
fi

# 6. Configuration wizard (skipped if a config already exists — re-run
#    `voiceagent init --force` to redo).
if [ -f "$CONFIG_DIR/config.yaml" ] && [ -z "${VOICEAGENT_FORCE_INIT:-}" ]; then
  say "Config exists at $CONFIG_DIR/config.yaml — keeping it (skipping wizard)"
else
  say "Configuration"
  DEFAULT_MODEL="$INSTALL_DIR/models/wakeword/Belvedere.onnx"
  [ -f "$DEFAULT_MODEL" ] || DEFAULT_MODEL="alexa"
  ACK_SOUND="$INSTALL_DIR/assets/acknowledge.wav"
  [ -f "$ACK_SOUND" ] || ACK_SOUND=""
  voiceagent init \
    --config "$CONFIG_DIR/config.yaml" \
    --secrets "$CONFIG_DIR/secrets.env" \
    --xvf-host-path "$XVF_HOST" \
    --default-model "$DEFAULT_MODEL" \
    --ack-sound "$ACK_SOUND" < /dev/tty
fi

# 7. Build the sendspin-cpp player from source and install it to ~/.local/bin
#    (build deps were installed in step 1, so skip the script's apt step). After the
#    wizard: a setup code works for 10 minutes, and this can take longer than that.
say "Building the sendspin-cpp player (slow on an SBC — first build only)"
bash scripts/build-sendspin-cpp.sh --no-deps --install

# 8. systemd user service: sound belongs to a user. It starts at boot because of step 1c.
say "Installing systemd user service"
UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"
cat > "$UNIT_DIR/voiceagent.service" <<EOF
[Unit]
Description=agent-voice-assistant (headless voice assistant)
After=network-online.target pipewire.service pulseaudio.service
Wants=network-online.target

[Service]
Type=simple
# Put ~/.local/bin on PATH so the sendspin-cpp player resolves, plus the venv.
Environment=PATH=$HOME/.local/bin:$INSTALL_DIR/.venv/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$INSTALL_DIR/.venv/bin/voiceagent run --config $CONFIG_DIR/config.yaml
EnvironmentFile=-$CONFIG_DIR/secrets.env
Restart=on-failure
RestartSec=5
# The app stops gracefully on SIGTERM (interrupts an in-flight turn); bound the
# wait so a wedged turn can't hold the stop for the default 90 s.
KillMode=mixed
TimeoutStopSec=15

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable "$SERVICE_UNIT" >/dev/null 2>&1 || true
# restart (not enable --now) so an update actually replaces a running process.
systemctl --user restart "$SERVICE_UNIT" || true

cat <<EOF

$(say "Installed — agent-voice-assistant @ $NEW_REV")
  Service   : systemctl --user status voiceagent
  Logs      : journalctl --user -u voiceagent -f
  Config    : $CONFIG_DIR/config.yaml   (re-run: voiceagent init --force)
  Connect   : $INSTALL_DIR/.venv/bin/voiceagent enroll   (with a setup code from the enCadence console)
  Update    : re-run this installer (curl … | bash) — idempotent, restarts the service
  Uninstall : bash $INSTALL_DIR/uninstall.sh   (add --purge to also remove config/state)

It starts by itself when the board does, also without a screen or anyone logging in.
EOF
if [ "$NEEDS_REBOOT" = 1 ]; then
  warn "Restart the board once: $ME may use the sound hardware only after that."
fi
