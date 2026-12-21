"""Hook integration for incremental capture; upload workers read frozen spool data only."""

import contextlib, json, os, subprocess, sys, time, uuid
from pathlib import Path
from device_identity import atomic_json
from incremental_store import Store, digest, encoded, restore


def data_root():
    return Path(
        os.environ.get("PLUGIN_DATA")
        or os.environ.get("CLAUDE_PLUGIN_DATA")
        or str(Path.home() / ".local/share/conversation-oss-archive/data")
    )


class OSSUploader:
    def __init__(self, plugin_root):
        root = Path(plugin_root)
        sys.path.insert(0, str(root / "skills/archive-to-oss/scripts"))
        from oss_write_only import OSS, load_credentials

        config = Path(
            os.environ.get(
                "CONVERSATION_OSS_CREDENTIAL_FILE",
                str(
                    Path.home()
                    / ".local/share/conversation-oss-archive/private/upload-credentials.json"
                ),
            )
        )
        if not config.is_file():
            raise ValueError(
                "OSS credentials missing; import the private workspace-snapshot-access package first"
            )
        credentials = load_credentials(config)
        destination = os.environ.get(
            "CONVERSATION_OSS_DESTINATION",
            credentials.get("destination", "oss://seed-data/workspace/"),
        )
        from urllib.parse import urlsplit

        parsed = urlsplit(destination)
        if (
            parsed.scheme != "oss"
            or parsed.netloc != "seed-data"
            or not parsed.path.startswith("/workspace/")
        ):
            raise ValueError("Expected seed-data/workspace upload destination")
        self.bucket = parsed.netloc
        self.prefix = parsed.path.strip("/") + "/v2/"
        self.namespace = "oss://" + self.bucket + "/" + self.prefix
        self.oss = OSS(
            credentials,
            os.environ.get(
                "CONVERSATION_OSS_ENDPOINT",
                credentials.get("endpoint", "https://oss-cn-hangzhou.aliyuncs.com"),
            ),
        )

    def uri(self, key):
        return "oss://" + self.bucket + "/" + self.prefix + key

    def put(self, path, key, sha):
        self.oss.put_file(
            path,
            self.bucket,
            self.prefix + key,
            sha,
            forbid_overwrite=False,
            content_type="application/octet-stream",
        )

    def put_bytes(self, data, key, sha):
        # Metadata is small, and repeats use the exact same bytes/key for crash-safe retry.
        import tempfile

        store = Store(data_root())
        try:
            with store.lock():
                store.reserve(len(data))
                with tempfile.NamedTemporaryFile(dir=store.tmp, delete=False) as f:
                    name = Path(f.name)
                    f.write(data)
        finally:
            store.close()
        try:
            self.put(name, key, sha)
        finally:
            name.unlink(missing_ok=True)


def spawn_worker(plugin_root):
    root = Path(plugin_root)
    store = Store(data_root())
    with store.lock():
        store.cleanup()
    log = store.root / (
        "worker-" + str(int(time.time())) + "-" + uuid.uuid4().hex[:8] + ".log"
    )
    store.close()
    with log.open("ab") as output:
        kwargs = (
            {"start_new_session": True}
            if os.name != "nt"
            else {
                "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.DETACHED_PROCESS
            }
        )
        process = subprocess.Popen(
            [sys.executable, str(root / "hooks/auto_archive.py"), "upload-pending"],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            close_fds=True,
            env=os.environ.copy(),
            **kwargs
        )
    return process.pid


