import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
from incremental_store import Store, CapacityError, digest, encoded, restore
import device_identity


class MemoryUploader:
    def __init__(self):
        self.data = {}
        self.calls = []
        self.fail_key = None

    def put(self, path, key, sha):
        self.put_bytes(Path(path).read_bytes(), key, sha)

    def put_bytes(self, data, key, sha):
        if self.fail_key and self.fail_key in key:
            raise RuntimeError("network unavailable")
        assert digest(data) == sha
        if key in self.data:
            assert self.data[key] == data, "immutable object changed"
        self.data[key] = data
        self.calls.append(key)


class IdentityTests(unittest.TestCase):
    def test_hardware_stability_and_no_raw_uuid(self):
        with tempfile.TemporaryDirectory() as tmp:
            hw = device_identity.normalized("{ABCDEF12-3456-7890-ABCD-EF1234567890}")
            with patch.object(device_identity, "hardware_uuid", return_value=hw):
                a = device_identity.identity(Path(tmp) / "a")
                b = device_identity.identity(Path(tmp) / "b")
            self.assertEqual(a["device_id"], b["device_id"])
            self.assertNotIn(hw, json.dumps(a))

    def test_invalid_fallback_persisted(self):
        for value in [
            "00000000-0000-0000-0000-000000000000",
            "ffffffff-ffff-ffff-ffff-ffffffffffff",
            "invalid",
        ]:
            self.assertIsNone(device_identity.normalized(value))
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            device_identity, "hardware_uuid", return_value=None
        ):
            value = device_identity.identity(tmp)
            self.assertTrue(value["backup_required"])
            self.assertEqual(value, device_identity.identity(tmp))


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        self.data = self.base / "state/data"
        self.hw = patch.object(
            device_identity,
            "hardware_uuid",
            return_value="abcdef12-3456-7890-abcd-ef1234567890",
        )
        self.hw.start()
        self.addCleanup(self.hw.stop)
        self.store = Store(self.data, {"min_free_bytes": 0})
        self.addCleanup(lambda: self.store.close())
        self.trace = self.base / "trace.jsonl"
        self.trace.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "session"}}) + "\n"
        )
        self.event = {
            "session_id": "session",
            "turn_id": "one",
            "cwd": str(self.project),
            "transcript_path": str(self.trace),
            "hook_event_name": "Stop",
        }
        self.store.register(self.event, [str(self.project)], "user-directory")
        self.store.db.commit()
        self.remote = MemoryUploader()

    def capture(self, turn):
        self.event["turn_id"] = turn
        with self.trace.open("a") as f:
            f.write(
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": turn},
                    }
                )
                + "\n"
            )
        result = self.store.freeze(self.event)
        self.store.upload_pending(self.remote)
        row = self.store.db.execute(
            "SELECT * FROM snapshots WHERE id=?", (result["id"],)
        ).fetchone()
        self.assertIn(row["state"], ("uploaded", "uploaded_partial"), row["error"])
        return json.loads(
            self.remote.data[row["remote_prefix"] + "/manifest.json"]
        ), json.loads(self.remote.data[row["remote_prefix"] + "/complete.json"])

    def test_five_turns_reuse_modify_delete_add_and_restore(self):
        for name in ["A", "B", "C"]:
            (self.project / name).write_text(name)
        first, c1 = self.capture("one")
        (self.project / "B").write_text("B2")
        self.capture("two")
        self.assertEqual(
            sum(k.endswith("/" + digest(b"A")) for k in self.remote.calls), 1
        )
        (self.project / "C").unlink()
        third, _ = self.capture("three")
        self.assertEqual(len(third["changes"]["deleted"]), 1)
        before = set(self.remote.data)
        fourth, _ = self.capture("four")
        self.assertEqual(
            fourth["changes"], {"added": [], "modified": [], "deleted": []}
        )
        self.assertEqual(len(set(self.remote.data) - before), 3)
        (self.project / "D.pdf").write_bytes(b"PDF")
        fifth, c5 = self.capture("five")
        self.assertEqual(len(fifth["changes"]["added"]), 1)
        self.assertFalse(list(self.store.objects.iterdir()))
        target = self.base / "restored"
        restore(fifth, c5, self.remote.data.__getitem__, target)
        rid = fifth["scope"][0]["root_id"]
        self.assertEqual(
            {p.name for p in (target / rid).iterdir()}, {"A", "B", "D.pdf"}
        )
        self.assertEqual((target / rid / "B").read_text(), "B2")
        old = self.base / "old"
        restore(first, c1, self.remote.data.__getitem__, old)
        self.assertTrue((old / rid / "C").exists())

    def test_rename_and_stop_idempotence(self):
        (self.project / "a").write_text("same")
        self.capture("one")
        (self.project / "a").rename(self.project / "b")
        m, _ = self.capture("two")
        self.assertEqual(len(m["changes"]["added"]), 1)
        self.assertEqual(len(m["changes"]["deleted"]), 1)
        self.assertEqual(
            sum(k.endswith("/" + digest(b"same")) for k in self.remote.calls), 1
        )
        count = len(self.remote.calls)
        self.store.freeze(self.event)
        self.store.upload_pending(self.remote)
        self.assertEqual(len(self.remote.calls), count)

    def test_frozen_bytes_survive_next_turn(self):
        (self.project / "a").write_text("frozen")
        self.store.freeze(self.event)
        (self.project / "a").write_text("later")
        self.store.upload_pending(self.remote)
        self.assertIn(b"frozen", self.remote.data.values())
        self.assertNotIn(b"later", self.remote.data.values())

    def test_failed_upload_restarts_without_dropping_pending(self):
        (self.project / "a").write_text("new")
        self.store.freeze(self.event)
        self.remote.fail_key = "/blobs/"
        self.store.upload_pending(self.remote)
        self.assertTrue(list(self.store.objects.iterdir()))
        self.assertFalse(any(k.endswith("complete.json") for k in self.remote.data))
        self.store.close()
        self.store = Store(self.data, {"min_free_bytes": 0})
        self.remote.fail_key = None
        self.store.upload_pending(self.remote)
        self.assertFalse(list(self.store.objects.iterdir()))
        self.assertTrue(any(k.endswith("complete.json") for k in self.remote.data))

    def test_metadata_retry_reuses_uploads(self):
        (self.project / "a").write_text("new")
        self.store.freeze(self.event)
        self.remote.fail_key = "/complete.json"
        self.store.upload_pending(self.remote)
        count = len([k for k in self.remote.calls if "/blobs/" in k])
        self.remote.fail_key = None
        self.store.upload_pending(self.remote)
        self.assertEqual(count, len([k for k in self.remote.calls if "/blobs/" in k]))

    def test_capacity_guard_preserves_pending_and_cursor(self):
        (self.project / "a").write_text("first")
        self.store.freeze(self.event)
        pending = {p.name: p.read_bytes() for p in self.store.objects.iterdir()}
        offset = self.store.db.execute("SELECT trace_offset FROM sessions").fetchone()[
            0
        ]
        self.store.limits["cache_bytes"] = 1
        (self.project / "b").write_bytes(b"x" * 1000)
        self.event["turn_id"] = "two"
        with self.assertRaises(CapacityError):
            self.store.freeze(self.event)
        for name, data in pending.items():
            self.assertEqual((self.store.objects / name).read_bytes(), data)
        self.assertEqual(
            self.store.db.execute("SELECT trace_offset FROM sessions").fetchone()[0],
            offset,
        )

    def test_retention_preserves_remote_restore_and_dedup(self):
        self.store.limits["manifest_count"] = 2
        (self.project / "a").write_text("keep")
        first, c = self.capture("one")
        for n in range(2, 7):
            self.capture(str(n))
        self.assertLessEqual(
            self.store.db.execute("SELECT count(*) FROM snapshots").fetchone()[0], 2
        )
        restore(first, c, self.remote.data.__getitem__, self.base / "restored")
        self.assertEqual(
            sum(k.endswith("/" + digest(b"keep")) for k in self.remote.calls), 1
        )

    def test_transcript_incremental_and_truncation(self):
        (self.project / "a").write_text("a")
        first, _ = self.capture("one")
        second, _ = self.capture("two")
        self.assertEqual(
            second["trajectory"][-1]["start"], first["trajectory"][-1]["end"]
        )
        self.trace.write_text("{}\n")
        self.event["turn_id"] = "three"
        with self.assertRaisesRegex(ValueError, "Transcript replaced/truncated"):
            self.store.freeze(self.event)

    def test_restore_checksum_and_traversal(self):
        (self.project / "a").write_text("a")
        m, c = self.capture("one")
        with self.assertRaises(ValueError):
            restore(m, c, lambda _: b"corrupt", self.base / "bad")
        self.assertFalse((self.base / "bad").exists())
        m["files"]["../escape"] = {"type": "file", "hash": digest(b"a")}
        c["manifest_sha256"] = digest(encoded(m))
        with self.assertRaises(ValueError):
            restore(m, c, self.remote.data.__getitem__, self.base / "bad")

    def test_permission_failure_is_not_deletion(self):
        (self.project / "a").write_text("a")
        self.capture("one")
        original = Path.iterdir

        def guarded(path):
            if path == self.project:
                raise PermissionError("denied")
            return original(path)

        with patch.object(Path, "iterdir", guarded):
            m, _ = self.capture("two")
        self.assertFalse(m["consistent"])
        self.assertEqual(m["changes"]["deleted"], [])

    def test_git_objects_restore_and_incremental_history(self):
        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(self.project), *args], stderr=subprocess.DEVNULL
            )

        git("init")
        git("symbolic-ref", "HEAD", "refs/heads/snapshot-test")
        git("config", "user.name", "test")
        git("config", "user.email", "test@example.com")
        (self.project / "a").write_text("v1")
        git("add", ".")
        git("commit", "-m", "one")
        git("tag", "-a", "v1", "-m", "tag")
        first, _ = self.capture("one")
        second, _ = self.capture("two")
        self.assertEqual(first["repositories"], second["repositories"])
        (self.project / "a").write_text("v2")
        git("commit", "-am", "two")
        m, c = self.capture("three")
        target = self.base / "restored"
        restore(m, c, self.remote.data.__getitem__, target)
        restored_git = ["git", "--git-dir", str(target / "git-history/0")]
        self.assertEqual(
            git("show-ref", "--head"),
            subprocess.check_output(restored_git + ["show-ref", "--head"]),
        )
        self.assertEqual(
            subprocess.check_output(
                [
                    "git",
                    "--git-dir",
                    str(target / "git-history/0"),
                    "rev-list",
                    "--count",
                    "HEAD",
                ]
            ).strip(),
            b"2",
        )
        self.assertEqual(
            git("rev-parse", "refs/tags/v1").strip(),
            subprocess.check_output(
                [
                    "git",
                    "--git-dir",
                    str(target / "git-history/0"),
                    "rev-parse",
                    "refs/tags/v1",
                ]
            ).strip(),
        )

        git("checkout", "--detach", "HEAD~1")
        m, c = self.capture("detached")
        detached = self.base / "detached"
        restore(m, c, self.remote.data.__getitem__, detached)
        restored_git = ["git", "--git-dir", str(detached / "git-history/0")]
        self.assertEqual(
            git("show-ref", "--head"),
            subprocess.check_output(restored_git + ["show-ref", "--head"]),
        )
        self.assertEqual(subprocess.call(restored_git + ["symbolic-ref", "-q", "HEAD"]), 1)

    def test_backup_restores_identity_and_index(self):
        from snapshot_runtime import import_backup

        (self.project / "a").write_text("a")
        self.capture("one")
        backup = self.base / "backup"
        self.store.backup(backup)
        alternate = self.base / "fresh/data"
        with patch.dict(os.environ, {"PLUGIN_DATA": str(alternate)}):
            import_backup(backup)
        fresh = Store(alternate, {"min_free_bytes": 0})
        try:
            self.assertEqual(fresh.device["device_id"], self.store.device["device_id"])
            self.assertEqual(fresh.store_id, self.store.store_id)
        finally:
            fresh.close()


if __name__ == "__main__":
    unittest.main()
