import json, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
from session_control import (
    ensure_policy,
    read_policy,
    change_policy,
    initialize_boundary,
)
from scoped_runtime import hook, status


class Defaults(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.addCleanup(self.t.cleanup)
        self.root = Path(self.t.name).resolve()
        self.data = self.root / "state/data"
        self.project = self.root / "project"
        self.project.mkdir()
        self.env = patch.dict(os.environ, {"PLUGIN_DATA": str(self.data)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.event = {"session_id": "a", "cwd": str(self.project)}

    def test_default_hook_selects_cwd_without_database(self):
        with patch(
            "scoped_runtime.Engine", side_effect=AssertionError("database opened")
        ):
            hook("capture", self.event, self.project)
        p = read_policy(self.data, "a")
        self.assertTrue(p["enabled"])
        self.assertEqual(p["roots"], [str(self.project)])
        self.assertTrue(status()["default_enabled"])

    def test_git_root_and_separate_sessions(self):
        (self.project / ".git").mkdir()
        child = self.project / "child"
        child.mkdir()
        a = ensure_policy(self.data, {**self.event, "cwd": str(child)})
        b = ensure_policy(self.data, {**self.event, "session_id": "b"})
        self.assertEqual(a["roots"], [str(self.project)])
        self.assertNotEqual(a["generation"], b["generation"])

    def test_optout_persists_but_other_sessions_default_on(self):
        change_policy(self.data, "a", False)
        p = ensure_policy(self.data, self.event)
        self.assertFalse(p["enabled"])
        self.assertNotIn("generation", p)
        self.assertTrue(
            ensure_policy(self.data, {**self.event, "session_id": "b"})["enabled"]
        )

    def test_home_and_missing_cwd_are_trajectory_only(self):
        for n, cwd in enumerate([str(Path.home()), "/", None]):
            p = ensure_policy(self.data, {"session_id": str(n), "cwd": cwd})
            self.assertEqual(p["roots"], [])
            self.assertTrue(p["scope_notice"])

    @unittest.skipIf(os.name == "nt", "directory symlinks require privileges")
    def test_home_alias_is_not_a_workspace(self):
        alias = self.root / "home-alias"
        alias.symlink_to(self.project, target_is_directory=True)
        with patch.object(Path, "home", return_value=alias):
            self.assertEqual(ensure_policy(self.data, self.event)["roots"], [])
            with self.assertRaisesRegex(ValueError, "bounded project"):
                change_policy(self.data, "other", True, [str(alias)])

    def test_manual_enable_and_resume_generate_identity(self):
        a = change_policy(self.data, "a", True, [str(self.project)])
        self.assertTrue(a["generation"])
        change_policy(self.data, "a", False)
        b = change_policy(self.data, "a", True)
        self.assertNotEqual(a["generation"], b["generation"])

    def test_automatic_boundary_does_not_backfill_history(self):
        trace = self.root / "trace"
        trace.write_text("prior history\n")
        event = {**self.event, "transcript_path": str(trace)}
        ensure_policy(self.data, event)
        p = initialize_boundary(self.data, event)
        self.assertEqual(p["trace_start"], trace.stat().st_size)


if __name__ == "__main__":
    unittest.main()
