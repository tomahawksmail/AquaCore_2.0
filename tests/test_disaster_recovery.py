"""Source-level disaster-recovery regression checks (no root/GPIO/MariaDB)."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DisasterRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.recover = (ROOT / "deploy/recover_fresh.sh").read_text(encoding="utf-8")
        cls.backup = (ROOT / "deploy/backup_offdevice.sh").read_text(encoding="utf-8")
        cls.installer = (ROOT / "deploy/install_native.sh").read_text(encoding="utf-8")
        cls.workflow = (ROOT / ".github/workflows/quality.yml").read_text(encoding="utf-8")
        cls.docs = (ROOT / "deploy/DISASTER_RECOVERY.md").read_text(encoding="utf-8")
        cls.health = (ROOT / "deploy/check_health.sh").read_text(encoding="utf-8")

    def test_recovery_refuses_to_replace_real_installation(self):
        for term in ("/etc/aquacore/web.env", '"$DEST"', "refusing to overwrite",
                     "information_schema.tables", '[[ "$tables" == "0" ]]'):
            self.assertIn(term, self.recover)

    def test_recovery_requires_confirm_and_starts_no_relays(self):
        for term in ('[[ "$ACK" == INSTALL ]]', "PUMP1_ENABLED=0", "PUMP2_ENABLED=0",
                     "systemctl disable --now", "aquacore-relays",
                     "aquacore-scheduler", "aquacore-telegram",
                     "aquacore-water-alarm", "rm -f /run/aquacore/pump2-armed"):
            self.assertIn(term, self.recover)
        self.assertNotIn("systemctl enable --now aquacore-relays", self.recover)
        self.assertNotIn("systemctl start aquacore-relays", self.recover)
        self.assertNotIn("systemctl enable --now aquacore-scheduler", self.recover)

    def test_recovery_creates_db_and_admin_safely(self):
        for term in ("openssl rand -hex 24", "openssl rand -hex 32",
                     "mariadb", "aquacore_empty_bootstrap.sql",
                     "DB_PASSWORD", "SECRET_KEY", "set-password",
                     "runuser -u aquacore", "COOKIE_SECURE=false",
                     "--bind 127.0.0.1:5001", "aquacore-system.service"):
            self.assertIn(term, self.recover)
        self.assertNotIn("--apply", self.recover)

    def test_restore_is_encrypted_and_checksum_verified(self):
        for term in ("--backup-prefix", "--identity",
                     "database.sql.age", "web.env.age", "sha256sum -c",
                     "age -d -i", "Missing", "fertilizer_pulse_state",
                     "options", "sensor_calibration"):
            self.assertIn(term, self.recover)

    def test_backup_needs_offdevice_mount_and_encryption(self):
        for term in ("mountpoint -q", "findmnt -n -o SOURCE", "age -r",
                     "mariadb-dump --single-transaction",
                     "--databases _AquaCore_", "/etc/aquacore/web.env",
                     ".sha256", ".partial"):
            self.assertIn(term, self.backup)
        self.assertNotIn("git push", self.backup)

    def test_existing_installer_installs_all_required_units(self):
        for term in ("aquacore-water-alarm", "aquacore-backup",
                     "aquacore-relays", "aquacore-telegram",
                     "aquacore-scheduler", "mariadb-server"):
            self.assertIn(term, self.installer)
        self.assertIn("for file in deploy/*.sh; do bash -n", self.workflow)

    def test_health_uses_current_ph_fields(self):
        self.assertIn("sensor_calibration ph686_voltage", self.health)
        self.assertIn("sensor_calibration ph401_voltage", self.health)
        self.assertNotIn("sensor_calibration ph_factor", self.health)

    def test_docs_disclose_recovery_limitations(self):
        for term in ("PUBLIC", "EMPTY", "off-device", "PH7",
                     "SSH tunnel", "age-keygen", "new microSD",
                     "hardware", "Pump 2"):
            self.assertIn(term, self.docs)


if __name__ == "__main__":
    unittest.main()
