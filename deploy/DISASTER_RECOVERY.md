# AquaCore Zero 2W — disaster recovery after microSD failure

This is the **new-install/recovery** procedure maintained in GitHub. The
AquaCore repository is **PUBLIC**: source code, SQL schema, systemd units,
GPIO maps and install scripts are stored here, but **NEVER** a real database,
password, API token, private age key or a disk image.

Two possible outcomes:

- **No surviving off-device backup:** install the latest software and
  create a **NEW, EMPTY** MariaDB database (new admin, default calibration,
  no water history, saved schedules or Telegram users).
- **Encrypted off-device backup available:** install latest software and
  restore MariaDB (users, schedules, calibrations, Telegram IDs, history)
  plus saved non-DB environment variables (such as Telegram bot token).
  DB password and application session secret are regenerated.

**MicroSD has failed before; Pump 2 unexpectedly ran on reboot.** NO
software change protects an active-low GPIO relay before Linux owns its pin.
Unplug/disconnect motor power to Pump 1 & 2, CO2 solenoid, UV and other
loads before the OS is booted. A hardwired normally-open, default-OFF power
interlock is required for Pump 2; PH7/header 19 can be SPI MOSI.

## A. On a new microSD — one recovery script

1. Write a compatible **Orange Pi Zero 2W Armbian Debian/Ubuntu image** to
   the new card. This step cannot be done by the GitHub installer itself.
2. Boot with ALL relay loads physically isolated; complete Armbian first boot,
   create your Linux login, connect Ethernet/WiFi, confirm SSH and apt access.
