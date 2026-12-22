"""Session-scoped, resumable baseline capture with bounded pack uploads and short transactions."""

import contextlib, ctypes, fnmatch, gzip, hashlib, json, os, shutil, sqlite3, stat, time, uuid
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from incremental_store import (
    Store,
    CapacityError,
    InconsistentFile,
    digest,
    encoded,
    file_hash,
    signature,
)
from device_identity import atomic_json
from session_control import (
    read_policy,
    allowed,
    policy_path,
    mark_ready,
    trace_sources,
    merge_trace_sources,
)

PACK_BYTES = 16 * 1024**2
SMALL_BYTES = 1024**2


class CaptureDeferred(RuntimeError):
    pass


class SessionDisabled(RuntimeError):
    pass


class Engine(Store):
    def __init__(self, base, uploader=None):
        super().__init__(base, db_timeout=0.25)
        self.db.isolation_level = None
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript("""
CREATE TABLE IF NOT EXISTS v3_jobs(id TEXT PRIMARY KEY,session TEXT,generation TEXT,event TEXT,policy TEXT,kind TEXT,state TEXT,updated REAL);
CREATE TABLE IF NOT EXISTS v3_cache(path TEXT PRIMARY KEY,signature TEXT,hash TEXT,size INTEGER,mode INTEGER);
CREATE TABLE IF NOT EXISTS v3_locations(hash TEXT PRIMARY KEY,location TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS v3_packs(id TEXT PRIMARY KEY,key TEXT,sha TEXT,size INTEGER,members TEXT,state TEXT,owner TEXT);
CREATE TABLE IF NOT EXISTS v3_cursors(session TEXT,generation TEXT,offset INTEGER,identity TEXT,chunks TEXT,PRIMARY KEY(session,generation));
CREATE TABLE IF NOT EXISTS v3_quota(id INTEGER PRIMARY KEY CHECK(id=1),bytes INTEGER NOT NULL);
INSERT OR IGNORE INTO v3_quota SELECT 1,COALESCE(SUM(size),0) FROM objects WHERE state!='uploaded';
CREATE TRIGGER IF NOT EXISTS v3_object_insert AFTER INSERT ON objects WHEN NEW.state!='uploaded' BEGIN UPDATE v3_quota SET bytes=bytes+NEW.size WHERE id=1; END;
CREATE TRIGGER IF NOT EXISTS v3_object_delete AFTER DELETE ON objects WHEN OLD.state!='uploaded' BEGIN UPDATE v3_quota SET bytes=bytes-OLD.size WHERE id=1; END;
CREATE TRIGGER IF NOT EXISTS v3_object_upload AFTER UPDATE OF state ON objects WHEN OLD.state!='uploaded' AND NEW.state='uploaded' BEGIN UPDATE v3_quota SET bytes=bytes-OLD.size WHERE id=1; END;
""")
        if "owner" not in {
            row[1] for row in self.db.execute("PRAGMA table_info(v3_packs)")
        }:
            self.db.execute("ALTER TABLE v3_packs ADD COLUMN owner TEXT")
        self.pack_dir = self.root / "packs"
        self.pack_dir.mkdir(exist_ok=True)
        exclusions = self.base / "excluded-paths.json"
        self.excluded_paths = (
            {
                str(Path(x).expanduser().resolve())
                for x in json.loads(exclusions.read_text())
            }
            if exclusions.exists()
            else set()
        )
        self.uploader = uploader
        self.current = None
        self.deadline = None
        self.count = 0
        self.captured_bytes = 0
        self.scan_started = 0
        self.batch_bytes = 0
        self.last_gate_check = 0
        self.status_dir = self.root / "live"
        self.status_dir.mkdir(exist_ok=True)

    @contextlib.contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def enabled(self):
        if self.current and not allowed(
            self.base, self.current["session"], self.current["generation"]
        ):
            raise SessionDisabled("Session disabled; capture and upload paused")

    def checkpoint(self, phase, **extra):
        if not self.current:
            return
        self.enabled()
        atomic_json(
            self.status_dir / (digest(self.current["session"].encode())[:32] + ".json"),
            {
                "session_id": self.current["session"],
                "scope_revision": json.loads(self.current["policy"]).get(
                    "scope_revision"
                ),
                "turn_id": json.loads(self.current["event"])["turn_id"],
                "snapshot_id": self.current["id"],
                "state": phase,
                "kind": self.current["kind"],
                "files_processed": self.count,
                "captured_bytes": self.captured_bytes,
                "pending_bytes": self.db.execute(
                    "SELECT bytes FROM v3_quota WHERE id=1"
                ).fetchone()[0],
                "updated_at": time.time(),
                **extra,
            },
        )

    def check_time(self):
        if time.monotonic() - self.last_gate_check > 0.1:
            self.enabled()
            self.last_gate_check = time.monotonic()
        if self.deadline and time.monotonic() > self.deadline:
            raise CaptureDeferred(
                "Turn capture exceeded short budget; queued as an interval snapshot"
            )

    def bind_namespace(self):
        if not self.uploader:
            return
        namespace = getattr(self.uploader, "namespace", "test-memory-store")
        with self.transaction():
            previous = self.db.execute(
                "SELECT value FROM meta WHERE key='upload_namespace'"
            ).fetchone()
            if previous and previous[0] != namespace:
                raise ValueError("Upload namespace differs from existing index")
            self.db.execute(
                "INSERT OR IGNORE INTO meta VALUES (?,?)",
                ("upload_namespace", namespace),
            )

    @staticmethod
    def workspace_id(sid, policy):
        if policy.get("scope_source") == "auto":
            # An added input file is a change within the same session workspace.
            return digest(
                encoded({"session": sid, "git_root": policy.get("git_root")})
            )[:32]
        roots = policy["roots"]
        return digest(
            encoded(
                {
                    "roots": roots,
                    "excludes": policy.get("excludes", []),
                    **({"session": sid} if not roots else {}),
                }
            )
        )[:32]

    def create_job(self, event, policy):
        snapshot = digest(
            (
                event["session_id"]
                + "\0"
                + policy["generation"]
                + "\0"
                + event["turn_id"]
            ).encode()
        )[:32]
        existing = self.db.execute(
            "SELECT * FROM v3_jobs WHERE id=?", (snapshot,)
        ).fetchone()
        if existing:
            return dict(existing)
        workspace = self.workspace_id(event["session_id"], policy)
        kind = "turn" if policy.get("baseline_ready") else "baseline_interval"
        with self.transaction():
            self.db.execute(
                "INSERT INTO snapshots(id,session,turn,workspace,created,state,manifest) VALUES (?,?,?,?,?,?,?)",
                (
                    snapshot,
                    event["session_id"],
                    policy["generation"] + ":" + event["turn_id"],
                    workspace,
                    time.time(),
                    "capturing",
                    "{}",
                ),
            )
            self.db.execute(
                "INSERT INTO v3_jobs VALUES (?,?,?,?,?,?,?,?)",
                (
                    snapshot,
                    event["session_id"],
                    policy["generation"],
                    encoded(event).decode(),
                    encoded(policy).decode(),
                    kind,
                    "queued",
                    time.time(),
                ),
            )
        return dict(
            self.db.execute("SELECT * FROM v3_jobs WHERE id=?", (snapshot,)).fetchone()
        )

    def attach(self, sha):
        if self.current:
            self.db.execute(
                "INSERT OR IGNORE INTO refs VALUES (?,?)", (self.current["id"], sha)
            )

    def usable(self, sha):
        row = self.db.execute("SELECT * FROM objects WHERE hash=?", (sha,)).fetchone()
        return row and (row["state"] == "uploaded" or (self.objects / sha).exists())

    def allocate(self, sha, size):
        pending = self.db.execute("SELECT bytes FROM v3_quota WHERE id=1").fetchone()[0]
        db_bytes = sum(p.stat().st_size for p in self.root.glob("index.sqlite*"))
        if (
            self.uploader
            and pending + size + db_bytes + 4 * PACK_BYTES > self.limits["cache_bytes"]
        ):
            self.flush_packs()
            self.batch_bytes = 0
        with self.transaction():
            row = self.db.execute(
                "SELECT * FROM objects WHERE hash=?", (sha,)
            ).fetchone()
            if row:
                return False
            pending = self.db.execute(
                "SELECT bytes FROM v3_quota WHERE id=1"
            ).fetchone()[0]
            db_bytes = sum(p.stat().st_size for p in self.root.glob("index.sqlite*"))
            db_bytes += self.db.execute(
                "SELECT COALESCE(SUM(size),0) FROM v3_packs WHERE state='pending'"
            ).fetchone()[0]
            if pending + size + db_bytes + 4 * PACK_BYTES > self.limits["cache_bytes"]:
                raise CapacityError(
                    "Waiting for shared spool capacity; completed capture checkpoints retained"
                )
            if (
                shutil.disk_usage(self.root).free - size - PACK_BYTES
                < self.limits["min_free_bytes"]
            ):
                raise CapacityError(
                    "Disk free-space guard; captured checkpoints retained"
                )
            self.db.execute(
                "INSERT INTO objects(hash,size,created) VALUES (?,?,?)",
                (sha, size, time.time()),
            )
            self.attach(sha)
        return True

    def hash_file(self, path):
        h = hashlib.sha256()
        with Path(path).open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                self.check_time()
                h.update(chunk)
        return h.hexdigest()

    def maybe_flush(self, force=False):
        if self.uploader and (force or self.batch_bytes >= PACK_BYTES):
            self.flush_packs()
            self.batch_bytes = 0

    def put_bytes(self, data):
        self.check_time()
        sha = digest(data)
        if self.usable(sha):
            self.attach(sha)
            return sha
        self.allocate(sha, len(data))
        temp = self.tmp / uuid.uuid4().hex
        try:
            with temp.open("xb") as f:
                os.chmod(temp, 0o600)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            temp.replace(self.objects / sha)
            self.attach(sha)
        finally:
            temp.unlink(missing_ok=True)
        self.batch_bytes += len(data)
        self.maybe_flush()
        return sha

    def put_file(self, path):
        self.check_time()
        p = Path(path)
        before = p.stat()
        sig = encoded(signature(before)).decode()
        cached = self.db.execute(
            "SELECT * FROM v3_cache WHERE path=?", (str(p),)
        ).fetchone()
        # On Windows ctime may be creation time; hash again rather than relying on it.
        if (
            os.name != "nt"
            and cached
            and cached["signature"] == sig
            and self.usable(cached["hash"])
        ):
            self.attach(cached["hash"])
            return cached["hash"], before
        sha = self.hash_file(p)
        if signature(p.stat()) != signature(before):
            raise InconsistentFile("File changed while hashing")
        if not self.usable(sha):
            self.maybe_flush()
            if self.uploader and before.st_size > max(
                PACK_BYTES, self.limits["cache_bytes"] // 2
            ):
                # Initial/deferred interval capture can stream a large file without spooling it whole.
                # The per-object lock prevents another worker publishing this key before verification.
                with self.lock("object-" + sha):
                    if not self.usable(sha):
                        self.check_time()
                        key = self.prefix + "/blobs/" + sha
                        self.uploader.put(p, key, sha)
                        if signature(p.stat()) != signature(before):
                            raise InconsistentFile(
                                "Source changed during direct streaming; not committed"
                            )
                        with self.transaction():
                            self.db.execute(
                                "INSERT OR IGNORE INTO objects(hash,size,state,remote_key,created) VALUES (?,?,'uploaded',?,?)",
                                (sha, before.st_size, key, time.time()),
                            )
                            self.db.execute(
                                "UPDATE objects SET state='uploaded',remote_key=? WHERE hash=?",
                                (key, sha),
                            )
            else:
                self.allocate(sha, before.st_size)
                temp = self.tmp / uuid.uuid4().hex
                try:
                    cloned = False
                    if sys_platform() == "darwin":
                        libc = ctypes.CDLL(None, use_errno=True)
                        cloned = (
                            libc.clonefile(os.fsencode(p), os.fsencode(temp), 1) == 0
                        )
                    if not cloned:
                        with p.open("rb") as source, temp.open("xb") as output:
                            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                                self.check_time()
                                output.write(chunk)
                            output.flush()
                            os.fsync(output.fileno())
                    os.chmod(temp, 0o600)
                    if (
                        signature(p.stat()) != signature(before)
                        or self.hash_file(temp) != sha
                    ):
                        raise InconsistentFile("File changed during staging")
                    temp.replace(self.objects / sha)
                finally:
                    temp.unlink(missing_ok=True)
            self.attach(sha)
            self.batch_bytes += before.st_size
            self.maybe_flush()
        else:
            self.attach(sha)
        self.db.execute(
            "INSERT OR REPLACE INTO v3_cache VALUES (?,?,?,?,?)",
            (str(p), sig, sha, before.st_size, stat.S_IMODE(before.st_mode)),
        )
        return sha, before

    def active_hashes(self):
        return self.db.execute(
            "SELECT objects.* FROM objects JOIN refs ON refs.hash=objects.hash WHERE refs.snapshot=? AND objects.state!='uploaded' ORDER BY objects.hash",
            (self.current["id"],),
        ).fetchall()

    def flush_packs(self):
        self.enabled()
        if not self.uploader:
            return
        self.bind_namespace()
        # Only uploader scheduling is serialized; hooks and scans use no global file lock.
        with self.lock("pack-upload"):
            self.enabled()
            # Resume durable pack tasks before creating new ones.
            for pack in self.db.execute(
                "SELECT * FROM v3_packs WHERE state='pending' AND owner=?",
                (self.current["id"],),
            ).fetchall():
                members = json.loads(pack["members"])
                if not any(
                    row["hash"] in {m["hash"] for m in members}
                    for row in self.active_hashes()
                ):
                    continue
                self.send_pack(pack, members)
            tasks = []

            def dispatch(rows):
                tasks.append(self.make_pack(rows, defer=True))
                if len(tasks) >= 2:
                    drain()

            def drain():
                if not tasks:
                    return
                failures = []
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [
                        (pack, members, pool.submit(self.upload_pack, pack))
                        for pack, members in tasks
                    ]
                    for pack, members, future in futures:
                        try:
                            self.ack_pack(pack, members, future.result())
                        except Exception as error:
                            failures.append(error)
                tasks.clear()
                if failures:
                    raise failures[0]

            batch = []
            size = 0
            for row in self.active_hashes():
                path = self.objects / row["hash"]
                if not path.is_file():
                    continue
                if row["size"] > SMALL_BYTES:
                    if batch:
                        dispatch(batch)
                        batch = []
                        size = 0
                    self.enabled()
                    key = self.prefix + "/blobs/" + row["hash"]
                    self.uploader.put(path, key, row["hash"])
                    with self.transaction():
                        self.db.execute(
                            "UPDATE objects SET state='uploaded',remote_key=? WHERE hash=?",
                            (key, row["hash"]),
                        )
                    path.unlink(missing_ok=True)
                    continue
                if batch and size + row["size"] > PACK_BYTES:
                    dispatch(batch)
                    batch = []
                    size = 0
                batch.append(row)
                size += row["size"]
            if batch:
                dispatch(batch)
            drain()

    def make_pack(self, rows, defer=False):
        self.enabled()
        members = []
        temp = self.pack_dir / (uuid.uuid4().hex + ".partial")
        h = hashlib.sha256()
        offset = 0
        try:
            with temp.open("xb") as output:
                os.chmod(temp, 0o600)
                for row in rows:
                    data = (self.objects / row["hash"]).read_bytes()
                    if digest(data) != row["hash"]:
                        raise ValueError("Pending object corrupt")
                    output.write(data)
                    h.update(data)
                    members.append(
                        {"hash": row["hash"], "offset": offset, "size": len(data)}
                    )
                    offset += len(data)
                output.flush()
                os.fsync(output.fileno())
            sha = h.hexdigest()
            key = self.prefix + "/packs/" + sha
            final = self.pack_dir / sha
            temp.replace(final)
            self.db.execute(
                "INSERT OR IGNORE INTO v3_packs(id,key,sha,size,members,state,owner) VALUES (?,?,?,?,?,?,?)",
                (
                    sha,
                    key,
                    sha,
                    offset,
                    encoded(members).decode(),
                    "pending",
                    self.current["id"],
                ),
            )
            pack = self.db.execute(
                "SELECT * FROM v3_packs WHERE id=?", (sha,)
            ).fetchone()
            if defer:
                return dict(pack), members
            self.send_pack(pack, members)
        finally:
            temp.unlink(missing_ok=True)

    def upload_pack(self, pack):
        self.enabled()
        file = self.pack_dir / pack["sha"]
        if not file.is_file() or file_hash(file) != pack["sha"]:
            raise ValueError("Pending pack missing/corrupt")
        started = time.monotonic()
        self.uploader.put(file, pack["key"], pack["sha"])
        return started

    def send_pack(self, pack, members):
        started = self.upload_pack(pack)
        self.ack_pack(pack, members, started)

    def ack_pack(self, pack, members, started):
        file = self.pack_dir / pack["sha"]
        with self.transaction():
            for item in members:
                row = self.db.execute(
                    "SELECT state FROM objects WHERE hash=?", (item["hash"],)
                ).fetchone()
                if row and row["state"] != "uploaded":
                    location = {
                        "key": pack["key"],
                        "size": item["size"],
                        "offset": item["offset"],
                        "pack_size": pack["size"],
                        "pack_sha256": pack["sha"],
                    }
                    self.db.execute(
                        "INSERT OR REPLACE INTO v3_locations VALUES (?,?)",
                        (item["hash"], encoded(location).decode()),
                    )
                    self.db.execute(
                        "UPDATE objects SET state='uploaded',remote_key=? WHERE hash=?",
                        (pack["key"], item["hash"]),
                    )
            self.db.execute(
                "UPDATE v3_packs SET state='uploaded' WHERE id=?", (pack["id"],)
            )
        for item in members:
            (self.objects / item["hash"]).unlink(missing_ok=True)
        file.unlink(missing_ok=True)
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.checkpoint(
            "uploading_batch",
            last_batch_bytes=pack["size"],
            last_batch_objects=len(members),
            bytes_per_second=round(
                pack["size"] / max(0.001, time.monotonic() - started)
            ),
        )

    def location(self, sha):
        row = self.db.execute(
            "SELECT location FROM v3_locations WHERE hash=?", (sha,)
        ).fetchone()
        if row:
            return json.loads(row[0])
        item = self.db.execute("SELECT * FROM objects WHERE hash=?", (sha,)).fetchone()
        if not item or item["state"] != "uploaded":
            raise CapacityError("Referenced content has not finished uploading")
        return {"key": item["remote_key"], "size": item["size"]}

    def excluded(self, path):
        p = Path(path)
        return (
            p == self.base.parent
            or self.base.parent in p.parents
            or (p.name == "oss-upload.json" and p.parent.name == "config")
            or str(p.resolve()) in self.excluded_paths
        )

    def filtered(self, path, source, patterns):
        relative = (
            str(path.relative_to(source)).replace("\\", "/") if path != source else "."
        )
        return any(
            fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(path.name, pattern)
            for pattern in patterns
        )

    def scan_scoped(self, policy):
        files = {}
        seen = {}
        issues = []
        roots = policy["roots"]
        roots = [p for p in roots if not any(Path(q) in Path(p).parents for q in roots)]
        for source in map(Path, roots):
            rid = digest(str(source).encode())[:20]
            single_file = policy.get("root_sources", {}).get(str(source)) == "tool-file"

            def walk(path):
                self.check_time()
                key = (
                    rid
                    + "/"
                    + (
                        str(path.relative_to(source)).replace("\\", "/")
                        if path != source
                        else (source.name if single_file else ".")
                    )
                )
                if self.excluded(path) or self.filtered(
                    path, source, policy.get("excludes", [])
                ):
                    return
                try:
                    s = path.lstat()
                    seen[str(path)] = signature(s)
                    mode = stat.S_IMODE(s.st_mode)
                    if stat.S_ISLNK(s.st_mode):
                        files[key] = {
                            "type": "symlink",
                            "target": os.readlink(path),
                            "mode": mode,
                        }
                    elif stat.S_ISDIR(s.st_mode):
                        files[key] = {"type": "directory", "mode": mode}
                        for child in sorted(path.iterdir()):
                            if child.name != ".git":
                                walk(child)
                    elif stat.S_ISREG(s.st_mode):
                        sha, before = self.put_file(path)
                        files[key] = {
                            "type": "file",
                            "hash": sha,
                            "size": before.st_size,
                            "mode": mode,
                            "mtime_ns": before.st_mtime_ns,
                        }
                        seen[str(path)] = signature(before)
                        self.count += 1
                        self.captured_bytes += before.st_size
                        if self.count % 200 == 0:
                            self.checkpoint(
                                "building_baseline"
                                if self.current["kind"] != "turn"
                                else "freezing_turn"
                            )
                    else:
                        issues.append(
                            {"path": str(path), "reason": "unsupported-special-file"}
                        )
                except FileNotFoundError:
                    issues.append(
                        {
                            "path": str(path),
                            "reason": "root-unavailable"
                            if path == source
                            else "changed-during-scan",
                        }
                    )
                except (CapacityError, CaptureDeferred, SessionDisabled):
                    raise
                except (OSError, InconsistentFile) as error:
                    issues.append({"path": str(path), "reason": type(error).__name__})

            try:
                if single_file:
                    if not source.exists():
                        continue  # A previously observed file was deleted.
                    if not source.is_file():
                        issues.append({"path": str(source), "reason": "file-replaced"})
                        continue
                if source.resolve(strict=True) != source:
                    issues.append(
                        {"path": str(source), "reason": "root-target-changed"}
                    )
                    continue
            except (OSError, RuntimeError, ValueError):
                issues.append({"path": str(source), "reason": "root-unavailable"})
                continue
            walk(source)
        for path, sig in seen.items():
            self.check_time()
            try:
                unchanged = signature(Path(path).lstat()) == sig
            except OSError:
                unchanged = False
            if not unchanged:
                issues.append(
                    {"path": path, "reason": "changed-during-capture-interval"}
                )
        return files, issues, roots

    def trajectory_new(self, event, policy):
        path = Path(event.get("transcript_path") or policy.get("trace_path") or "")
        if not path.is_file():
            raise ValueError("Current session transcript unavailable")
        info = path.stat()
        identity = str((info.st_dev, info.st_ino))
        cursor = self.db.execute(
            "SELECT * FROM v3_cursors WHERE session=? AND generation=?",
            (event["session_id"], policy["generation"]),
        ).fetchone()
        start = cursor["offset"] if cursor else policy.get("trace_start")
        if start is None:
            raise ValueError("Session enable boundary was not recorded")
        if start > info.st_size or (cursor and cursor["identity"] != identity):
            raise ValueError("Transcript truncated/replaced")
        chunks = json.loads(cursor["chunks"]) if cursor else []
        offset = start
        limit = min(event.get("trace_limit", info.st_size), info.st_size)
        cwd = event.get("cwd")
        observed, gaps = {}, set()
        with path.open("rb") as f:
            first = json.loads(f.readline())
            p = first.get("payload", {})
            if (p.get("session_id") or p.get("id")) != event["session_id"]:
                raise ValueError("Session identity mismatch")
            f.seek(max(0, start - 1))
            if start and f.read(1) != b"\n":
                f.readline()
                start = f.tell()
                if not cursor:
                    policy["trace_start"] = start
            else:
                f.seek(start)
            raw = bytearray()
            chunk_start = start
            while f.tell() < limit:
                line = f.readline()
                if not line.endswith(b"\n") or f.tell() > limit:
                    break
                if policy.get("scope_source") == "auto" and offset >= (
                    policy.get("discovery_start") or 0
                ):
                    self.check_time()
                    cwd, sources, warnings = trace_sources(self.base, cwd, line)
                    observed.update(sources)
                    gaps.update(warnings)
                raw.extend(line)
                offset = f.tell()
                if len(raw) >= 1024**2:
                    chunks.append(
                        {
                            "hash": self.put_bytes(gzip.compress(raw, mtime=0)),
                            "start": chunk_start,
                            "end": offset,
                        }
                    )
                    raw.clear()
                    chunk_start = offset
            if raw:
                chunks.append(
                    {
                        "hash": self.put_bytes(gzip.compress(raw, mtime=0)),
                        "start": chunk_start,
                        "end": offset,
                    }
                )
        merge_trace_sources(self.base, policy, observed, gaps)
        return {
            "offset": offset,
            "identity": identity,
            "chunks": chunks,
            "origin": chunks[0]["start"] if chunks else offset,
        }

    def capture_job(self, job, fast=False):
        self.current = dict(job)
        event = json.loads(job["event"])
        policy = json.loads(job["policy"])
        self.enabled()
        self.count = 0
        self.captured_bytes = 0
        self.scan_started = time.time()
        self.deadline = time.monotonic() + 5 if fast else None
        self.checkpoint("freezing_turn" if fast else "building_baseline")
        if self.uploader:
            self.flush_packs()
        trajectory = self.trajectory_new(event, policy)
        if policy.get("scope_source") == "auto":
            self.current["policy"] = encoded(policy).decode()
        files, issues, roots = self.scan_scoped(policy)
        self.check_time()
        if not roots:
            issues.append({"reason": "no-workspace-roots-selected"})
        unavailable = {i.get("path") for i in issues}
        repo_roots = [
            path
            for path in roots
            if path not in unavailable
            and (
                policy.get("scope_source") != "auto"
                or path == policy.get("git_root")
                or policy.get("root_sources", {}).get(path) == "git-worktree"
            )
        ]
        repos, git_issues = self.git_history(repo_roots)
        issues.extend(git_issues)
        # git_history may take time even with unchanged files. A timed-out foreground job is never called an instant snapshot.
        self.check_time()
        previous = self.db.execute(
            "SELECT id,manifest FROM snapshots WHERE workspace=(SELECT workspace FROM snapshots WHERE id=?) AND state IN ('uploaded','uploaded_partial','queued') ORDER BY created DESC LIMIT 1",
            (job["id"],),
        ).fetchone()
        old = json.loads(previous["manifest"]).get("files", {}) if previous else {}
        if issues:
            # Failure to enumerate must not silently turn old paths into confirmed deletions.
            for key, item in old.items():
                if key not in files:
                    files[key] = {**item, "unconfirmed": True}
        snapshot = self.db.execute(
            "SELECT workspace FROM snapshots WHERE id=?", (job["id"],)
        ).fetchone()
        manifest = {
            "format": 3,
            "device_id": self.device["device_id"],
            "store_id": self.store_id,
            "workspace_id": snapshot[0],
            "snapshot_id": job["id"],
            "session_id": job["session"],
            "generation": job["generation"],
            "turn_id": event["turn_id"],
            "capture_kind": self.current["kind"],
            "requested_at": event.get("requested_at"),
            "capture_started_at": self.scan_started,
            "captured_at": time.time(),
            "turn_boundary": bool(fast),
            "consistency_model": (
                "validated_turn_scan"
                if fast
                else "validated_interval_not_turn_boundary"
            ),
            "scope": [
                {
                    "root_id": digest(p.encode())[:20],
                    "source": p,
                    "reason": policy.get("root_sources", {}).get(
                        p,
                        "git-worktree"
                        if p == policy.get("git_root")
                        else "selected-session-root",
                    ),
                }
                for p in roots
            ],
            "scope_excludes": policy.get("excludes", []),
            "coverage_gaps": policy.get("coverage_gaps", []),
            "files": files,
            "repositories": repos,
            "trajectory": trajectory["chunks"],
            "trajectory_origin": trajectory["origin"],
            "changes": {
                "added": sorted(set(files) - set(old)),
                "modified": sorted(
                    k for k in set(files) & set(old) if files[k] != old[k]
                ),
                "deleted": sorted(set(old) - set(files)),
            },
            "parent_snapshot_id": previous["id"] if previous else None,
            "stop_event": event,
            "issues": issues,
            "consistent": not issues,
        }
        hashes = {v["hash"] for v in files.values() if v.get("hash")}
        hashes.update(c["hash"] for c in trajectory["chunks"])
        for repo in repos:
            hashes.update(repo["objects"].values())
        with self.transaction():
            previous_refs = {
                r[0]
                for r in self.db.execute(
                    "SELECT hash FROM refs WHERE snapshot=?", (job["id"],)
                )
            }
            self.db.executemany(
                "DELETE FROM refs WHERE snapshot=? AND hash=?",
                [(job["id"], h) for h in previous_refs - hashes],
            )
            self.db.executemany(
                "INSERT OR IGNORE INTO refs VALUES (?,?)",
                [(job["id"], h) for h in hashes],
            )
            self.db.execute(
                "UPDATE snapshots SET manifest=?,state='queued' WHERE id=?",
                (encoded(manifest).decode(), job["id"]),
            )
            self.db.execute(
                "UPDATE v3_jobs SET state='frozen',updated=?,policy=? WHERE id=?",
                (time.time(), self.current["policy"], job["id"]),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO v3_cursors VALUES (?,?,?,?,?)",
                (
                    job["session"],
                    job["generation"],
                    trajectory["offset"],
                    trajectory["identity"],
                    encoded(trajectory["chunks"]).decode(),
                ),
            )
        self.deadline = None
        self.checkpoint("frozen", files_total=self.count)
        return manifest

    def publish_job(self, job):
        self.current = dict(job)
        self.enabled()
        self.deadline = None
        self.flush_packs()
        snapshot = self.db.execute(
            "SELECT * FROM snapshots WHERE id=?", (job["id"],)
        ).fetchone()
        manifest = json.loads(snapshot["manifest"])
        hashes = [
            r[0]
            for r in self.db.execute(
                "SELECT hash FROM refs WHERE snapshot=?", (job["id"],)
            )
        ]
        manifest["objects"] = {sha: self.location(sha) for sha in hashes}
        prefix = (
            self.prefix
            + "/workspaces/"
            + snapshot["workspace"]
            + "/snapshots/"
            + job["id"]
        )
        payload = encoded(manifest)
        sha = digest(payload)
        self.enabled()
        self.uploader.put_bytes(payload, prefix + "/manifest.json", sha)
        completion = {
            "format": 3,
            "snapshot_id": job["id"],
            "session_id": job["session"],
            "turn_id": manifest["turn_id"],
            "manifest_key": prefix + "/manifest.json",
            "manifest_sha256": sha,
            "consistent": manifest["consistent"],
            "capture_kind": manifest["capture_kind"],
            "turn_boundary": manifest["turn_boundary"],
        }
        self.enabled()
        self.uploader.put_bytes(
            encoded(completion), prefix + "/complete.json", digest(encoded(completion))
        )
        state = "uploaded" if manifest["consistent"] else "uploaded_partial"
        with self.transaction():
            self.db.execute(
                "INSERT OR REPLACE INTO completed_turns VALUES (?,?,?,?)",
                (
                    job["session"],
                    job["generation"] + ":" + manifest["turn_id"],
                    job["id"],
                    encoded(completion).decode(),
                ),
            )
            self.db.execute(
                "UPDATE snapshots SET state=?,manifest_hash=?,remote_prefix=?,manifest=? WHERE id=?",
                (state, sha, prefix, encoded(manifest).decode(), job["id"]),
            )
            self.db.execute(
                "UPDATE v3_jobs SET state=?,updated=? WHERE id=?",
                (state, time.time(), job["id"]),
            )
        if manifest["consistent"] and job["kind"] != "legacy_frozen":
            mark_ready(self.base, job)
        self.checkpoint(
            state,
            consistent=manifest["consistent"],
            workspace_files=sum(
                item["type"] == "file" and not item.get("unconfirmed", False)
                for item in manifest["files"].values()
            ),
            capture_kind=manifest["capture_kind"],
            turn_boundary=manifest["turn_boundary"],
            complete_key=prefix + "/complete.json",
            oss_uri=getattr(self.uploader, "uri", lambda k: k)(
                prefix + "/complete.json"
            ),
        )
        return completion

    def adopt_legacy(self, sid):
        policy = read_policy(self.base, sid)
        if not policy.get("enabled"):
            raise ValueError(
                "Enable this session before explicitly resuming its legacy queue"
            )
        adopted = 0
        # Re-enabling starts a new trajectory generation. Explicit retry may also
        # resume an older generation's already frozen snapshot without rescanning it.
        for row in self.db.execute(
            "SELECT v3_jobs.id FROM v3_jobs JOIN snapshots ON snapshots.id=v3_jobs.id WHERE v3_jobs.session=? AND generation!=? AND snapshots.state='queued'",
            (sid, policy["generation"]),
        ).fetchall():
            self.db.execute(
                "UPDATE v3_jobs SET generation=?,kind='legacy_frozen',state='frozen',updated=? WHERE id=?",
                (policy["generation"], time.time(), row["id"]),
            )
            adopted += 1
        for row in self.db.execute(
            "SELECT * FROM snapshots WHERE session=? AND state NOT IN ('uploaded','uploaded_partial') AND id NOT IN (SELECT id FROM v3_jobs)",
            (sid,),
        ).fetchall():
            manifest = json.loads(row["manifest"])
            if not manifest.get("files") or not manifest.get("snapshot_id"):
                continue
            manifest.setdefault("capture_kind", "legacy_frozen")
            manifest.setdefault("turn_boundary", True)
            manifest["format"] = 3
            event = {"session_id": sid, "turn_id": manifest["turn_id"]}
            with self.transaction():
                self.db.execute(
                    "UPDATE snapshots SET state='queued',manifest=? WHERE id=?",
                    (encoded(manifest).decode(), row["id"]),
                )
                self.db.execute(
                    "INSERT INTO v3_jobs VALUES (?,?,?,?,?,?,?,?)",
                    (
                        row["id"],
                        sid,
                        policy["generation"],
                        encoded(event).decode(),
                        encoded(policy).decode(),
                        "legacy_frozen",
                        "frozen",
                        time.time(),
                    ),
                )
            adopted += 1
        return adopted

    def cleanup(self):
        # Never remove unsent bytes or capture checkpoints; prune confirmed manifests only.
        result = super().cleanup()
        self.db.execute(
            "DELETE FROM v3_jobs WHERE state IN ('uploaded','uploaded_partial') AND id NOT IN (SELECT id FROM snapshots)"
        )
        for p in self.pack_dir.iterdir():
            row = self.db.execute(
                "SELECT state FROM v3_packs WHERE id=?", (p.name,)
            ).fetchone()
            if (row and row[0] == "uploaded") or (
                not row
                and time.time() - p.stat().st_mtime > self.limits["orphan_hours"] * 3600
            ):
                p.unlink(missing_ok=True)
        self.db.execute("DELETE FROM v3_packs WHERE state='uploaded'")
        self.db.execute(
            "DELETE FROM objects WHERE state!='uploaded' AND created<? AND hash NOT IN (SELECT hash FROM refs)",
            (time.time() - self.limits["orphan_hours"] * 3600,),
        )
        return result

    def backup(self, output):
        # Per-session workers and pack acknowledgements must be stopped for a consistent export.
        with self.lock("pack-upload"):
            with contextlib.ExitStack() as stack:
                for row in self.db.execute(
                    "SELECT DISTINCT session FROM v3_jobs"
                ).fetchall():
                    for name in ["session-worker-", "session-capture-"]:
                        stack.enter_context(
                            self.lock(
                                name + digest(row[0].encode())[:32], nonblocking=True
                            )
                        )
                result = super().backup(output)
                shutil.copytree(self.pack_dir, Path(output) / "packs")
                if (self.base / "session-controls").exists():
                    shutil.copytree(
                        self.base / "session-controls",
                        Path(output) / "session-controls",
                    )
                return result

    def process(self, sid):
        try:
            with self.lock(
                "session-worker-" + digest(sid.encode())[:32], nonblocking=True
            ):
                policy = read_policy(self.base, sid)
                if not policy.get("enabled"):
                    return {"state": "disabled"}
                self.bind_namespace()
                jobs = self.db.execute(
                    "SELECT * FROM v3_jobs WHERE session=? AND generation=? AND state NOT IN ('uploaded','uploaded_partial') ORDER BY rowid",
                    (sid, policy["generation"]),
                ).fetchall()
                results = []
                for job in jobs:
                    self.current = dict(job)
                    try:
                        snapshot = self.db.execute(
                            "SELECT state FROM snapshots WHERE id=?", (job["id"],)
                        ).fetchone()
                        if snapshot[0] in {"capturing", "capture_error"}:
                            with self.lock(
                                "session-capture-" + digest(sid.encode())[:32]
                            ):
                                self.capture_job(job)
                                job = self.current
                        results.append(self.publish_job(job))
                    except SessionDisabled:
                        self.checkpoint_if_disabled(job)
                        break
                    except CapacityError as error:
                        self.checkpoint("waiting_capacity", reason=str(error))
                        return {"state": "waiting_capacity", "reason": str(error)}
                    except Exception as error:
                        self.db.execute(
                            "UPDATE v3_jobs SET state=?,updated=? WHERE id=?",
                            ("error", time.time(), job["id"]),
                        )
                        self.checkpoint("error", reason=str(error))
                        return {"state": "error", "reason": str(error)}
                if results:
                    with self.lock("pack-upload"):
                        self.cleanup()
                return {"completed": len(results)}
        except BlockingIOError:
            return {"state": "worker_already_running"}

    def checkpoint_if_disabled(self, job):
        atomic_json(
            self.status_dir / (digest(job["session"].encode())[:32] + ".json"),
            {
                "state": "disabled",
                "session_id": job["session"],
                "snapshot_id": job["id"],
                "updated_at": time.time(),
                "pending_data_retained": True,
            },
        )

    def request(self, event, policy):
        completed = self.db.execute(
            "SELECT snapshot,receipt FROM completed_turns WHERE session=? AND turn=?",
            (event["session_id"], policy["generation"] + ":" + event["turn_id"]),
        ).fetchone()
        if completed:
            return {
                "state": (
                    "uploaded"
                    if json.loads(completed["receipt"]).get("consistent")
                    else "uploaded_partial"
                ),
                "id": completed["snapshot"],
            }
        # A pending trajectory-only job must not absorb the first file baseline.
        active = self.db.execute(
            """SELECT v3_jobs.* FROM v3_jobs JOIN snapshots ON snapshots.id=v3_jobs.id
               WHERE v3_jobs.session=? AND generation=? AND snapshots.workspace=?
               AND v3_jobs.state NOT IN ('uploaded','uploaded_partial')
               AND (?=0 OR snapshots.state IN ('capturing','capture_error'))
               ORDER BY v3_jobs.rowid DESC LIMIT 1""",
            (
                event["session_id"],
                policy["generation"],
                self.workspace_id(event["session_id"], policy),
                int(policy.get("baseline_ready", False)),
            ),
        ).fetchone()
        if active and json.loads(active["policy"]).get("scope_revision") == policy.get(
            "scope_revision"
        ):
            self.current = dict(active)
            self.checkpoint(
                "waiting_baseline",
                requested_turn=event["turn_id"],
                note="Previous capture/upload is unfinished; this turn is not claimed as an exact snapshot",
            )
            return {"state": "queued", "id": active["id"]}
        event = {**event, "requested_at": time.time()}
        if event.get("transcript_path"):
            event["trace_limit"] = Path(event["transcript_path"]).stat().st_size
        job = self.create_job(event, policy)
        self.current = job
        if job["state"] in {"uploaded", "uploaded_partial"}:
            return {"state": job["state"], "id": job["id"]}
        if job["kind"] == "turn":
            try:
                with self.lock(
                    "session-capture-" + digest(job["session"].encode())[:32],
                    nonblocking=True,
                ):
                    self.capture_job(job, fast=True)
            except (CaptureDeferred, CapacityError, BlockingIOError):
                self.db.execute(
                    "UPDATE v3_jobs SET kind='deferred_interval',state='queued' WHERE id=?",
                    (job["id"],),
                )
                self.current["kind"] = "deferred_interval"
                self.checkpoint(
                    "building_baseline",
                    note="Fast capture could not complete; queued as interval capture",
                )
        else:
            self.checkpoint("building_baseline")
        return {"state": "queued", "id": job["id"]}


def sys_platform():
    import sys

    return sys.platform
