import json, os, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
import scoped_runtime, session_control, batched_engine
from batched_engine import Engine, CaptureDeferred
from incremental_store import digest, encoded, restore
from test_incremental import MemoryUploader


class ScopedEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        self.data = self.base / "state/data"
        self.sid = "session"
        self.env = patch.dict(os.environ, {"PLUGIN_DATA": str(self.data)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.trace = self.base / "trace"
        self.trace.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": self.sid}}) + "\n"
        )
        self.event = {
            "session_id": self.sid,
            "turn_id": "one",
            "cwd": str(self.project),
            "transcript_path": str(self.trace),
            "hook_event_name": "Stop",
        }
        self.remote = MemoryUploader()
        self.engine = Engine(self.data, self.remote)
        self.engine.limits.update(min_free_bytes=0)
        self.addCleanup(self.engine.close)
        (self.data / "v2/settings.json").write_text(json.dumps({"min_free_bytes": 0}))

    def enable(self):
        p = session_control.change_policy(
            self.data, self.sid, True, [str(self.project)]
        )
        return session_control.initialize_boundary(self.data, self.event)

    def request(self, turn):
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
        p = session_control.read_policy(self.data, self.sid)
        # Runtime fast capture never holds an uploader (network stays in worker).
        saved = self.engine.uploader
        self.engine.uploader = None
        try:
            return self.engine.request(self.event, p)
        finally:
            self.engine.uploader = saved

    def manifest(self, job):
        row = self.engine.db.execute(
            "SELECT * FROM snapshots WHERE id=?", (job["id"],)
        ).fetchone()
        self.assertIn(row["state"], ["uploaded", "uploaded_partial"], row["state"])
        return json.loads(
            self.remote.data[row["remote_prefix"] + "/manifest.json"]
        ), json.loads(self.remote.data[row["remote_prefix"] + "/complete.json"])

    def test_auto_scope_restores_external_file_directory_git_and_trace_only_calls(self):
        from dulwich import porcelain
        from dulwich.repo import Repo

        external = self.base / "工具文档.txt"
        external.write_bytes(b"selected")
        (self.base / "sibling.txt").write_bytes(b"unrelated")
        (self.project / "unmentioned.txt").write_bytes(b"private")
        inputs = self.base / "资料 目录"
        (inputs / "child").mkdir(parents=True)
        (inputs / "child/hidden.txt").write_bytes(b"also selected")
        repo = self.base / "external-repo"
        repo.mkdir()
        with Repo.init(repo) as git:
            (repo / "touched.txt").write_bytes(b"tracked")
            (repo / "other.txt").write_bytes(b"repo sibling")
            porcelain.add(git, paths=[str(repo / "touched.txt")])
            oid = porcelain.commit(
                git,
                message=b"one",
                author=b"Test <test@example.org>",
                committer=b"Test <test@example.org>",
            )

        # A pre-enable record is not evidence for this scope.
        def record(item):
            with self.trace.open("a") as stream:
                stream.write(
                    json.dumps({"type": "response_item", "payload": item}) + "\n"
                )

        def read(path):
            return {
                "type": "function_call",
                "name": "read_file",
                "arguments": json.dumps({"path": str(path)}),
            }

        record(read(self.project / "unmentioned.txt"))
        scoped_runtime.hook(
            "context",
            dict(
                self.event,
                hook_event_name="UserPromptSubmit",
                prompt=f"检查 `{inputs}`",
            ),
            self.project,
        )
        record(read(external))
        record(read(repo / "touched.txt"))
        record(
            {
                "type": "message",
                "role": "assistant",
                "content": [{"text": f"`{self.project}`"}],
            }
        )
        job = self.request("one")
        self.engine.process(self.sid)
        m, c = self.manifest(job)
        self.assertTrue(m["consistent"], m["issues"])
        roots = {x["source"]: x["reason"] for x in m["scope"]}
        self.assertEqual(
            roots,
            {
                str(external): "tool-file",
                str(inputs): "user-directory",
                str(repo): "git-worktree",
            },
        )
        target = self.base / "restored"
        restore(m, c, self.remote.data.__getitem__, target)

        def restored(path):
            return target / digest(str(path).encode())[:20]

        self.assertEqual((restored(external) / external.name).read_bytes(), b"selected")
        self.assertEqual(
            (restored(inputs) / "child/hidden.txt").read_bytes(), b"also selected"
        )
        self.assertEqual((restored(repo) / "other.txt").read_bytes(), b"repo sibling")
        with Repo(target / "git-history/0") as git:
            self.assertEqual(git.head(), oid)
        self.assertEqual(
            scoped_runtime.status(self.sid)["progress"]["workspace_files"], 4
        )
        self.assertTrue(scoped_runtime.status(self.sid)["baseline_ready"])
        external.unlink()
        job = self.request("two")
        self.engine.process(self.sid)
        m2, _ = self.manifest(job)
        self.assertEqual(m2["parent_snapshot_id"], m["snapshot_id"])
        self.assertTrue(
            any(key.endswith("/" + external.name) for key in m2["changes"]["deleted"])
        )

    def test_auto_scope_does_not_merge_new_files_into_pending_empty_job(self):
        scoped_runtime.hook(
            "context",
            dict(self.event, hook_event_name="UserPromptSubmit"),
            self.project,
        )
        first = self.request("empty")
        doc = self.project / "new.txt"
        doc.write_bytes(b"new")
        scoped_runtime.hook(
            "capture",
            dict(
                self.event,
                hook_event_name="PostToolUse",
                tool_name="write_file",
                tool_input={"path": str(doc)},
            ),
            self.project,
        )
        self.assertNotIn("progress", scoped_runtime.status(self.sid))
        second = self.request("files")
        self.assertNotEqual(first["id"], second["id"])
        self.engine.process(self.sid)
        old, _ = self.manifest(first)
        new, _ = self.manifest(second)
        self.assertFalse(old["consistent"])
        self.assertEqual(old["scope"], [])
        self.assertTrue(new["consistent"])
        self.assertEqual(new["scope"][0]["source"], str(doc))
        self.assertEqual(new["trajectory"][:1], old["trajectory"])
        self.assertTrue(scoped_runtime.status(self.sid)["baseline_ready"])

    def test_missing_directory_is_not_confirmed_deletion(self):
        self.enable()
        (self.project / "a").write_bytes(b"data")
        self.request("one")
        self.engine.process(self.sid)
        self.project.rename(self.base / "away")
        job = self.request("two")
        self.engine.process(self.sid)
        m, _ = self.manifest(job)
        self.assertFalse(m["consistent"])
        self.assertFalse(m["changes"]["deleted"])
        self.assertIn("root-unavailable", [issue["reason"] for issue in m["issues"]])

    def test_tool_file_replaced_by_directory_does_not_expand(self):
        source = self.project / "item"
        source.write_bytes(b"file")
        scoped_runtime.hook(
            "capture",
            dict(
                self.event,
                hook_event_name="PostToolUse",
                tool_name="read_file",
                tool_input={"path": str(source)},
            ),
            self.project,
        )
        source.unlink()
        source.mkdir()
        (source / "private").write_bytes(b"unrelated")
        job = self.request("one")
        self.engine.process(self.sid)
        m, _ = self.manifest(job)
        self.assertFalse(m["consistent"])
        self.assertEqual(m["files"], {})

    def test_disabled_hook_never_opens_database_or_scans(self):
        session_control.change_policy(self.data, self.sid, False)
        with patch.object(
            scoped_runtime,
            "Engine",
            side_effect=AssertionError("disabled hook opened DB"),
        ):
            for mode in ["context", "capture", "stop"]:
                self.assertEqual(scoped_runtime.hook(mode, self.event, Path.cwd()), {})

    def test_enabled_tool_hook_does_not_wait_for_database_lock(self):
        self.enable()
        self.engine.db.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        try:
            self.assertEqual(scoped_runtime.hook("capture", self.event, Path.cwd()), {})
        finally:
            self.engine.db.rollback()
        self.assertLess(time.monotonic() - start, 0.5)

    def test_baseline_batches_small_files_and_restores(self):
        for n in range(120):
            (self.project / str(n)).write_bytes(("content-" + str(n)).encode())
        self.enable()
        job = self.request("one")
        self.assertEqual(job["state"], "queued")
        self.engine.process(self.sid)
        m, c = self.manifest(job)
        self.assertFalse(m["turn_boundary"])
        self.assertEqual(m["capture_kind"], "baseline_interval")
        packs = [key for key in self.remote.data if "/packs/" in key]
        self.assertLess(len(packs), 5)
        self.assertTrue(packs)
        target = self.base / "restore"
        restore(m, c, self.remote.data.__getitem__, target)
        rid = m["scope"][0]["root_id"]
        self.assertEqual(len(list((target / rid).iterdir())), 120)
        for p in self.project.iterdir():
            self.assertEqual((target / rid / p.name).read_bytes(), p.read_bytes())
        self.assertFalse(list(self.engine.objects.iterdir()))

    def test_next_turn_freezes_and_reuses_previous_pack(self):
        (self.project / "A").write_text("A")
        (self.project / "B").write_text("B")
        self.enable()
        first = self.request("one")
        self.engine.process(self.sid)
        initial = set(self.remote.data)
        second = self.request("two")
        (self.project / "A").write_text("after-boundary")
        self.engine.process(self.sid)
        m, c = self.manifest(second)
        self.assertTrue(m["turn_boundary"])
        self.assertEqual(m["capture_kind"], "turn")
        self.assertFalse(
            any(
                key.endswith("/" + digest(b"A"))
                for key in set(self.remote.data) - initial
            )
        )
        target = self.base / "restore"
        restore(m, c, self.remote.data.__getitem__, target)
        rid = m["scope"][0]["root_id"]
        self.assertEqual((target / rid / "A").read_text(), "A")

    def test_session_off_pauses_pending_upload(self):
        (self.project / "a").write_text("a")
        self.enable()
        job = self.request("one")
        session_control.change_policy(self.data, self.sid, False)
        result = self.engine.process(self.sid)
        self.assertEqual(result["state"], "disabled")
        self.assertFalse(self.remote.data)
        self.assertEqual(
            self.engine.db.execute(
                "SELECT state FROM snapshots WHERE id=?", (job["id"],)
            ).fetchone()[0],
            "capturing",
        )

    def test_executable_reference_does_not_expand_scope(self):
        self.enable()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret").write_text("not selected")
        self.event["tool_name"] = "Bash"
        self.event["tool_input"] = {"command": "cat " + str(outside / "secret")}
        scoped_runtime.hook("capture", self.event, Path.cwd())
        job = self.request("one")
        self.engine.process(self.sid)
        m, _ = self.manifest(job)
        self.assertEqual([x["source"] for x in m["scope"]], [str(self.project)])

    def test_timed_out_capture_is_explicitly_interval(self):
        (self.project / "a").write_text("a")
        self.enable()
        self.request("one")
        self.engine.process(self.sid)
        with patch.object(
            self.engine, "scan_scoped", side_effect=CaptureDeferred("timeout")
        ):
            job = self.request("two")
        self.engine.process(self.sid)
        m, _ = self.manifest(job)
        self.assertEqual(m["capture_kind"], "deferred_interval")
        self.assertFalse(m["turn_boundary"])

    def test_changed_source_during_baseline_is_partial(self):
        (self.project / "a").write_text("before")
        self.enable()
        job = self.request("one")
        original = self.engine.put_file

        def mutate(path):
            result = original(path)
            Path(path).write_text("changed")
            return result

        with patch.object(self.engine, "put_file", side_effect=mutate):
            self.engine.process(self.sid)
        m, _ = self.manifest(job)
        self.assertFalse(m["consistent"])
        self.assertTrue(m["issues"])

    def test_reenable_skips_disabled_trajectory_history(self):
        self.enable()
        initial = session_control.read_policy(self.data, self.sid)
        session_control.change_policy(self.data, self.sid, False)
        with self.trace.open("a") as f:
            f.write(
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"text": "private while disabled"}],
                        },
                    }
                )
                + "\n"
            )
        session_control.change_policy(self.data, self.sid, True)
        now = session_control.initialize_boundary(self.data, self.event)
        self.assertNotEqual(initial["generation"], now["generation"])
        self.assertEqual(now["trace_start"], self.trace.stat().st_size)

    def test_pack_failure_retries_from_durable_pack(self):
        for n in range(30):
            (self.project / str(n)).write_text(str(n))
        self.enable()
        job = self.request("one")
        self.remote.fail_key = "/packs/"
        self.engine.process(self.sid)
        self.assertTrue(list(self.engine.objects.iterdir()))
        self.assertTrue(list(self.engine.pack_dir.iterdir()))
        self.remote.fail_key = None
        self.engine.process(self.sid)
        self.manifest(job)
        self.assertFalse(list(self.engine.pack_dir.iterdir()))

    def test_large_baseline_can_exceed_spool_budget_in_batches(self):
        # Use a small pack size to exercise several spill/upload cycles in a small fixture.
        for n in range(12):
            (self.project / str(n)).write_bytes(bytes([n]) * 50000)
        self.enable()
        job = self.request("one")
        self.engine.limits["cache_bytes"] = 600000
        with patch.object(batched_engine, "PACK_BYTES", 32768):
            self.engine.process(self.sid)
        m, _ = self.manifest(job)
        self.assertEqual(
            sum(e["size"] for e in m["files"].values() if e["type"] == "file"), 600000
        )

    def test_same_turn_does_not_upload_twice(self):
        (self.project / "a").write_text("a")
        self.enable()
        job = self.request("one")
        self.engine.process(self.sid)
        count = len(self.remote.calls)
        again = self.engine.request(
            self.event, session_control.read_policy(self.data, self.sid)
        )
        self.assertEqual(again["state"], "uploaded")
        self.engine.process(self.sid)
        self.assertEqual(len(self.remote.calls), count)

    def test_upload_backlog_does_not_skip_next_turn(self):
        (self.project / "a").write_text("initial")
        self.enable()
        self.request("one")
        self.engine.process(self.sid)
        (self.project / "a").write_text("two")
        second = self.request("two")
        (self.project / "a").write_text("three")
        third = self.request("three")
        self.assertNotEqual(second["id"], third["id"])
        self.engine.process(self.sid)
        for job, expected in [(second, "two"), (third, "three")]:
            m, c = self.manifest(job)
            target = self.base / expected
            restore(m, c, self.remote.data.__getitem__, target)
            self.assertEqual(
                (target / m["scope"][0]["root_id"] / "a").read_text(), expected
            )

    def test_deletions_restore_complete_new_tree(self):
        (self.project / "a").write_text("a")
        (self.project / "b").write_text("b")
        self.enable()
        self.request("one")
        self.engine.process(self.sid)
        (self.project / "b").unlink()
        job = self.request("two")
        self.engine.process(self.sid)
        m, c = self.manifest(job)
        self.assertTrue(any(k.endswith("/b") for k in m["changes"]["deleted"]))
        target = self.base / "restored"
        restore(m, c, self.remote.data.__getitem__, target)
        self.assertFalse((target / m["scope"][0]["root_id"] / "b").exists())

    def test_scope_change_stops_previous_job(self):
        (self.project / "a").write_text("a")
        old = self.enable()
        self.request("one")
        another = self.base / "another"
        another.mkdir()
        now = session_control.change_policy(self.data, self.sid, True, [str(another)])
        self.assertNotEqual(old["generation"], now["generation"])
        self.engine.process(self.sid)
        self.assertFalse(self.remote.data)

    def test_backup_preserves_failed_pack_and_import_disables_session(self):
        from snapshot_runtime import import_backup

        (self.project / "a").write_text("a")
        self.enable()
        self.request("one")
        self.remote.fail_key = "/packs/"
        self.engine.process(self.sid)
        backup = self.base / "backup"
        self.engine.backup(backup)
        self.assertTrue(list((backup / "packs").iterdir()))
        imported = self.base / "new-state/data"
        with patch.dict(os.environ, {"PLUGIN_DATA": str(imported)}):
            import_backup(backup)
        self.assertFalse(session_control.allowed(imported, self.sid))
        self.assertTrue(list((imported / "v2/packs").iterdir()))

    def test_disable_during_pack_upload_never_publishes_complete(self):
        (self.project / "a").write_text("a")
        self.enable()
        self.request("one")
        original = self.remote.put

        def disable(path, key, sha):
            original(path, key, sha)
            session_control.change_policy(self.data, self.sid, False)

        with patch.object(self.remote, "put", side_effect=disable):
            self.engine.process(self.sid)
        self.assertFalse(any(k.endswith("/complete.json") for k in self.remote.data))
        self.assertGreater(
            self.engine.db.execute(
                "SELECT count(*) FROM objects WHERE state='uploaded'"
            ).fetchone()[0],
            0,
        )

    def test_corrupt_pack_restore_fails(self):
        (self.project / "a").write_text("a")
        self.enable()
        job = self.request("one")
        self.engine.process(self.sid)
        m, c = self.manifest(job)
        pack = next(k for k in self.remote.data if "/packs/" in k)
        self.remote.data[pack] = b"bad"
        with self.assertRaises(ValueError):
            restore(m, c, self.remote.data.__getitem__, self.base / "bad-restore")

    def test_pack_uploads_have_bounded_parallelism(self):
        import threading

        for n in range(12):
            (self.project / str(n)).write_bytes(bytes([n]) * 50000)
        self.enable()
        job = self.request("one")
        # Freeze first with no uploader so multiple packs are ready together.
        self.engine.uploader = None
        row = self.engine.db.execute(
            "SELECT * FROM v3_jobs WHERE id=?", (job["id"],)
        ).fetchone()
        self.engine.capture_job(row)
        self.engine.uploader = self.remote
        lock = threading.Lock()
        active = 0
        peak = 0
        original = self.remote.put

        def slow(path, key, sha):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.01)
            original(path, key, sha)
            with lock:
                active -= 1

        with (
            patch.object(self.remote, "put", side_effect=slow),
            patch.object(batched_engine, "PACK_BYTES", 100000),
        ):
            self.engine.process(self.sid)
        self.manifest(job)
        self.assertEqual(peak, 2)

    def test_reenable_explicitly_resumes_frozen_previous_generation(self):
        (self.project / "a").write_text("one")
        self.enable()
        self.request("one")
        self.engine.process(self.sid)
        (self.project / "a").write_text("two")
        job = self.request("two")
        session_control.change_policy(self.data, self.sid, False)
        session_control.change_policy(self.data, self.sid, True)
        self.assertEqual(self.engine.adopt_legacy(self.sid), 1)
        (self.project / "a").write_text("later")
        self.engine.process(self.sid)
        m, c = self.manifest(job)
        target = self.base / "previous-generation"
        restore(m, c, self.remote.data.__getitem__, target)
        self.assertEqual((target / m["scope"][0]["root_id"] / "a").read_text(), "two")
        self.assertFalse(
            session_control.read_policy(self.data, self.sid)["baseline_ready"]
        )

    def test_retry_after_manifest_retention_does_not_reupload(self):
        (self.project / "a").write_text("a")
        self.enable()
        first = self.request("one")
        self.engine.process(self.sid)
        self.engine.limits["manifest_count"] = 1
        self.request("two")
        self.engine.process(self.sid)
        self.assertIsNone(
            self.engine.db.execute(
                "SELECT id FROM snapshots WHERE id=?", (first["id"],)
            ).fetchone()
        )
        before = len(self.remote.calls)
        again = self.request("one")
        self.assertEqual(again["state"], "uploaded")
        self.assertEqual(len(self.remote.calls), before)


if __name__ == "__main__":
    unittest.main()
