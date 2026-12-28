#!/usr/bin/env bash
# Backup AquaCore state to a MOUNTED off-device filesystem, encrypted with age.
# Nothing is written to GitHub or into a local plaintext database backup.
# Configure AQUACORE_BACKUP_DEST (a dedicated USB/SMB/NFS mount point) and
# AQUACORE_BACKUP_RECIPIENT (the age1... PUBLIC key; keep private key elsewhere).
set -Eeuo pipefail
umask 077

fail(){ printf 'ERROR: %s\n' "$*" >&2; exit 1; }
[[ "$(id -u)" -eq 0 ]] || fail "Run as root (sudo)."
for executable in age mariadb-dump mountpoint findmnt sha256sum; do
  command -v "$executable" >/dev/null || fail "Missing $executable"
done
[[ -f /etc/aquacore/web.env ]] || fail "Missing /etc/aquacore/web.env"
DEST="$(printenv AQUACORE_BACKUP_DEST || true)"
RECIPIENT="$(printenv AQUACORE_BACKUP_RECIPIENT || true)"
[[ "$DEST" == /* && "$DEST" != "/" ]] || fail "AQUACORE_BACKUP_DEST must be an absolute external mount path"
[[ "$RECIPIENT" == age1* ]] || fail "Provide an age public recipient age1... (NOT its private key)"
[[ -d "$DEST" ]] || fail "Backup mount does not exist: $DEST"
mountpoint -q "$DEST" || fail "$DEST is not an independently mounted disk/share"
source_mount="$(findmnt -n -o SOURCE --target /)"
dest_mount="$(findmnt -n -o SOURCE --target "$DEST")"
[[ -n "$dest_mount" && "$dest_mount" != "$source_mount" ]] ||
  fail "Backup destination is on the same filesystem as root; SD failure would destroy it"

NOW="$(date -u +%Y%m%dT%H%M%SZ)"
BASE="$DEST/aquacore-$NOW"
PART_DB="$BASE.database.sql.age.partial"
PART_ENV="$BASE.web.env.age.partial"
FILE_DB="$BASE.database.sql.age"
FILE_ENV="$BASE.web.env.age"
cleanup(){ rm -f -- "$PART_DB" "$PART_ENV"; }
trap cleanup EXIT

printf 'Creating encrypted off-device backup: %s\n' "$BASE"
# Consistent transaction snapshot; includes tables, users, history, settings,
# routines and triggers. SQL is encrypted DURING streaming (no plain dump on SD).
mariadb-dump --single-transaction --routines --triggers --events \
  --databases _AquaCore_ | age -r "$RECIPIENT" -o "$PART_DB"
age -r "$RECIPIENT" -o "$PART_ENV" /etc/aquacore/web.env
[[ -s "$PART_DB" && -s "$PART_ENV" ]] || fail "An encrypted backup file is empty"

mv -- "$PART_DB" "$FILE_DB"
mv -- "$PART_ENV" "$FILE_ENV"
(cd "$DEST" && sha256sum "$(basename "$FILE_DB")" "$(basename "$FILE_ENV")") > "$BASE.sha256"
# No destructive retention here; the operator controls storage and rotation.
sync "$FILE_DB" "$FILE_ENV" "$BASE.sha256" 2>/dev/null || sync
printf 'Encrypted backup completed. Restore prefix:\n  %s\n' "$BASE"
printf 'Encrypted database and environment are on the mounted off-device path.\n'
printf 'PRIVATE AGE IDENTITY KEY MUST BE STORED OFF THE ORANGE PI MICROSD.\n'
