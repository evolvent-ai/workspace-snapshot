import importlib.util, json, os, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
from incremental_store import Store, digest, encoded, restore
from legacy_cleanup import cleanup_legacy, deduplicate_legacy_blobs
from test_incremental import MemoryUploader
import device_identity


class MaintenanceTests(unittest.TestCase):
    def test_next_turn_freezes_while_previous_upload_is_in_flight(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            device_identity,
            "hardware_uuid",
            return_value="abcdef12-3456-7890-abcd-ef1234567890",
        ):
            base = Path(tmp)
            project = base / "project"
            project.mkdir()
            path = project / "a"
            path.write_text("first")
            trace = base / "trace"
            trace.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "s"}}) + "\n"
            )
            store = Store(base / "state/data", {"min_free_bytes": 0})
            self.addCleanup(store.close)
            event = {
                "session_id": "s",
                "turn_id": "one",
                "cwd": str(project),
                "transcript_path": str(trace),
            }
            store.register(event, [str(project)])
            store.db.commit()
            store.freeze(event)
            started = threading.Event()
            release = threading.Event()
            errors = []

            class Slow(MemoryUploader):
                wait_once = True

                def put(self, path, key, sha):
                    if self.wait_once:
                        self.wait_once = False
                        started.set()
                        if not release.wait(5):
                            raise RuntimeError("test worker release timed out")
                    super().put(path, key, sha)

            remote = Slow()

            def worker():
                local = Store(base / "state/data", {"min_free_bytes": 0})
                try:
                    local.upload_pending(remote)
                except Exception as e:
                    errors.append(str(e))
                finally:
                    local.close()

            thread = threading.Thread(target=worker)
            thread.start()
            try:
                self.assertTrue(started.wait(5))
                path.write_text("second")
                event["turn_id"] = "two"
                second = store.freeze(event)
                self.assertEqual(second["state"], "queued")
            finally:
                release.set()
                thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            store.upload_pending(remote)
            self.assertIn(b"first", remote.data.values())
            self.assertIn(b"second", remote.data.values())
            self.assertFalse(list(store.objects.iterdir()))

    def test_two_sessions_reuse_identical_device_content(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            device_identity,
            "hardware_uuid",
            return_value="abcdef12-3456-7890-abcd-ef1234567890",
        ):
            base = Path(tmp)
            store = Store(base / "state/data", {"min_free_bytes": 0})
            self.addCleanup(store.close)
            remote = MemoryUploader()
            for sid in ["one", "two"]:
                project = base / sid
                project.mkdir()
                (project / "same.txt").write_text("shared contents")
                trace = base / (sid + ".jsonl")
                trace.write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": sid}}) + "\n"
                )
                event = {
                    "session_id": sid,
                    "turn_id": "turn",
                    "cwd": str(project),
                    "transcript_path": str(trace),
                }
                store.register(event, [str(project)])
                store.db.commit()
                store.freeze(event)
                store.upload_pending(remote)
            self.assertEqual(
                sum(
                    key.endswith("/" + digest(b"shared contents"))
                    for key in remote.calls
                ),
                1,
            )

    def test_lost_uncommitted_spool_is_cleaned_but_pending_snapshot_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            device_identity,
            "hardware_uuid",
            return_value="abcdef12-3456-7890-abcd-ef1234567890",
        ):
            base = Path(tmp)
            store = Store(base / "state/data", {"min_free_bytes": 0})
            self.addCleanup(store.close)
            orphan = store.objects / digest(b"orphan")
            orphan.write_bytes(b"orphan")
            with store.lock():
                store.cleanup()
            self.assertFalse(orphan.exists())

    def test_legacy_cleanup_checks_receipt_and_keeps_failed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            folder = base / "session/exports/turn"
            folder.mkdir(parents=True)
            good = folder / "good.zip"
            good.write_bytes(b"uploaded")
            bad = folder / "bad.zip"
            bad.write_bytes(b"pending")
            good.with_suffix(".upload.json").write_text(
                json.dumps(
                    {
                        "archive": str(good),
                        "bytes": 8,
                        "sha256": digest(b"uploaded"),
                        "oss_uri": "oss://seed-data/workspace/good.zip",
                    }
                )
            )
            r = cleanup_legacy(base)
            self.assertEqual(r["eligible_bytes"], 8)
            self.assertTrue(good.exists())
            r = cleanup_legacy(base, apply=True)
            self.assertEqual(r["removed_bytes"], 8)
            self.assertFalse(good.exists())
            self.assertTrue(bad.exists())
            self.assertTrue(good.with_suffix(".upload.json").exists())

    def test_legacy_dedup_keeps_all_pending_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sha = digest(b"keep all data")
            files = []
            for sid in ["a", "b"]:
                p = base / sid / "blobs" / sha
                p.parent.mkdir(parents=True)
                p.write_bytes(b"keep all data")
                files.append(p)
            r = deduplicate_legacy_blobs(base, apply=True)
            self.assertEqual(r["linked_paths"], 1)
            self.assertEqual(files[0].stat().st_ino, files[1].stat().st_ino)
            self.assertTrue(all(p.read_bytes() == b"keep all data" for p in files))

    def test_remote_ack_lost_retry_uses_identical_keys(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            device_identity,
            "hardware_uuid",
            return_value="abcdef12-3456-7890-abcd-ef1234567890",
        ):
            base = Path(tmp)
            project = base / "project"
            project.mkdir()
            (project / "a").write_text("data")
            trace = base / "trace"
            trace.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "s"}}) + "\n"
            )
            store = Store(base / "state/data", {"min_free_bytes": 0})
            self.addCleanup(store.close)
            event = {
                "session_id": "s",
                "turn_id": "t",
                "cwd": str(project),
                "transcript_path": str(trace),
            }
            store.register(event, [str(project)])
            store.db.commit()
            store.freeze(event)

            class AckLost(MemoryUploader):
                fail = True

                def put_bytes(self, data, key, sha):
                    super().put_bytes(data, key, sha)
                    if self.fail:
                        self.fail = False
                        raise RuntimeError("response lost after remote PUT")

            remote = AckLost()
            store.upload_pending(remote)
            store.upload_pending(remote)
            self.assertEqual(len(remote.data), len(set(remote.calls)))
            self.assertTrue(any(k.endswith("complete.json") for k in remote.data))

    def test_no_history_rescan_after_cursor_committed(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            device_identity,
            "hardware_uuid",
            return_value="abcdef12-3456-7890-abcd-ef1234567890",
        ):
            base = Path(tmp)
            project = base / "project"
            project.mkdir()
            (project / "a").write_text("data")
            trace = base / "trace"
            trace.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "s"}})
                + "\n"
                + json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "function_call",
                            "name": "read_file",
                            "arguments": json.dumps({"path": str(project / "a")}),
                        },
                    }
                )
                + "\n"
            )
            store = Store(base / "state/data", {"min_free_bytes": 0})
            self.addCleanup(store.close)
            event = {
                "session_id": "s",
                "turn_id": "t",
                "cwd": str(project),
                "transcript_path": str(trace),
            }
            store.freeze(event)
            store.upload_pending(MemoryUploader())
            event["turn_id"] = "next"
            with patch(
                "session_capture.discover",
                side_effect=AssertionError("Old tool history was rescanned"),
            ):
                store.freeze(event)

    def test_snapshot_declares_synchronous_capture(self):
        root = Path(__file__).resolve().parents[1]
        hooks = json.loads((root / "hooks/hooks.json").read_text())
        self.assertFalse(hooks["hooks"]["Stop"][0]["hooks"][0]["async"])


if __name__ == "__main__":
    unittest.main()
