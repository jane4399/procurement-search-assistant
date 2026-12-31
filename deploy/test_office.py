"""Run: backend/.venv/bin/python -m unittest discover -s deploy -p 'test_*.py'."""
import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("office", Path(__file__).with_name("office.py"))
office = importlib.util.module_from_spec(spec)
spec.loader.exec_module(office)


class OfficeSafetyTests(unittest.TestCase):
    def test_account_image_probe_expands_lazy_routers_in_isolation(self):
        with patch.object(office, "run") as invoke:
            office.verify_account_image()
        args = invoke.call_args.args[0]
        self.assertEqual(args[:6], ["docker", "run", "--rm", "--network", "none", "--read-only"])
        self.assertIn("app.openapi()['paths']", args[-1])
        self.assertIn("/api/v1/auth/status", args[-1])

    def test_only_rfc1918_and_sanitized_hostname(self):
        for address in ("10.12.32.7", "192.168.48.2", "172.16.0.2"):
            office.validate_address(address, "procure-demo.local")
        for address in ("127.0.0.1", "0.0.0.0", "8.8.8.8", "169.254.1.1", "::1"):
            with self.assertRaises(ValueError):
                office.validate_address(address, "procure-demo.local")
        for hostname in ("example.com", "*.local", "mac.local\nBAD=1", "mac;bad.local"):
            with self.assertRaises(ValueError):
                office.validate_address("10.12.32.7", hostname)

    def test_no_activation_without_explicit_office_confirmation(self):
        with patch.object(office, "run") as invoke:
            with self.assertRaisesRegex(RuntimeError, "Confirm"):
                office.start(False)
            invoke.assert_not_called()

    def test_missing_interface_fails_before_docker_or_backup(self):
        config = {"PROCUREMENT_OFFICE_IP": "10.12.32.7", "PROCUREMENT_OFFICE_HOSTNAME": "procure-demo.local"}
        with patch.object(office, "office_config", return_value=config), patch.object(office, "run", return_value="inet 192.168.48.1 netmask 0xffffff00") as invoke, patch.object(office, "backup") as backup:
            with self.assertRaisesRegex(RuntimeError, "no longer"):
                office.start(True)
            invoke.assert_called_once_with(["/sbin/ifconfig"])
            backup.assert_not_called()

    def test_certificate_permissions_san_idempotence_and_no_listener(self):
        with tempfile.TemporaryDirectory() as directory:
            tls, env = Path(directory) / "tls", Path(directory) / "office.env"
            with patch.object(office, "TLS", tls), patch.object(office, "OFFICE_ENV", env), contextlib.redirect_stdout(io.StringIO()):
                office.prepare("10.12.32.7", "procure-demo.local")
                ca_before = (tls / "authority/ca.key").read_bytes()
                office.prepare("10.12.32.7", "procure-demo.local")
                self.assertEqual(ca_before, (tls / "authority/ca.key").read_bytes())
                self.assertEqual((tls / "authority/ca.key").stat().st_mode & 0o777, 0o600)
                self.assertEqual((tls / "server/server.key").stat().st_mode & 0o777, 0o600)
                self.assertEqual(tls.stat().st_mode & 0o777, 0o700)
                self.assertEqual(env.stat().st_mode & 0o777, 0o600)
                with self.assertRaisesRegex(RuntimeError, "changed"):
                    office.prepare("10.12.32.8", "procure-demo.local")


if __name__ == "__main__":
    unittest.main()