3. From SSH, download and inspect the install script:

   \`\`\`bash
   sudo apt-get update
   sudo apt-get install -y curl ca-certificates
   curl -fsSLo /tmp/aquacore-recover.sh \
     https://raw.githubusercontent.com/tomahawksmail/AquaCore_2.0/master/deploy/recover_fresh.sh
   less /tmp/aquacore-recover.sh
   \`\`\`

4. With NO database backup, install from GitHub and create new accounts:

   \`\`\`bash
   sudo bash /tmp/aquacore-recover.sh
   \`\`\`

   With the paired encrypted backup from section B instead:

   \`\`\`bash
   sudo bash /tmp/aquacore-recover.sh \
     --backup-prefix /mnt/backup/aquacore-YYYYMMDDTHHMMSSZ \
     --identity /media/usb/aquacore-backup-key.txt
   \`\`\`

   The installer asks for an explicit INSTALL confirmation and new
   administrator username/password. The backup prefix refers to
   \`PREFIX.database.sql.age\`, \`PREFIX.web.env.age\`, and \`PREFIX.sha256\`.
   The **private age identity** must be stored outside the failed microSD.

   **It refuses to overwrite** an existing \`/opt/aquacore\`,
   \`/etc/aquacore/web.env\`, or database tables. The script is for
   completely fresh systems, **not** in-place upgrades. It won't
   automatically migrate an old incompatible SQL dump. Inspect that
   backup and migrate deliberately instead.

5. The installer loads MariaDB, copies the repository and systemd units,
   installs a virtualenv/dependencies, applies fresh schema or encrypted
   backup, creates a least-privileged SQL account with a new random password,
   regenerates \`SECRET_KEY\`, creates an administrator, disables both pumps,
   and starts **web + system metrics**, and the sensor collector *only if*
   \`/dev/i2c-2\` exists.

   **The installer does NOT start relay outputs, equipment scheduler,
   Telegram remote controller, or water alarm.** Every physical pin and
   service must be validated before controlled equipment is reconnected.

6. To open the recovered private web UI from your Windows PC, start an
   **SSH tunnel** in PowerShell (change user/IP to your Linux login):

   \`\`\`powershell
   ssh -L 5001:127.0.0.1:5001 orangepi@ORANGE_PI_IP
   \`\`\`

   Then navigate to \`http://127.0.0.1:5001/login\` on your PC.
   The recovery installer binds the web app **only to localhost** so it
   cannot accidentally publish an HTTP login on your LAN/Internet. You
   may later set up private HTTPS using the existing
   \`deploy/setup_tailscale_https.sh\` instructions, after verifying the
   actual tailnet hostname and credentials. Do not enable Funnel/public
   port forwarding.

## B. Prevent losing data next time: encrypted off-device backups

The repo alone cannot reconstruct past sensor measurements, user passwords,
schedules or configuration. **Backups must exist before the SD fails.**
Do not store the plaintext SQL dump or \`web.env\` in this public repository.

AquaCore includes \`deploy/backup_offdevice.sh\` and an **opt-in** weekly
systemd timer. It encrypts both a complete MariaDB SQL dump and
\`/etc/aquacore/web.env\` using an **age recipient public key**.
Private decrypt key and backup files MUST survive the microSD.

1. On a **separate trusted PC**, generate an age key pair using the \`age\`
   utility (not on the Orange Pi SD):

   \`\`\`bash
   age-keygen -o aquacore-backup-key.txt
   age-keygen -y aquacore-backup-key.txt
   \`\`\`

   Save the full private \`aquacore-backup-key.txt\` in protected offline
   storage/password manager. The \`age1...\` public recipient printed by
   the second command is safe to configure on the Orange Pi. Losing the
   private key makes the encrypted backups unrecoverable.

2. Mount a USB SSD, an SMB/NFS network share, or other off-device storage
   **at exactly** \`/mnt/aquacore-backup\` on Orange Pi. Set up a stable
   \`/etc/fstab\` mount with UUID/credentials as appropriate; verify:

   \`\`\`bash
   findmnt /mnt/aquacore-backup
   mountpoint /mnt/aquacore-backup
   \`\`\`

   Merely creating a directory on the microSD **does not count**.
   The backup script refuses to write unless this is a separate mount.

3. Configure the backup service without committing any keys/secrets:

   \`\`\`bash
   sudo install -d -m 700 /etc/aquacore
   sudoedit /etc/aquacore/backup.env
   \`\`\`

   Set (replace PUBLIC_KEY with your real public age recipient):

   \`\`\`ini
   AQUACORE_BACKUP_DEST=/mnt/aquacore-backup
   AQUACORE_BACKUP_RECIPIENT=age1YOUR_PUBLIC_RECIPIENT_HERE
   \`\`\`

   Protect and test it:

   \`\`\`bash
   sudo chown root:root /etc/aquacore/backup.env
   sudo chmod 600 /etc/aquacore/backup.env
   sudo systemctl daemon-reload
   sudo systemctl start aquacore-backup.service
   sudo journalctl -u aquacore-backup.service -n 50 --no-pager
   ls -lh /mnt/aquacore-backup/aquacore-*
   \`\`\`

   This backup runs using root's local MariaDB socket. It performs a
   transactional snapshot (\`mariadb-dump --single-transaction\`), encrypts
   the SQL in-flight and encrypts \`web.env\` separately. It does not stop
   AquaCore or change relays, and does not retain a plaintext dump on SD.

4. **Only after verifying and successfully decrypting a sample backup
   on a trusted isolated machine**, enable the weekly Sunday 03:15 timer:

   \`\`\`bash
   sudo systemctl enable --now aquacore-backup.timer
   systemctl list-timers aquacore-backup.timer
   \`\`\`

   Check every week that files and alerts/logs are normal. If USB/network
   storage is not mounted, the backup **fails rather than silently writing
   to SD**. A sudden power loss while MariaDB is active does not guarantee
   every last unflushed measurement is preserved; the latest successful
   backup is the recovery point.

Backups created this way are 3 files sharing a timestamped prefix:

\`\`\`text
aquacore-20270101T031500Z.database.sql.age
aquacore-20270101T031500Z.web.env.age
aquacore-20270101T031500Z.sha256
\`\`\`

\`*.age\` is encrypted and authenticated. SHA256 detects accidental file
corruption during transfers. Put a second backup copy in another location.
A separate private backup repository/secure storage can be used for modest
encrypted archives, but beware GitHub's file-size limits and never put
private keys or plaintext secrets in GitHub, even if a repository is private.

## C. After software recovery: inspect before arming hardware

\`\`\`bash
sudo systemctl status aquacore.service aquacore-system.service --no-pager
sudo /opt/aquacore/deploy/check_health.sh
sudo mariadb _AquaCore_ -e "SELECT COUNT(*) AS n FROM users; SELECT COUNT(*) AS n FROM data;"
sudo grep -E '^PUMP(1|2)_ENABLED=' /etc/aquacore/web.env
sudo journalctl -u aquacore-tds.service -n 50 --no-pager
\`\`\`

The health check is read-only; deliberately disabled services may be
warnings. Review the live database's \`status\` values, all schedules and
override rows BEFORE starting \`aquacore-scheduler.service\` or
\`aquacore-relays.service\`.

- Validate 3.3 V I²C/ADS1115 A0/A1/A3, NTC wiring, pH buffers and TDS
  standard; a new empty schema has **uncalibrated** sensors.
- Check cooler fan protection independently; the relay controller normally
  owns the fan output too, so do not re-enable the relay worker without
  verified CPU cooling and power states.
- Compare actual Orange Pi Zero 2W pinmux/overlays to
  [relay mapping](RELAY_CONTROLLER.md). PH7 (pin 19) can have SPI activity,
  which may energize Pump 2 before Python starts.
- Verify physically disconnected pumps using water into a measuring cup
  and **repeated cold boots**. Hardware must default OFF on loss of GPIO.
- Set \`PUMP1_ENABLED\` and \`PUMP2_ENABLED\` only after testing; Pump 2
  still needs the *separate root-only per-worker* arming marker described in
  [Pump 2 reboot safety](PUMP2_REBOOT_SAFETY.md).
- Verify Telegram bot token/owner access and HTTPS Tailscale before
  enabling Telegram; restored SQL may contain old user IDs/roles.

After hardware and safe-state tests, start the relevant services deliberately:

\`\`\`bash
sudo systemctl enable --now aquacore-scheduler.service
# Only after disconnecting all powered loads, validating GPIO + cooler:
# sudo systemctl enable --now aquacore-relays.service
# Only after validating Telegram owner and token:
# sudo systemctl enable --now aquacore-telegram.service
# Only after validating leak sensor wiring:
# sudo systemctl enable --now aquacore-water-alarm.service
\`\`\`

Do **not** uncomment the relay line without a real physical test. If the
card dies again, recover from the next new Armbian OS image with section A.
