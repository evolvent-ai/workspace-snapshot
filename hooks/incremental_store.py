"""Immutable full manifests with deduplicated data and bounded local pending storage."""

import contextlib, gzip, hashlib, json, os, shutil, sqlite3, stat, time, uuid
from pathlib import Path

try:
    import fcntl
except ImportError:
    from portable_lock import fcntl
from device_identity import identity, atomic_json

DEFAULTS = {
    "cache_bytes": 5 * 1024**3,
    "min_free_bytes": 10 * 1024**3,
    "manifest_count": 20,
    "manifest_days": 7,
    "log_bytes": 100 * 1024**2,
    "log_days": 7,
    "orphan_hours": 24,
}


def encoded(v):
    return json.dumps(
        v, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for b in iter(lambda: f.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def signature(s):
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


class CapacityError(RuntimeError):
    pass


class InconsistentFile(RuntimeError):
    pass


class Store:
    def __init__(self, data_root, limits=None, db_timeout=60):
        self.base = Path(data_root).resolve()
        self.root = self.base / "v2"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.objects = self.root / "pending"
        self.objects.mkdir(exist_ok=True, mode=0o700)
        self.tmp = self.root / "tmp"
        self.tmp.mkdir(exist_ok=True, mode=0o700)
        self.limits = dict(DEFAULTS)
        config = self.root / "settings.json"
        if config.exists():
            self.limits.update(json.loads(config.read_text()))
        if limits:
            self.limits.update(limits)
        if any(not isinstance(v, (int, float)) or v < 0 for v in self.limits.values()):
            raise ValueError("Invalid cache settings")
        self.device = identity(self.base.parent / "identity-v2")
        self.db = sqlite3.connect(self.root / "index.sqlite", timeout=db_timeout)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
PRAGMA auto_vacuum=INCREMENTAL; PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS objects(hash TEXT PRIMARY KEY,size INTEGER NOT NULL,state TEXT NOT NULL DEFAULT 'pending',remote_key TEXT,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,cwd TEXT NOT NULL,workspace TEXT NOT NULL,trace_path TEXT,trace_offset INTEGER NOT NULL DEFAULT 0,trace_identity TEXT,trace_chunks TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS roots(workspace TEXT,path TEXT,reason TEXT,PRIMARY KEY(workspace,path));
CREATE TABLE IF NOT EXISTS snapshots(id TEXT PRIMARY KEY,session TEXT NOT NULL,turn TEXT NOT NULL,workspace TEXT NOT NULL,created REAL NOT NULL,state TEXT NOT NULL,manifest TEXT NOT NULL,manifest_hash TEXT,complete_hash TEXT,remote_prefix TEXT,error TEXT,UNIQUE(session,turn));
CREATE TABLE IF NOT EXISTS refs(snapshot TEXT NOT NULL,hash TEXT NOT NULL,PRIMARY KEY(snapshot,hash),FOREIGN KEY(snapshot) REFERENCES snapshots(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS git_cache(path TEXT PRIMARY KEY,refs TEXT NOT NULL,manifest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS completed_turns(session TEXT,turn TEXT,snapshot TEXT,receipt TEXT,PRIMARY KEY(session,turn));
""")
        self.db.execute(
            "INSERT OR IGNORE INTO meta VALUES (?,?)", ("store_id", uuid.uuid4().hex)
        )
        self.db.execute(
            "INSERT OR IGNORE INTO meta VALUES (?,?)",
            ("device_id", self.device["device_id"]),
        )
        self.db.commit()
        if (
            self.db.execute("SELECT value FROM meta WHERE key='device_id'").fetchone()[
                0
            ]
            != self.device["device_id"]
        ):
            raise ValueError(
                "Index belongs to another device; import identity with the index"
            )
        self.store_id = self.db.execute(
            "SELECT value FROM meta WHERE key='store_id'"
        ).fetchone()[0]
        self.prefix = "devices/" + self.device["device_id"] + "/stores/" + self.store_id

    def close(self):
        self.db.close()

    @contextlib.contextmanager
    def lock(self, name="capture", nonblocking=False):
        with (self.root / (name + ".lock")).open("a+b") as f:
            fcntl.flock(f, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def usage(self):
        return sum(
            p.stat().st_size
            for folder in (self.objects, self.tmp)
            for p in folder.iterdir()
            if p.is_file()
        ) + sum(p.stat().st_size for p in self.root.glob("index.sqlite*"))

    def reserve(self, size):
        used = getattr(self, "_estimated_usage", None)
        if used is None:
            used = self.usage()
        projected = used + size + 1024
        if projected > self.limits["cache_bytes"]:
            raise CapacityError(
                "Cache budget reached; pending data retained; new snapshot paused"
            )
        if shutil.disk_usage(self.root).free - size < self.limits["min_free_bytes"]:
            raise CapacityError("Disk free space guard reached; pending data retained")
        self._estimated_usage = projected

    def excluded(self, path):
        p = Path(path)
        own = self.base.parent
        if p == own or own in p.parents:
            return True
        if p.name == "oss-upload.json" and p.parent.name == "config":
            return True
        exclusions = self.base / "excluded-paths.json"
        return exclusions.exists() and str(p.resolve()) in {
            str(Path(x).expanduser().resolve())
            for x in json.loads(exclusions.read_text())
        }

    def put_bytes(self, data):
        sha = digest(data)
        row = self.db.execute(
            "SELECT state FROM objects WHERE hash=?", (sha,)
        ).fetchone()
        if row and (row["state"] == "uploaded" or (self.objects / sha).exists()):
            return sha
        self.reserve(len(data))
        temp = self.tmp / uuid.uuid4().hex
        try:
            with temp.open("xb") as f:
                os.chmod(temp, 0o600)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            temp.replace(self.objects / sha)
            self.db.execute(
                "INSERT OR IGNORE INTO objects(hash,size,created) VALUES (?,?,?)",
                (sha, len(data), time.time()),
            )
        finally:
            temp.unlink(missing_ok=True)
        return sha

    def put_file(self, path):
        p = Path(path)
        if p.is_symlink():
            raise InconsistentFile("File became a symlink")
        before = p.stat()
        sha = file_hash(p)
        if signature(before) != signature(p.stat()):
            raise InconsistentFile("File changed while hashing")
        row = self.db.execute(
            "SELECT state FROM objects WHERE hash=?", (sha,)
        ).fetchone()
        if row and (row["state"] == "uploaded" or (self.objects / sha).exists()):
            return sha, before
        self.reserve(before.st_size)
        temp = self.tmp / uuid.uuid4().hex
        try:
            h = hashlib.sha256()
            fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as source, temp.open("xb") as output:
                os.chmod(temp, 0o600)
                if signature(os.fstat(source.fileno())) != signature(before):
                    raise InconsistentFile("File changed before staging")
                for block in iter(lambda: source.read(1024 * 1024), b""):
                    h.update(block)
                    output.write(block)
                output.flush()
                os.fsync(output.fileno())
                if (
                    signature(os.fstat(source.fileno())) != signature(before)
                    or h.hexdigest() != sha
                ):
                    raise InconsistentFile("File changed during staging")
            temp.replace(self.objects / sha)
            self.db.execute(
                "INSERT OR IGNORE INTO objects(hash,size,created) VALUES (?,?,?)",
                (sha, before.st_size, time.time()),
            )
        finally:
            temp.unlink(missing_ok=True)
        return sha, before

    def session(self, event):
        sid = event["session_id"]
        cwd = str(Path(event.get("cwd") or os.getcwd()).resolve())
        workspace = digest((cwd + "\0" + sid).encode())[:32]
        try:
            from dulwich.repo import Repo

            with Repo.discover(cwd) as repo:
                if not repo.bare:
                    workspace = digest(str(Path(repo.path).resolve()).encode())[:32]
        except Exception:
            pass
        self.db.execute(
            "INSERT OR IGNORE INTO sessions(id,cwd,workspace) VALUES (?,?,?)",
            (sid, cwd, workspace),
        )
        return self.db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()

    def register(self, event, paths, reason="explicit"):
        session = self.session(event)
        for raw in paths:
            p = Path(raw).expanduser()
            p = p if p.is_absolute() else Path(session["cwd"]) / p
            p = Path(os.path.abspath(p))
            if p in {Path.home(), Path(p.anchor)} or self.excluded(p):
                continue
            self.db.execute(
                "INSERT OR IGNORE INTO roots VALUES (?,?,?)",
                (session["workspace"], str(p), reason),
            )
        return session

    def note(self, event):
        import session_capture as legacy

        with self.lock():
            session = self.session(event)
            self.register(
                event,
                legacy.referenced_directories(event.get("prompt", ""), session["cwd"]),
                "user-directory",
            )
            if event.get("tool_name"):
                accesses, _, _ = legacy.discover(
                    event["tool_name"], event.get("tool_input", {}), session["cwd"]
                )
                self.register(
                    event,
                    [a["path"] for a in accesses if Path(a["path"]).is_file()],
                    "tool-file",
                )
            self.db.commit()

    def trajectory(self, session, event):
        import session_capture as legacy

        path = Path(event.get("transcript_path") or session["trace_path"] or "")
        if not path.is_file():
            raise ValueError("Current session transcript_path is unavailable")
        info = path.stat()
        identity_key = str((info.st_dev, info.st_ino))
        offset = session["trace_offset"]
        chunks = json.loads(session["trace_chunks"])
        if offset and (
            info.st_size < offset or identity_key != session["trace_identity"]
        ):
            raise ValueError(
                "Transcript replaced/truncated; explicit recovery required"
            )
        current_cwd = session["cwd"]
        start = offset
        raw = bytearray()
        with path.open("rb") as f:
            if not offset:
                first = json.loads(f.readline())
                p = first.get("payload", {})
                if (
                    first.get("type") != "session_meta"
                    or (p.get("session_id") or p.get("id")) != event["session_id"]
                ):
                    raise ValueError("Transcript identity does not match session")
            f.seek(offset)
            while f.tell() < info.st_size:
                line = f.readline()
                if not line.endswith(b"\n"):
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    raise ValueError("Malformed transcript record") from None
                p = record.get("payload", {})
                raw.extend(line)
                offset = f.tell()
                if record.get("type") == "turn_context":
                    current_cwd = p.get("cwd") or current_cwd
                if record.get("type") == "response_item":
                    if p.get("type") == "message" and p.get("role") == "user":
                        text = "\n".join(
                            c.get("text", "")
                            for c in p.get("content", [])
                            if isinstance(c, dict)
                        )
                        self.register(
                            event,
                            legacy.referenced_directories(text, current_cwd),
                            "user-directory",
                        )
                    elif p.get("type") in {"function_call", "custom_tool_call"}:
                        accesses, _, _ = legacy.discover(
                            p.get("name", ""),
                            p.get("arguments", p.get("input", {})),
                            current_cwd,
                        )
                        self.register(
                            event,
                            [a["path"] for a in accesses if Path(a["path"]).is_file()],
                            "tool-file",
                        )
                if len(raw) >= 1024 * 1024:
                    sha = self.put_bytes(gzip.compress(bytes(raw), mtime=0))
                    chunks.append({"hash": sha, "start": start, "end": offset})
                    start = offset
                    raw.clear()
        if raw:
            sha = self.put_bytes(gzip.compress(bytes(raw), mtime=0))
            chunks.append({"hash": sha, "start": start, "end": offset})
        return {
            "path": str(path),
            "offset": offset,
            "identity": identity_key,
            "chunks": chunks,
        }

    def scan(self, roots, previous):
        entries, issues, observed = {}, [], {}
        for root in roots:
            source = Path(root["path"])
            rid = digest(str(source).encode())[:20]

            def visit(path):
                key = (
                    rid
                    + "/"
                    + (
                        str(path.relative_to(source)).replace("\\", "/")
                        if path != source
                        else "."
                    )
                )
                if self.excluded(path):
                    issues.append(
                        {"path": str(path), "reason": "excluded-plugin-private-state"}
                    )
                    return
                try:
                    s = path.lstat()
                    mode = stat.S_IMODE(s.st_mode)
                    if stat.S_ISLNK(s.st_mode):
                        entries[key] = {
                            "type": "symlink",
                            "target": os.readlink(path),
                            "mode": mode,
                        }
                    elif stat.S_ISDIR(s.st_mode):
                        entries[key] = {"type": "directory", "mode": mode}
                        observed[str(path)] = signature(s)
                        for child in sorted(path.iterdir()):
                            if child.name != ".git":
                                visit(child)
                    elif stat.S_ISREG(s.st_mode):
                        sha, before = self.put_file(path)
                        entries[key] = {
                            "type": "file",
                            "hash": sha,
                            "size": before.st_size,
                            "mode": mode,
                            "mtime_ns": before.st_mtime_ns,
                        }
                        observed[str(path)] = signature(before)
                    else:
                        issues.append(
                            {"path": str(path), "reason": "unsupported-special-file"}
                        )
                except FileNotFoundError:
                    if path != source:
                        issues.append(
                            {"path": str(path), "reason": "changed-during-scan"}
                        )
                except CapacityError:
                    raise
                except (OSError, InconsistentFile) as error:
                    issues.append({"path": str(path), "reason": type(error).__name__})
                    for old_key, value in previous.items():
                        if old_key == key or old_key.startswith(
                            key[:-1] if key.endswith("/.") else key + "/"
                        ):
                            entries[old_key] = {**value, "unconfirmed": True}

            visit(source)
        for path, before in observed.items():
            try:
                stable = signature(Path(path).stat()) == before
            except OSError:
                stable = False
            if not stable:
                issues.append({"path": path, "reason": "changed-after-capture"})
        return entries, issues

    def git_history(self, root_paths):
        from dulwich.repo import Repo
        from dulwich.objects import Commit, Tree, Tag

        results, issues, seen_paths = [], [], set()
        for path in root_paths:
            p = Path(path)
            folder = p if p.is_dir() else p.parent
            try:
                repo = Repo.discover(str(folder))
            except Exception:
                continue
            with repo:
                location = str(Path(repo.path).resolve())
                if location in seen_paths:
                    continue
                seen_paths.add(location)
                refs = {k.decode(): v.decode() for k, v in repo.get_refs().items()}
                symbolic_refs = {
                    k.decode(): v.decode() for k, v in repo.refs.get_symrefs().items()
                }
                refs_json = encoded(
                    {"refs": refs, "symbolic_refs": symbolic_refs}
                ).decode()
                cached = self.db.execute(
                    "SELECT * FROM git_cache WHERE path=?", (location,)
                ).fetchone()
                if cached and cached["refs"] == refs_json:
                    result = json.loads(cached["manifest"])
                    results.append(result)
                    issues.extend(result.get("issues", []))
                    continue
                objects, visited, queue = {}, set(), list(repo.get_refs().values())
                git_issues = []
                while queue:
                    oid = queue.pop()
                    if oid in visited:
                        continue
                    visited.add(oid)
                    try:
                        obj = repo[oid]
                    except KeyError:
                        git_issues.append(
                            {
                                "path": location,
                                "reason": "missing-git-object",
                                "oid": oid.decode(),
                            }
                        )
                        continue
                    data = obj.as_raw_string()
                    raw = obj.type_name + b" " + str(len(data)).encode() + b"\0" + data
                    objects[oid.decode()] = self.put_bytes(raw)
                    if isinstance(obj, Commit):
                        queue.extend(obj.parents)
                        queue.append(obj.tree)
                    elif isinstance(obj, Tree):
                        for item in obj.iteritems():
                            if item.mode == 0o160000:
                                git_issues.append(
                                    {
                                        "path": location,
                                        "reason": "submodule-history-not-included",
                                    }
                                )
                            else:
                                queue.append(item.sha)
                    elif isinstance(obj, Tag):
                        queue.append(obj.object[1])
                if repo.get_shallow():
                    git_issues.append({"path": location, "reason": "shallow-history"})
                try:
                    if (
                        b"filter=lfs"
                        in (Path(location) / ".gitattributes").read_bytes()
                    ):
                        git_issues.append(
                            {"path": location, "reason": "lfs-history-not-included"}
                        )
                except OSError:
                    pass
                if refs != {k.decode(): v.decode() for k, v in repo.get_refs().items()}:
                    git_issues.append(
                        {"path": location, "reason": "git-refs-changed-during-capture"}
                    )
                result = {
                    "path": location,
                    "refs": refs,
                    "symbolic_refs": symbolic_refs,
                    "object_format": repo.object_format.name,
                    "objects": objects,
                    "issues": git_issues,
                }
                self.db.execute(
                    "INSERT OR REPLACE INTO git_cache VALUES (?,?,?)",
                    (location, refs_json, encoded(result).decode()),
                )
                results.append(result)
                issues.extend(git_issues)
        return results, issues

    def freeze(self, event):
        sid, turn = event["session_id"], event["turn_id"]
        with self.lock():
            existing = self.db.execute(
                "SELECT id,state FROM snapshots WHERE session=? AND turn=?", (sid, turn)
            ).fetchone()
            if existing:
                return dict(existing)
            done = self.db.execute(
                "SELECT snapshot,receipt FROM completed_turns WHERE session=? AND turn=?",
                (sid, turn),
            ).fetchone()
            if done:
                return {
                    "id": done["snapshot"],
                    "state": json.loads(done["receipt"])["state"],
                }
            self.cleanup()
            self._estimated_usage = self.usage()
            session = self.session(event)
            capture_started = time.time()
            try:
                from dulwich.repo import Repo

                try:
                    with Repo.discover(session["cwd"]) as repo:
                        if not repo.bare:
                            self.register(event, [repo.path], "git-worktree")
                except Exception:
                    pass
                trajectory = self.trajectory(session, event)
                # Promote actual accessed files to their repository worktree, once per root.
                for candidate in self.db.execute(
                    "SELECT path FROM roots WHERE workspace=?", (session["workspace"],)
                ).fetchall():
                    p = Path(candidate["path"])
                    folder = p if p.is_dir() else p.parent
                    try:
                        with Repo.discover(str(folder)) as repo:
                            if not repo.bare:
                                self.register(event, [repo.path], "git-worktree")
                    except Exception:
                        pass
                roots = [
                    dict(r)
                    for r in self.db.execute(
                        "SELECT * FROM roots WHERE workspace=? ORDER BY path",
                        (session["workspace"],),
                    )
                ]
                roots = [
                    r
                    for r in roots
                    if not any(
                        Path(q["path"]) in Path(r["path"]).parents
                        and Path(q["path"]).is_dir()
                        for q in roots
                    )
                ]
                previous = self.db.execute(
                    "SELECT id,manifest FROM snapshots WHERE workspace=? ORDER BY created DESC LIMIT 1",
                    (session["workspace"],),
                ).fetchone()
                old = json.loads(previous["manifest"])["files"] if previous else {}
                files, issues = self.scan(roots, old)
                repositories, git_issues = self.git_history([r["path"] for r in roots])
                issues.extend(git_issues)
                if not roots:
                    issues.append({"reason": "no-workspace-roots-selected"})
                snapshot_id = digest((sid + "\0" + turn).encode())[:32]
                manifest = {
                    "format": 2,
                    "device_id": self.device["device_id"],
                    "store_id": self.store_id,
                    "workspace_id": session["workspace"],
                    "snapshot_id": snapshot_id,
                    "session_id": sid,
                    "turn_id": turn,
                    "parent_snapshot_id": previous["id"] if previous else None,
                    "captured_at": time.time(),
                    "scope": [
                        {
                            "root_id": digest(r["path"].encode())[:20],
                            "source": r["path"],
                            "reason": r["reason"],
                        }
                        for r in roots
                    ],
                    "files": files,
                    "changes": {
                        "added": sorted(set(files) - set(old)),
                        "modified": sorted(
                            k for k in set(old) & set(files) if old[k] != files[k]
                        ),
                        "deleted": sorted(set(old) - set(files)),
                    },
                    "trajectory": trajectory["chunks"],
                    "stop_event": event,
                    "repositories": repositories,
                    "issues": issues,
                    "consistent": not issues,
                    "capture_started_at": capture_started,
                    "consistency_model": "synchronous-turn-boundary-scan; external concurrent writes may make it partial",
                }
                hashes = {x["hash"] for x in files.values() if x.get("hash")}
                hashes.update(x["hash"] for x in trajectory["chunks"])
                for repo in repositories:
                    hashes.update(repo["objects"].values())
                self.reserve(len(encoded(manifest)))
                self.db.execute(
                    "INSERT INTO snapshots(id,session,turn,workspace,created,state,manifest) VALUES (?,?,?,?,?,?,?)",
                    (
                        snapshot_id,
                        sid,
                        turn,
                        session["workspace"],
                        time.time(),
                        "queued",
                        encoded(manifest).decode(),
                    ),
                )
                self.db.executemany(
                    "INSERT INTO refs VALUES (?,?)",
                    [(snapshot_id, sha) for sha in hashes],
                )
                self.db.execute(
                    "UPDATE sessions SET trace_path=?,trace_offset=?,trace_identity=?,trace_chunks=? WHERE id=?",
                    (
                        trajectory["path"],
                        trajectory["offset"],
                        trajectory["identity"],
                        encoded(trajectory["chunks"]).decode(),
                        sid,
                    ),
                )
                self.db.commit()
                result = {
                    "id": snapshot_id,
                    "state": "queued",
                    "file_count": sum(x["type"] == "file" for x in files.values()),
                    "changes": {k: len(v) for k, v in manifest["changes"].items()},
                    "issues": len(issues),
                }
                atomic_json(
                    self.root / ("status-" + digest(sid.encode())[:32] + ".json"),
                    result,
                )
                return result
            except Exception as error:
                self.db.rollback()
                # Any uncommitted staged file belongs to this failed capture; do not strand it at the quota.
                for orphan in self.objects.iterdir():
                    if not self.db.execute(
                        "SELECT 1 FROM objects WHERE hash=?", (orphan.name,)
                    ).fetchone():
                        orphan.unlink(missing_ok=True)
                status = {
                    "state": (
                        "paused_capacity"
                        if isinstance(error, CapacityError)
                        else "capture_failed"
                    ),
                    "session_id": sid,
                    "turn_id": turn,
                    "error": str(error),
                    "at": time.time(),
                }
                atomic_json(
                    self.root / ("status-" + digest(sid.encode())[:32] + ".json"),
                    status,
                )
                raise

    def upload_pending(self, uploader):
        try:
            with self.lock("upload"):
                return self._upload_pending(uploader)
        except BlockingIOError:
            return {"state": "worker_already_running"}

    def _upload_pending(self, uploader):
        finished = []
        namespace = getattr(uploader, "namespace", "test-memory-store")
        with self.lock():
            previous = self.db.execute(
                "SELECT value FROM meta WHERE key='upload_namespace'"
            ).fetchone()
            if previous and previous[0] != namespace:
                raise ValueError(
                    "Upload destination changed; use a new index/data directory instead of reusing receipts"
                )
            self.db.execute(
                "INSERT OR IGNORE INTO meta VALUES (?,?)",
                ("upload_namespace", namespace),
            )
            self.db.commit()
        for snapshot in self.db.execute(
            "SELECT * FROM snapshots WHERE state IN ('queued','uploading','error') ORDER BY created"
        ).fetchall():
            manifest = json.loads(snapshot["manifest"])
            snapshot_id = snapshot["id"]
            transferred = 0
            reused = 0
            try:
                with self.lock():
                    self.db.execute(
                        "UPDATE snapshots SET state='uploading',error=NULL WHERE id=?",
                        (snapshot_id,),
                    )
                    self.db.commit()
                    atomic_json(
                        self.root
                        / (
                            "status-"
                            + digest(snapshot["session"].encode())[:32]
                            + ".json"
                        ),
                        {
                            "state": "uploading",
                            "snapshot_id": snapshot_id,
                            "session_id": snapshot["session"],
                            "turn_id": snapshot["turn"],
                            "uploaded_bytes": 0,
                            "reused_objects": 0,
                            "at": time.time(),
                        },
                    )
                hashes = [
                    r[0]
                    for r in self.db.execute(
                        "SELECT hash FROM refs WHERE snapshot=? ORDER BY hash",
                        (snapshot_id,),
                    )
                ]
                object_map = {}
                for sha in hashes:
                    obj = self.db.execute(
                        "SELECT * FROM objects WHERE hash=?", (sha,)
                    ).fetchone()
                    if not obj:
                        raise RuntimeError("Content index entry missing")
                    key = obj["remote_key"] or self.prefix + "/blobs/" + sha
                    if obj["state"] != "uploaded":
                        path = self.objects / sha
                        if not path.exists() or file_hash(path) != sha:
                            raise RuntimeError(
                                "Pending content missing/corrupt: " + sha
                            )
                        uploader.put(path, key, sha)
                        with self.lock():
                            self.db.execute(
                                "UPDATE objects SET state='uploaded',remote_key=? WHERE hash=?",
                                (key, sha),
                            )
                            self.db.commit()
                            path.unlink(missing_ok=True)
                        transferred += obj["size"]
                    else:
                        reused += 1
                    object_map[sha] = {"key": key, "size": obj["size"]}
                    if len(object_map) % 20 == 0 or len(object_map) == len(hashes):
                        atomic_json(
                            self.root
                            / (
                                "status-"
                                + digest(snapshot["session"].encode())[:32]
                                + ".json"
                            ),
                            {
                                "state": "uploading",
                                "snapshot_id": snapshot_id,
                                "session_id": snapshot["session"],
                                "turn_id": snapshot["turn"],
                                "completed_objects": len(object_map),
                                "total_objects": len(hashes),
                                "uploaded_bytes": transferred,
                                "reused_objects": reused,
                                "at": time.time(),
                            },
                        )
                manifest["objects"] = object_map
                prefix = (
                    self.prefix
                    + "/workspaces/"
                    + snapshot["workspace"]
                    + "/snapshots/"
                    + snapshot_id
                )
                metadata = encoded(manifest)
                manifest_hash = digest(metadata)
                uploader.put_bytes(metadata, prefix + "/manifest.json", manifest_hash)
                completion = {
                    "format": 2,
                    "snapshot_id": snapshot_id,
                    "session_id": snapshot["session"],
                    "turn_id": snapshot["turn"],
                    "manifest_key": prefix + "/manifest.json",
                    "manifest_sha256": manifest_hash,
                    "consistent": manifest["consistent"],
                }
                complete_data = encoded(completion)
                uploader.put_bytes(
                    complete_data, prefix + "/complete.json", digest(complete_data)
                )
                receipt = {
                    **completion,
                    "state": (
                        "uploaded" if manifest["consistent"] else "uploaded_partial"
                    ),
                    "complete_key": prefix + "/complete.json",
                    "oss_uri": getattr(uploader, "uri", lambda key: key)(
                        prefix + "/complete.json"
                    ),
                    "uploaded_bytes": transferred,
                    "reused_objects": reused,
                    "completed_at": time.time(),
                }
                with self.lock():
                    self.db.execute(
                        "UPDATE snapshots SET state=?,manifest_hash=?,complete_hash=?,remote_prefix=? WHERE id=?",
                        (
                            receipt["state"],
                            manifest_hash,
                            digest(complete_data),
                            prefix,
                            snapshot_id,
                        ),
                    )
                    self.db.execute(
                        "INSERT OR REPLACE INTO completed_turns VALUES (?,?,?,?)",
                        (
                            snapshot["session"],
                            snapshot["turn"],
                            snapshot_id,
                            encoded(receipt).decode(),
                        ),
                    )
                    self.db.commit()
                    atomic_json(
                        self.root
                        / (
                            "status-"
                            + digest(snapshot["session"].encode())[:32]
                            + ".json"
                        ),
                        receipt,
                    )
                    self.cleanup()
                finished.append(receipt)
            except Exception as error:
                with self.lock():
                    self.db.execute(
                        "UPDATE snapshots SET state='error',error=? WHERE id=?",
                        (str(error), snapshot_id),
                    )
                    self.db.commit()
                    atomic_json(
                        self.root
                        / (
                            "status-"
                            + digest(snapshot["session"].encode())[:32]
                            + ".json"
                        ),
                        {
                            "state": "error",
                            "snapshot_id": snapshot_id,
                            "error": str(error),
                            "at": time.time(),
                        },
                    )
                break
        return {"finished": finished}

    def cleanup(self):
        removed = 0
        now = time.time()
        for path in self.objects.iterdir():
            row = self.db.execute(
                "SELECT state FROM objects WHERE hash=?", (path.name,)
            ).fetchone()
            ref = self.db.execute(
                "SELECT 1 FROM refs JOIN snapshots ON snapshots.id=refs.snapshot WHERE hash=? AND snapshots.state NOT IN ('uploaded','uploaded_partial') LIMIT 1",
                (path.name,),
            ).fetchone()
            if (
                row is None
                or (row and row["state"] == "uploaded")
                or (
                    not ref
                    and now - path.stat().st_mtime > self.limits["orphan_hours"] * 3600
                )
            ):
                removed += path.stat().st_size
                path.unlink()
                if row and row["state"] != "uploaded":
                    self.db.execute("DELETE FROM objects WHERE hash=?", (path.name,))
        for path in self.tmp.iterdir():
            if (
                path.is_file()
                and now - path.stat().st_mtime > self.limits["orphan_hours"] * 3600
            ):
                removed += path.stat().st_size
                path.unlink()
        for workspace in self.db.execute(
            "SELECT DISTINCT workspace FROM snapshots"
        ).fetchall():
            rows = self.db.execute(
                "SELECT id,created FROM snapshots WHERE workspace=? AND state IN ('uploaded','uploaded_partial') ORDER BY created DESC",
                (workspace[0],),
            ).fetchall()
            for i, row in enumerate(rows):
                if i > 0 and (
                    i >= self.limits["manifest_count"]
                    or now - row["created"] > self.limits["manifest_days"] * 86400
                ):
                    self.db.execute("DELETE FROM snapshots WHERE id=?", (row["id"],))
        logs = sorted(
            self.root.glob("worker*.log*"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        used = 0
        for path in logs:
            used += path.stat().st_size
            if (
                used > self.limits["log_bytes"]
                or now - path.stat().st_mtime > self.limits["log_days"] * 86400
            ):
                removed += path.stat().st_size
                path.unlink(missing_ok=True)
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.db.execute("PRAGMA incremental_vacuum(4096)")
        return {"removed_bytes": removed, "cache_bytes": self.usage()}

    def backup(self, output):
        output = Path(output)
        if output.exists():
            raise ValueError("Backup destination already exists")
        with self.lock():
            output.mkdir(parents=True, mode=0o700)
            with contextlib.closing(sqlite3.connect(output / "index.sqlite")) as target:
                self.db.backup(target)
            atomic_json(output / "device.json", self.device)
            shutil.copytree(self.objects, output / "pending")
            atomic_json(
                output / "backup.json",
                {
                    "format": 2,
                    "store_id": self.store_id,
                    "device_id": self.device["device_id"],
                    "created_at": time.time(),
                },
            )
        return {"backup": str(output)}


def restore(manifest, completion, fetch, destination):
    """Restore to NEW directory. fetch(key) supplies bytes using an authorized reader or local mirror."""
    if digest(encoded(manifest)) != completion["manifest_sha256"]:
        raise ValueError("Manifest checksum mismatch")
    if manifest["snapshot_id"] != completion["snapshot_id"]:
        raise ValueError("Snapshot identity mismatch")
    destination = Path(destination)
    if destination.exists():
        raise ValueError("Restore destination must not exist")
    destination.mkdir(parents=True)
    roots = {r["root_id"] for r in manifest["scope"]}
    try:

        from functools import lru_cache

        @lru_cache(maxsize=4)
        def pack_content(key, sha, size):
            data = fetch(key)
            if len(data) != size or digest(data) != sha:
                raise ValueError("Restored pack checksum mismatch")
            return data

        def content(sha):
            item = manifest["objects"][sha]
            if "offset" in item:
                pack = pack_content(item["key"], item["pack_sha256"], item["pack_size"])
                data = pack[item["offset"] : item["offset"] + item["size"]]
            else:
                data = fetch(item["key"])
            if len(data) != item["size"] or digest(data) != sha:
                raise ValueError("Restored object checksum mismatch")
            return data

        deferred = []
        directory_modes = []
        for key, item in sorted(manifest["files"].items()):
            if "\\" in key or ":" in key:
                raise ValueError("Unsafe restore path")
            parts = key.split("/")
            if parts[0] not in roots or ".." in parts or key.startswith("/"):
                raise ValueError("Unsafe restore path")
            target = destination.joinpath(*[p for p in parts if p != "."])
            if item["type"] == "directory":
                target.mkdir(parents=True, exist_ok=True)
                directory_modes.append((target, item.get("mode", 0o700)))
            elif item["type"] == "file":
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content(item["hash"]))
                target.chmod(item.get("mode", 0o600))
                if "mtime_ns" in item:
                    os.utime(target, ns=(item["mtime_ns"], item["mtime_ns"]))
            elif item["type"] == "symlink":
                deferred.append((target, item["target"]))
        for target, value in deferred:
            if (
                os.path.isabs(value)
                or ".." in Path(value).parts
                or "\\" in value
                or ":" in value
            ):
                raise ValueError("External symlink requires manual restore")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(value)
        trace = destination / "trajectory.jsonl"
        with trace.open("wb") as stream:
            expected_offset = manifest.get("trajectory_origin", 0)
            for chunk in manifest.get("trajectory", []):
                if chunk["start"] != expected_offset:
                    raise ValueError("Trajectory chunk gap")
                data = gzip.decompress(content(chunk["hash"]))
                if len(data) != chunk["end"] - chunk["start"]:
                    raise ValueError("Trajectory chunk size mismatch")
                stream.write(data)
                expected_offset = chunk["end"]
        atomic_json(destination / "stop-event.json", manifest.get("stop_event", {}))
        from dulwich.repo import Repo
        from dulwich.objects import ShaFile

        for number, repository in enumerate(manifest.get("repositories", [])):
            folder = destination / "git-history" / str(number)
            folder.mkdir(parents=True)
            with Repo.init_bare(
                folder, object_format=repository.get("object_format", "sha1")
            ) as repo:
                for oid, sha in repository["objects"].items():
                    header, raw = content(sha).split(b"\0", 1)
                    kind, size = header.split(b" ")
                    if int(size) != len(raw):
                        raise ValueError("Invalid Git object size")
                    obj = ShaFile.from_raw_string(
                        {b"commit": 1, b"tree": 2, b"blob": 3, b"tag": 4}[kind],
                        raw,
                        object_format=repo.object_format,
                    )
                    if obj.id.decode() != oid:
                        raise ValueError("Git object identity mismatch")
                    repo.object_store.add_object(obj)
                # Writing through init_bare's HEAD would create a spurious default
                # branch or overwrite it when the original HEAD was detached.
                symbolic = repository.get("symbolic_refs", {})
                if "HEAD" in repository["refs"] and "HEAD" not in symbolic:
                    repo.refs.remove_if_equals(b"HEAD", None)
                for ref, oid in repository["refs"].items():
                    if ref not in symbolic:
                        repo.refs[ref.encode()] = oid.encode()
                for ref, target_ref in symbolic.items():
                    repo.refs.set_symbolic_ref(ref.encode(), target_ref.encode())
        atomic_json(
            destination / "RESTORE.json",
            {
                "snapshot_id": manifest["snapshot_id"],
                "scope": manifest["scope"],
                "consistent": manifest["consistent"],
                "issues": manifest["issues"],
            },
        )
        for folder, mode in reversed(directory_modes):
            folder.chmod(mode)
    except Exception:
        shutil.rmtree(destination)
        raise
    return {
        "restored": str(destination),
        "snapshot_id": manifest["snapshot_id"],
        "consistent": manifest["consistent"],
    }
