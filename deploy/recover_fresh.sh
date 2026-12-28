#!/usr/bin/env bash
# AquaCore 2.0 disaster recovery from a completely new Armbian installation.
# Safe default: web + system telemetry only. No live GPIO/relay/scheduler start.
# Optional encrypted database+env restore from off-device age backup.
set -Eeuo pipefail
umask 077

REPO="https://github.com/tomahawksmail/AquaCore_2.0.git"
DEST="/opt/aquacore"
DB_NAME="_AquaCore_"
DB_USER="aquacore_web"
BACKUP_PREFIX=""
IDENTITY=""
SQL_IMPORTED=0

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
info() { printf '\n==> %s\n' "$*"; }
usage() {
  cat <<'HELP'
Usage (as root on freshly installed Orange Pi Zero 2W Armbian):
  sudo bash aquacore-recover.sh
  sudo bash aquacore-recover.sh --backup-prefix /mnt/backup/aquacore-YYYYMMDDTHHMMSSZ --identity /media/usb/aquacore-backup-key.txt

Without --backup-prefix: fresh empty database, new web administrator.
With --backup-prefix: decrypt matching .database.sql.age and .web.env.age;
restore historical DB + non-DB secrets, but create NEW database credentials.
Never run on an existing AquaCore installation. Pump power must be isolated.
HELP
}
while (($#)); do
  case "$1" in
    --backup-prefix) (($# >= 2)) || die "Missing backup prefix"; BACKUP_PREFIX="$2"; shift 2;;
    --identity) (($# >= 2)) || die "Missing age key path"; IDENTITY="$2"; shift 2;;
    --help|-h) usage; exit 0;;
    *) usage; die "Unknown option: $1";;
  esac
done
[[ "$(id -u)" -eq 0 ]] || die "Run as root (sudo)."
[[ "$(uname -s)" == Linux ]] || die "Only Linux / Armbian is supported."
command -v apt-get >/dev/null || die "Apt-based Armbian/Debian/Ubuntu required."
[[ -e /dev/tty ]] || die "An interactive console is required to create an admin password."
[[ ! -e /etc/aquacore/web.env ]] || die "Existing AquaCore credentials detected; refusing to overwrite."
[[ ! -e "$DEST" ]] || die "Existing $DEST detected; refusing to overwrite production source."
if [[ -n "$BACKUP_PREFIX" ]]; then
  [[ -n "$IDENTITY" && -r "$IDENTITY" ]] || die "A readable --identity age private key is required."
  for suffix in database.sql.age web.env.age; do
    [[ -s "$BACKUP_PREFIX.$suffix" ]] || die "Missing $BACKUP_PREFIX.$suffix"
  done
  [[ -s "$BACKUP_PREFIX.sha256" ]] || die "Missing SHA256 manifest for encrypted backup."
else
  [[ -z "$IDENTITY" ]] || die "--identity requires --backup-prefix"
fi

cat <<'NOTICE'
!!! RECOVERY SAFETY !!!
Disconnect Pump 1, Pump 2, CO2, UV and other powered equipment from
relay loads. Especially do NOT power Pump 2 on PH7/pin 19 during boot.
This installer will NOT enable any live relay or scheduling service.
The current systemd service cannot hold a GPIO pin safe before Linux.
NOTICE
read -r -p "Type INSTALL to proceed on a fresh OS: " ACK < /dev/tty
[[ "$ACK" == INSTALL ]] || die "Canceled."

info "Installing bootstrap dependencies and checking clean database"
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y git ca-certificates curl openssl
if [[ -n "$BACKUP_PREFIX" ]]; then
  DEBIAN_FRONTEND=noninteractive apt-get install -y age
  (cd "$(dirname "$BACKUP_PREFIX")" &&
    sha256sum -c "$(basename "$BACKUP_PREFIX").sha256") ||
    die "Encrypted backup checksum mismatch: do not restore."
fi
# Do not replace data if even a partially populated old DB exists.
if command -v mariadb >/dev/null && mariadb -N -e \
  "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='$DB_NAME'" \
  2>/dev/null | grep -Eq '^[1-9][0-9]*$'; then
  die "Existing $DB_NAME tables found. Will not overwrite an existing installation."
fi

info "Cloning AquaCore from GitHub master"
git clone --branch master --single-branch "$REPO" "$DEST"
info "Installing app, packages, Python virtualenv and systemd units"
bash "$DEST/deploy/install_native.sh"

# No hardware service may be active or enabled after a clean install.
for unit in aquacore-relays aquacore-scheduler aquacore-telegram aquacore-water-alarm; do
  systemctl disable --now "$unit.service" 2>/dev/null || true
done
rm -f /run/aquacore/pump2-armed

tables="$(mariadb -N -e \
  "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='$DB_NAME'")"
[[ "$tables" == "0" ]] || die "Database already contains $tables tables. Manual recovery required."

info "Configuring a NEW least-privileged database account"
DB_PASSWORD="$(openssl rand -hex 24)"
SECRET_KEY="$(openssl rand -hex 32)"
# Generated credentials contain hex characters only; no SQL quote escapes needed.
mariadb <<SQL
CREATE DATABASE IF NOT EXISTS \`_AquaCore_\`
  CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS '$DB_USER'@'localhost'
  IDENTIFIED BY '$DB_PASSWORD';
ALTER USER '$DB_USER'@'localhost'
  IDENTIFIED BY '$DB_PASSWORD';
GRANT SELECT, INSERT, UPDATE, DELETE
  ON \`_AquaCore_\`.* TO '$DB_USER'@'localhost';
SQL

# Decrypt old environment into ephemeral root-only file. No SQL is ever
# decrypted onto local storage; it streams directly into MariaDB.
tmpdir="$(mktemp -d /root/aquacore-restore.XXXXXXXX)"
cleanup() { rm -rf -- "$tmpdir"; }
trap cleanup EXIT
RESTORED_ENV=""
if [[ -n "$BACKUP_PREFIX" ]]; then
  info "Decrypting trusted environment and restoring historical MariaDB"
  age -d -i "$IDENTITY" -o "$tmpdir/old-web.env" "$BACKUP_PREFIX.web.env.age" ||
    die "Could not decrypt web.env"
  RESTORED_ENV="$tmpdir/old-web.env"
  age -d -i "$IDENTITY" "$BACKUP_PREFIX.database.sql.age" | mariadb ||
    die "Database restore failed. DO NOT continue or automatically retry."
  SQL_IMPORTED=1
else
  info "Creating fresh EMPTY AquaCore database (history cannot be reconstructed)"
  mariadb < "$DEST/deploy/sql/aquacore_empty_bootstrap.sql" ||
    die "New schema import failed."
  SQL_IMPORTED=1
fi

# Fail closed if schema does not look like AquaCore. An old incompatible
# dump needs reviewed migrations, not an automatic destructive upgrade.
for table in options status users data psutil sensor_calibration fertilizer_pump2 telegram_users; do
  count="$(mariadb -N -e \
    "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='$DB_NAME' AND table_name='$table'")"
  [[ "$count" == "1" ]] || die "Missing $table after database import. Inspect backup/schema before proceeding."
done
for spec in "sensor_calibration ph686_voltage" "sensor_calibration ph401_voltage" \
            "sensor_calibration ntc_enabled" "options fertilizer_dose_ml" \
            "fertilizer_pump2 fertilizer_dose_ml" "status fertilizer_pump2_status"; do
  read -r table col <<< "$spec"
  count="$(mariadb -N -e \
    "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='$DB_NAME' AND table_name='$table' AND column_name='$col'")"
  [[ "$count" == "1" ]] || die "Old/incompatible schema: missing $table.$col. Manual migration required."
done

# Discard queued Pump 1/2 work from before SD failure; status values OFF.
# This cannot physically de-energize any relay during board boot.
mariadb "$DB_NAME" <<'SQL'
UPDATE options
SET fertilizer_manual_processed_id=GREATEST(
      fertilizer_manual_processed_id,fertilizer_manual_request_id),
    fertilizer_pulse_state='interrupted',
    fertilizer_pulse_finished_at=NOW(3)
WHERE fertilizer_pulse_state IN ('queued','running','stop_requested')
   OR fertilizer_manual_processed_id<fertilizer_manual_request_id;
UPDATE fertilizer_pump2
SET fertilizer_manual_processed_id=GREATEST(
      fertilizer_manual_processed_id,fertilizer_manual_request_id),
    fertilizer_pulse_state='interrupted',
    fertilizer_pulse_finished_at=NOW(3)
WHERE fertilizer_pulse_state IN ('queued','running','stop_requested')
   OR fertilizer_manual_processed_id<fertilizer_manual_request_id;
UPDATE status SET fertilizer_pump_status='unchecked',
                  fertilizer_pump2_status='unchecked';
SQL

info "Writing root-only /etc/aquacore/web.env; never store secrets in GitHub"
install -d -o root -g root -m 0700 /etc/aquacore
{
  printf 'DB_HOST=localhost\nDB_NAME=%s\nDB_USER=%s\nDB_PASSWORD=%s\nSECRET_KEY=%s\n' \
    "$DB_NAME" "$DB_USER" "$DB_PASSWORD" "$SECRET_KEY"
  printf 'PUMP1_ENABLED=0\nPUMP2_ENABLED=0\n'
  printf 'COOKIE_SECURE=false\nAQUACORE_BIND=127.0.0.1:5001\n'
  # Keep old TG tokens/other options, but never trust restored startup
  # modes, DB secrets, or an unrestricted web listener.
  if [[ -n "$RESTORED_ENV" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      if [[ "$line" =~ ^[A-Za-z_][A-Za-z_0-9]*= ]]; then
        key="$(cut -d= -f1 <<< "$line")"
        case "$key" in
          DB_HOST|DB_NAME|DB_USER|DB_PASSWORD|SECRET_KEY|PUMP1_ENABLED|PUMP2_ENABLED|COOKIE_SECURE|AQUACORE_BIND)
            continue;;
          *) printf '%s\n' "$line";;
        esac
      fi
    done < "$RESTORED_ENV"
  fi
} > "$tmpdir/web.env"
install -o root -g root -m 0600 "$tmpdir/web.env" /etc/aquacore/web.env

# Keep restored login private until Tailscale HTTPS/SSH tunnel is ready.
# This drop-in overrides the legacy unit's --bind 0.0.0.0:5001.
install -d -m 0755 /etc/systemd/system/aquacore.service.d
cat > /etc/systemd/system/aquacore.service.d/10-recovery-local-only.conf <<'UNIT'
[Service]
ExecStart=
ExecStart=/opt/aquacore/.venv/bin/gunicorn --config /opt/aquacore/gunicorn.conf.py --bind 127.0.0.1:5001 wsgi:app
UNIT
systemctl daemon-reload

info "Creating or resetting first web administrator"
read -r -p "Administrator username [admin]: " ADMIN_USER < /dev/tty
if [[ -z "$ADMIN_USER" ]]; then ADMIN_USER=admin; fi
[[ "$ADMIN_USER" =~ ^[A-Za-z0-9_.-]{1,50}$ ]] || die "Invalid admin username."
read -r -s -p "Administrator password (min 12 characters): " ADMIN_PASSWORD < /dev/tty
printf '\n'
[[ "$(printf '%s' "$ADMIN_PASSWORD" | wc -c)" -ge 12 ]] ||
  die "Administrator password must contain at least 12 characters."
export DB_HOST=localhost DB_NAME DB_USER DB_PASSWORD
export AQUACORE_ADMIN_USER="$ADMIN_USER" AQUACORE_ADMIN_PASSWORD="$ADMIN_PASSWORD"
(
  cd "$DEST"
  runuser -u aquacore -- "$DEST/.venv/bin/flask" --app app set-password
) || die "Could not configure web administrator."
unset ADMIN_PASSWORD AQUACORE_ADMIN_PASSWORD DB_PASSWORD SECRET_KEY

info "Enabling only non-actuating software services"
systemctl enable --now aquacore.service aquacore-system.service
# Sensor collector cannot activate relays; still requires correct hardware.
if [[ -c /dev/i2c-2 ]]; then
  systemctl enable --now aquacore-tds.service
else
  echo "NOTE: /dev/i2c-2 not detected; sensor service remains disabled until hardware verification."
fi

echo
echo "AQUACORE RECOVERY INSTALL FINISHED"
if [[ "$SQL_IMPORTED" == 1 && -n "$BACKUP_PREFIX" ]]; then
  echo "Database: restored from encrypted off-device backup (verify settings)."
else
  echo "Database: EMPTY fresh schema, no old users/history/calibration restored."
fi
echo "Code:     $DEST (master at install time)"
echo "Web:      http://127.0.0.1:5001/login (LOCAL ONLY; use SSH tunnel)"
echo "Tunnel:   ssh -L 5001:127.0.0.1:5001 orangepi@NEW_ORANGE_PI_IP"
echo "Status:   sudo systemctl status aquacore aquacore-system --no-pager"
echo "SAFETY:   Pump1/Pump2 flags=0; relays/scheduler/Telegram/water-alarm disabled."
echo "NEXT:     Read $DEST/deploy/DISASTER_RECOVERY.md and verify sensors,"
echo "          pumps, fan/cooler, GPIO boot behavior and Tailscale before"
echo "          enabling ANY physical relay controller."