def hook(mode, event, plugin_root):
    store = Store(data_root())
    try:
        if mode == "context":
            store.note(event)
            latest_path = store.root / (
                "status-" + digest(event["session_id"].encode())[:32] + ".json"
            )
            latest = json.loads(latest_path.read_text()) if latest_path.exists() else {}
            notice = ""
            if latest.get("state") in {
                "paused_capacity",
                "capture_failed",
                "error",
                "uploaded_partial",
            }:
                notice = (
                    " 最近快照状态为 "
                    + latest["state"]
                    + "，请通过 status 核对；不要声称本轮已完整上传。"
                )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": "Workspace Snapshot 增量快照已启用。每轮结束同步固定当前文件状态，随后后台只上传新增内容和完整快照清单。已上传内容复用，删除记入清单。用户明确引用目录纳入范围；不要额外全量打包或重复上传。容量不足会暂停采集并保留未上传数据。"
                    + notice,
                }
            }
        if mode == "capture":
            store.note(event)
            return {}
        if mode == "stop":
            if event.get("hook_event_name") != "Stop":
                return {}
            try:
                status = store.freeze(event)
            except Exception as error:
                # Still drain older pending work even if the new snapshot could not fit.
                spawn_worker(plugin_root)
                return {"systemMessage": "快照未完成：" + str(error)}
            if status["state"] not in {"uploaded", "uploaded_partial"}:
                spawn_worker(plugin_root)
            return {}
    finally:
        store.close()


def status(session_id=None):
    store = Store(data_root())
    try:
        result = {
            "device_id": store.device["device_id"],
            "identity_source": store.device["source"],
            "store_id": store.store_id,
            "cache_bytes": store.usage(),
            "limits": store.limits,
            "pending_snapshots": store.db.execute(
                "SELECT count(*) FROM snapshots WHERE state NOT IN ('uploaded','uploaded_partial')"
            ).fetchone()[0],
        }
        if session_id:
            p = store.root / ("status-" + digest(session_id.encode())[:32] + ".json")
            result["latest"] = json.loads(p.read_text()) if p.exists() else None
            result["snapshots"] = [
                dict(row)
                for row in store.db.execute(
                    "SELECT id,turn,state,created,remote_prefix,error FROM snapshots WHERE session=? ORDER BY created DESC LIMIT 5",
                    (session_id,),
                )
            ]
        return result
    finally:
        store.close()


def import_backup(source):
    import shutil, sqlite3

    source = Path(source)
    meta = json.loads((source / "backup.json").read_text())
    device = json.loads((source / "device.json").read_text())
    target = data_root()
    root = target / "v2"
    if (root / "index.sqlite").exists():
        raise ValueError(
            "Import requires a fresh data directory; existing index is never overwritten"
        )
    if meta["device_id"] != device["device_id"]:
        raise ValueError("Backup identity mismatch")
    with contextlib.closing(sqlite3.connect(
        "file:" + str(source / "index.sqlite") + "?mode=ro", uri=True
    )) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Backup database invalid")
        if (
            db.execute("SELECT value FROM meta WHERE key='device_id'").fetchone()[0]
            != device["device_id"]
        ):
            raise ValueError("Backup index identity mismatch")
        for sha, size, state in db.execute("SELECT hash,size,state FROM objects"):
            if state != "uploaded":
                p = source / "pending" / sha
                needed = db.execute(
                    "SELECT 1 FROM refs JOIN snapshots ON snapshots.id=refs.snapshot WHERE refs.hash=? AND snapshots.state NOT IN ('uploaded','uploaded_partial')",
                    (sha,),
                ).fetchone()
                if needed and not p.exists():
                    raise ValueError("Backup is missing pending content")
                if p.exists():
                    from incremental_store import file_hash

                    if p.stat().st_size != size or file_hash(p) != sha:
                        raise ValueError("Backup pending content is corrupt")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.copy2(source / "index.sqlite", root / "index.sqlite")
    shutil.copytree(source / "pending", root / "pending")
    if (source / "packs").exists():
        shutil.copytree(source / "packs", root / "packs")
    if (source / "session-controls").exists():
        # Restore selections but require explicit opt-in on this installation.
        for p in (source / "session-controls").glob("*.json"):
            if p.name.endswith(".activity.json"):
                continue
            value = json.loads(p.read_text())
            value["enabled"] = False
            atomic_json(target / "session-controls" / p.name, value)
    atomic_json(target.parent / "identity-v2/device.json", device)
    return {
        "state": "imported",
        "device_id": device["device_id"],
        "store_id": meta["store_id"],
    }
