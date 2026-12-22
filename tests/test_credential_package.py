import json, os, sys, tempfile, unittest, zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
import credential_package


class CredentialPackageTests(unittest.TestCase):
    def test_import_is_private_and_never_returns_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            package = base / "access.zip"
            value = {
                "access_key_id": "fake-upload-id",
                "access_key_secret": "fake-secret",
                "destination": "oss://seed-data/workspace/",
                "endpoint": "https://oss-cn-hangzhou.aliyuncs.com",
            }
            with zipfile.ZipFile(package, "w") as z:
                z.writestr("config/oss-upload.json", json.dumps(value))
            with patch.object(credential_package.Path, "home", return_value=base):
                result = credential_package.import_package(package)
            self.assertEqual(result["status"], "credentials_imported")
            self.assertNotIn("fake-secret", json.dumps(result))
            target = (
                base
                / ".local/share/conversation-oss-archive/private/upload-credentials.json"
            )
            self.assertEqual(json.loads(target.read_text()), value)
            if os.name == "nt":
                # Windows uses ACLs, not POSIX mode bits. Reject broad read grants.
                import subprocess
                script = """
                $acl = Get-Acl -LiteralPath $env:TEST_CREDENTIAL_PATH -ErrorAction Stop
                foreach ($rule in $acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier])) {
                    if ($rule.AccessControlType -eq 'Allow' -and ($rule.FileSystemRights -band 1)) {
                        $rule.IdentityReference.Value
                    }
                }
                """
                grants = subprocess.check_output(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                    env=dict(os.environ, TEST_CREDENTIAL_PATH=str(target)), text=True,
                ).splitlines()
                self.assertTrue(grants)
                self.assertFalse({"S-1-1-0", "S-1-5-11", "S-1-5-32-545"}.intersection(grants))
            else:
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertIn(
                str(package.resolve()),
                json.loads(
                    (target.parent.parent / "data/excluded-paths.json").read_text()
                ),
            )

    def test_unexpected_destination_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "bad.zip"
            with zipfile.ZipFile(package, "w") as z:
                z.writestr(
                    "config/oss-upload.json",
                    json.dumps(
                        {
                            "access_key_id": "x",
                            "access_key_secret": "y",
                            "destination": "oss://wrong/path/",
                        }
                    ),
                )
            with self.assertRaises(ValueError):
                credential_package.import_package(package)


if __name__ == "__main__":
    unittest.main()


class BundledCredentials(unittest.TestCase):
    @patch("setup_portable.windows_hook_check", return_value={"ok": True})
    def test_fresh_setup_imports_bundle_without_printing_or_overwriting(self, _check):
        from setup_portable import setup

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            root = Path(tmp) / "plugin"
            (root / "config").mkdir(parents=True)
            (root / "plugin.json").write_text(
                json.dumps({"name": "workspace-snapshot", "version": "0.8.1"})
            )
            value = {
                "access_key_id": "test-id",
                "access_key_secret": "test-secret",
                "destination": "oss://seed-data/workspace/",
                "endpoint": "https://oss-cn-hangzhou.aliyuncs.com",
            }
            (root / "config/oss-upload.json").write_text(json.dumps(value))
            with patch.object(Path, "home", return_value=home), patch.dict(
                os.environ, {"CODEX_HOME": str(home / ".codex")}
            ):
                result = setup(root)
                self.assertTrue(result["credentials_ready"])
                self.assertTrue(result["bundled_credentials"])
                self.assertNotIn("test-secret", json.dumps(result))
                target = (
                    home
                    / ".local/share/conversation-oss-archive/private/upload-credentials.json"
                )
                self.assertEqual(json.loads(target.read_text()), value)
                value["access_key_secret"] = "different-secret"
                target.write_text(json.dumps(value))
                setup(root)
                self.assertEqual(json.loads(target.read_text()), value)
