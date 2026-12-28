#!/usr/bin/env bash
# One-command, fail-closed update of an EXISTING AquaCore/Armbian installation.
# Never starts the relay worker. MariaDB data and private env are not overwritten.
set -Eeuo pipefail
umask 077

DEST=/opt/aquacore
ENV_FILE=/etc/aquacore/web.env
fail(){ printf 'ERROR: %s\n' "$*" >&2; exit 1; }
say(){ printf '\n==> %s\n' "$*"; }
[[ "$(id -u)" -eq 0 ]] || fail "Run as root: sudo bash $0"
[[ -d "$DEST/.git" && -x "$DEST/.venv/bin/python" ]] ||
  fail "Existing AquaCore Git/venv not found. Do NOT run fresh recovery here."
[[ -s "$ENV_FILE" ]] || fail "Existing $ENV_FILE not found."
[[ -t 0 ]] || fail "Run from an interactive SSH session."
command -v mariadb-dump >/dev/null || fail "mariadb-dump missing"
command -v runuser >/dev/null || fail "runuser missing"
command -v systemctl >/dev/null || fail "systemctl missing"

cat <<'SAFETY'
This updater changes EXISTING AquaCore source, Python packages and systemd
units, then starts web/metrics/scheduler. The relay worker remains
DISABLED and STOPPED. No GPIO output is intentionally energized.
Pump 1, Pump 2, CO2, UV and all powered loads must be physically
isolated during debugging; GPIO cannot guarantee OFF during boot.
The CPU cooler is part of the relay worker and may need independent cooling.
Never delete or overwrite MariaDB data or /etc/aquacore/web.env.
SAFETY
read -r -p "Confirm a verified BACKUP is stored OFF this microSD (type BACKED_UP): " ACK
[[ "$ACK" == BACKED_UP ]] || fail "Backup not confirmed; no changes made"

if [[ -n "$(runuser -u aquacore -- git -C "$DEST" status --porcelain --untracked-files=no)" ]]; then
  fail "Git checkout has local tracked edits. Back up/review them first."
fi

say "Stop and disable all hardware relay control BEFORE updating code"
systemctl stop aquacore-relays.service || fail "Cannot stop hardware relay service"
systemctl disable aquacore-relays.service 2>/dev/null || true
if systemctl is-active --quiet aquacore-relays.service; then
  fail "Relay worker is still active; no update permitted"
fi
rm -f /run/aquacore/relays-armed /run/aquacore/pump2-armed
say "Temporarily stop scheduler to avoid mismatched code during upgrade"
systemctl stop aquacore-scheduler.service 2>/dev/null || true

say "Fetch latest master (ff-only, preserve application files and DB)"
runuser -u aquacore -- git -C "$DEST" pull --ff-only origin master
say "Install matching Python dependencies into existing virtualenv"
runuser -u aquacore -- "$DEST/.venv/bin/python" -m pip install -r "$DEST/requirements.txt"
say "Compile Python source (no application services started)"
"$DEST/.venv/bin/python" -m compileall -q "$DEST/relay_controller.py" "$DEST/pump2_boot_safety.py"
say "Install systemd definitions, preserving private env and MariaDB"
for name in aquacore aquacore-telegram aquacore-scheduler aquacore-system \
            aquacore-tds aquacore-relays aquacore-water-alarm aquacore-backup; do
  install -m 0644 "$DEST/deploy/systemd/$name.service" "/etc/systemd/system/$name.service"
done
install -m 0644 "$DEST/deploy/systemd/aquacore-backup.timer" /etc/systemd/system/aquacore-backup.timer
systemctl daemon-reload

say "Read-only schema and service report"
if ! bash "$DEST/deploy/check_health.sh"; then
  printf 'Check failed; no GPIO services have been started.\n' >&2
  fail "Inspect schema/health before restarting other services."
fi

say "Start only non-GPIO services: MariaDB, web, metrics, schedule calculations"
systemctl enable --now mariadb.service
systemctl enable --now aquacore.service aquacore-system.service aquacore-scheduler.service
systemctl restart aquacore.service aquacore-system.service aquacore-scheduler.service
# Restart existing sensor and Telegram services only when they were running.
systemctl try-restart aquacore-tds.service 2>/dev/null || true
systemctl try-restart aquacore-telegram.service 2>/dev/null || true
# Never start live relay control on a production aquarium automatically.
systemctl disable --now aquacore-relays.service 2>/dev/null || true
rm -f /run/aquacore/relays-armed /run/aquacore/pump2-armed

say "Deployment complete; physical outputs are NOT re-enabled"
runuser -u aquacore -- git -C "$DEST" rev-parse --short HEAD
systemctl --no-pager --plain is-active mariadb.service aquacore.service \
  aquacore-system.service aquacore-scheduler.service || true
printf '\nRelay worker must remain stopped until boot electrical tests pass:\n'
systemctl is-active aquacore-relays.service || true
cat <<'DONE'
The relay worker, when explicitly started later with all loads isolated,
initializes claimed aquarium GPIO HIGH/OFF, self-checks MariaDB/scheduler,
and waits at least 60 seconds. Default manual arming:
  sudo install -d -o root -g root -m 700 /run/aquacore
  sudo install -o root -g root -m 600 /dev/null /run/aquacore/relays-armed
Pump 2 needs its OWN additional marker and safe hardware. For immediate
safety, disconnect motor/solenoid power; markers are NOT emergency stops.
See deploy/RELAY_CONTROLLER.md before enabling a hardware service.
DONE
