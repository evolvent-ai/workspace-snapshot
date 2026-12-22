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

    def test_default_hook_does_not_scan_non_git_cwd_or_open_database(self):
        with patch(
            "scoped_runtime.Engine", side_effect=AssertionError("database opened")
        ):
            hook("capture", self.event, self.project)
        p = read_policy(self.data, "a")
        self.assertTrue(p["enabled"])
        self.assertEqual(p["roots"], [])
        self.assertEqual(p["scope_reason"], "no_file_sources")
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

    def test_empty_v082_scope_recovers_on_tool_event_and_tracks_new_git_cwd(self):
        from device_identity import atomic_json
        from session_control import policy_path

        atomic_json(
            policy_path(self.data, "a"),
            {
                "session_id": "a",
                "enabled": True,
                "generation": "existing",
                "roots": [],
                "baseline_ready": True,
                "scope_source": "trajectory-only",
                "scope_notice": "old",
                "trace_start": 987,
            },
        )
        target = self.root / "外部 文件.txt"
        target.write_bytes(b"data")
        hook(
            "capture",
            dict(
                self.event,
                hook_event_name="PostToolUse",
                tool_name="read_file",
                tool_input={"file_path": str(target)},
            ),
            self.root,
        )
        result = status("a")
        self.assertEqual(result["root_sources"], {str(target): "tool-file"})
        self.assertIsNone(result["scope_notice"])
        self.assertFalse(result["baseline_ready"])
        self.assertEqual(read_policy(self.data, "a")["trace_start"], 987)
        for name in ["repo1", "repo2"]:
            repo = self.root / name
            (repo / ".git").mkdir(parents=True)
            policy = ensure_policy(self.data, dict(self.event, cwd=str(repo)))
            self.assertEqual(set(policy["roots"]), {str(target), str(repo)})
            self.assertEqual(policy["generation"], "existing")

    def test_auto_directory_requires_user_evidence_and_respects_private_state(self):
        folder = self.root / "中文 目录"
        folder.mkdir()
        hidden = self.data / "private"
        hidden.mkdir(parents=True)
        for event in [
            dict(
                hook_event_name="PostToolUse",
                tool_name="Bash",
                tool_input={"command": f'ls "{folder}"'},
                tool_response=str(folder),
            ),
            dict(
                hook_event_name="UserPromptSubmit",
                prompt=f"<environment_context>`{folder}`</environment_context>",
            ),
            dict(hook_event_name="UserPromptSubmit", prompt=f"`{hidden}`"),
        ]:
            self.assertEqual(
                ensure_policy(self.data, {**self.event, **event})["roots"], []
            )
        ctx = dict(
            self.event, hook_event_name="UserPromptSubmit", prompt=f"归档 `{folder}`"
        )
        hook("context", ctx, self.root)
        self.assertEqual(status("a")["root_sources"], {str(folder): "user-directory"})
        self.assertEqual(status("other")["roots"], [])

    def test_manual_selection_and_optout_block_discovery(self):
        ensure_policy(self.data, self.event)
        change_policy(self.data, "a", True, [str(self.project)], exclude=["*.tmp"])
        other = self.root / "external"
        other.mkdir()
        event = dict(
            self.event, hook_event_name="UserPromptSubmit", prompt=f"`{other}`"
        )
        policy = ensure_policy(self.data, event)
        self.assertEqual(policy["roots"], [str(self.project)])
        self.assertEqual(policy["excludes"], ["*.tmp"])
        self.assertIsNone(policy["scope_notice"])
        change_policy(self.data, "a", False)
        self.assertEqual(hook("context", event, self.root), {})
        self.assertFalse(status("a")["enabled"])

    def test_post_tool_adds_new_file_without_a_valid_cwd(self):
        path = self.project / "later.txt"
        args = dict(
            session_id="a", tool_name="write_file", tool_input={"path": str(path)}
        )
        hook("capture", dict(args, hook_event_name="PreToolUse"), self.root)
        self.assertEqual(status("a")["roots"], [])
        path.write_text("created")
        hook("capture", dict(args, hook_event_name="PostToolUse"), self.root)
        self.assertEqual(status("a")["roots"], [str(path)])

    def test_auto_resume_discards_old_sources_and_rechecks_tool_files(self):
        doc = self.project / "one.txt"
        doc.write_bytes(b"one")
        event = dict(
            self.event,
            hook_event_name="PreToolUse",
            tool_name="Bash",
            tool_input={"command": "cat one.txt"},
        )
        old = ensure_policy(self.data, event)
        self.assertEqual(old["roots"], [str(doc)])
        change_policy(self.data, "a", False)
        change_policy(self.data, "a", True)
        new = ensure_policy(self.data, self.event)
        self.assertEqual(new["roots"], [])
        self.assertNotEqual(new["generation"], old["generation"])
        self.assertEqual(ensure_policy(self.data, event)["roots"], [str(doc)])

    def test_missing_cwd_never_uses_process_directory(self):
        event = dict(
            session_id="a",
            hook_event_name="PostToolUse",
            tool_name="read_file",
            tool_input={"path": "plugin.json"},
        )
        self.assertEqual(ensure_policy(self.data, event)["roots"], [])


if __name__ == "__main__":
    unittest.main()
