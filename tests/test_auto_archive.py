import importlib.util, json, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
import auto_archive as auto
import snapshot_runtime
from incremental_store import Store


class AutomaticArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        self.data = self.base / "state/data"
        self.env = patch.dict(os.environ, {"PLUGIN_DATA": str(self.data)})
        self.env.start()
        self.addCleanup(self.env.stop)
        store = Store(self.data)
        store.close()
        (self.data / "v2/settings.json").write_text(json.dumps({"min_free_bytes": 0}))
        self.trace = self.base / "trace"
        self.trace.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "session"}}) + "\n"
        )
        self.event = {
            "session_id": "session",
            "turn_id": "turn",
            "cwd": str(self.project),
            "transcript_path": str(self.trace),
            "hook_event_name": "Stop",
        }

    def test_prompt_registers_scope_without_copying_or_uploading(self):
        (self.project / "a").write_text("data")
        self.event["prompt"] = "## Input: " + str(self.project) + "/"
        response = auto.context(self.event)
        self.assertIn("增量快照", response["hookSpecificOutput"]["additionalContext"])
        store = Store(self.data)
        try:
            self.assertEqual(
                store.db.execute("SELECT count(*) FROM roots").fetchone()[0], 1
            )
            self.assertFalse(list(store.objects.iterdir()))
        finally:
            store.close()

    def test_stop_freezes_before_worker_starts(self):
        (self.project / "a").write_text("before")
        self.event["prompt"] = "## Input: " + str(self.project) + "/"
        auto.context(self.event)

        def worker(_):
            store = Store(self.data)
            try:
                snapshot = store.db.execute("SELECT manifest FROM snapshots").fetchone()
                self.assertIsNotNone(snapshot)
                hashes = [
                    x["hash"]
                    for x in json.loads(snapshot[0])["files"].values()
                    if x.get("hash")
                ]
                self.assertIn(
                    b"before", [(store.objects / h).read_bytes() for h in hashes]
                )
            finally:
                store.close()
            return 42

        with patch.object(
            snapshot_runtime, "spawn_worker", side_effect=worker
        ) as spawn:
            self.assertEqual(auto.stop(self.event), {})
            spawn.assert_called_once()

    def test_missing_transcript_is_failure_and_still_drains_queue(self):
        self.event["transcript_path"] = None
        with patch.object(snapshot_runtime, "spawn_worker", return_value=1):
            self.assertIn("systemMessage", auto.stop(self.event))
        self.assertEqual(
            snapshot_runtime.status("session")["latest"]["state"], "capture_failed"
        )


if __name__ == "__main__":
    unittest.main()
