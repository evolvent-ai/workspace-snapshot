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

    def test_explicitly_disabled_session_is_noop(self):
        import session_control

        session_control.change_policy(self.data, "session", False)
        with patch.object(
            snapshot_runtime,
            "spawn_worker",
            side_effect=AssertionError("global worker"),
        ):
            self.assertEqual(auto.context(self.event), {})
            self.assertEqual(auto.capture_event(self.event), {})
            self.assertEqual(auto.stop(self.event), {})

    def test_selected_session_queues_baseline_without_copying(self):
        import session_control, scoped_runtime

        session_control.change_policy(self.data, "session", True, [str(self.project)])
        (self.project / "a").write_text("data")
        self.assertIn(
            "Workspace Snapshot",
            auto.context(self.event)["hookSpecificOutput"]["additionalContext"],
        )
        with patch.object(scoped_runtime, "launch_worker", return_value=42) as spawn:
            self.assertIn("systemMessage", auto.stop(self.event))
            spawn.assert_called_once()
        store = Store(self.data)
        try:
            self.assertEqual(
                store.db.execute("SELECT state FROM snapshots").fetchone()[0],
                "capturing",
            )
            self.assertFalse(list(store.objects.iterdir()))
        finally:
            store.close()

    def test_missing_transcript_does_not_drain_other_sessions(self):
        import session_control, scoped_runtime

        session_control.change_policy(self.data, "session", True, [str(self.project)])
        self.event["transcript_path"] = "/missing/session-transcript"
        with patch.object(scoped_runtime, "launch_worker") as spawn:
            self.assertIn("systemMessage", auto.stop(self.event))
            spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
