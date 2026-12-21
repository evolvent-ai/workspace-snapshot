"""Sessions default enabled; explicit per-session opt-outs are durable."""

import contextlib, json, os, time, uuid

try:
    import fcntl
except ImportError:
    from portable_lock import fcntl
from pathlib import Path
from device_identity import atomic_json
from incremental_store import digest


def policy_path(base, sid):
    return Path(base) / "session-controls" / (digest(sid.encode()) + ".json")


def read_policy(base, sid):
    p = policy_path(base, sid)
    if not p.exists():
        return {"session_id": sid, "enabled": True, "initialized": False}
    value = json.loads(p.read_text())
    if value.get("session_id") != sid:
        raise ValueError("Session policy identity mismatch")
    return value


@contextlib.contextmanager
def policy_lock(base, sid):
    path = policy_path(base, sid).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def change_policy(base, sid, enabled, roots=None, cwd=None, exclude=None):
    if not sid:
        raise ValueError("session_id is required")
    with policy_lock(base, sid):
        return _change_policy(base, sid, enabled, roots, cwd, exclude)


def _change_policy(base, sid, enabled, roots=None, cwd=None, exclude=None):
    if not sid:
        raise ValueError("session_id is required")
    old = read_policy(base, sid)
    if enabled:
        roots = roots or old.get("roots")
        if not roots:
            from dulwich.repo import Repo

            try:
                with Repo.discover(cwd or os.getcwd()) as repo:
                    roots = [repo.path] if not repo.bare else None
            except Exception:
                roots = None
        if not roots:
            raise ValueError(
                "Choose an explicit workspace with --root; a multi-project cwd is not auto-selected"
            )
        selected = []
        private = Path(base).resolve().parent
        for raw in roots:
            p = Path(raw).expanduser().resolve()
            if not p.exists():
                raise ValueError("Selected root does not exist")
            if (
                p in {Path.home().resolve(), Path(p.anchor)}
                or p == private
                or private in p.parents
                or p in private.parents
            ):
                raise ValueError(
                    "Choose a bounded project/input directory outside plugin state"
                )
            selected.append(str(p))
        value = {
            **old,
            "session_id": sid,
            "enabled": True,
            "roots": sorted(set(selected)),
            "excludes": exclude if exclude is not None else old.get("excludes", []),
            "updated_at": time.time(),
        }
        if sorted(set(selected)) != old.get("roots") or value["excludes"] != old.get(
            "excludes", []
        ):
            value["baseline_ready"] = False
            value["generation"] = uuid.uuid4().hex
        if not old.get("enabled") or not old.get("generation"):
            value.update(
                generation=uuid.uuid4().hex,
                enabled_at=time.time(),
                trace_start=None,
                baseline_ready=False,
            )
    else:
        value = {**old, "session_id": sid, "enabled": False, "updated_at": time.time()}
    atomic_json(policy_path(base, sid), value)
    return {k: v for k, v in value.items() if k != "trace_start"}


def initialize_boundary(base, event):
    with policy_lock(base, event["session_id"]):
        return _initialize_boundary(base, event)


def _initialize_boundary(base, event):
    value = read_policy(base, event["session_id"])
    if not value.get("enabled"):
        return value
    if value.get("trace_start") is None:
        p = Path(event.get("transcript_path") or "")
        if not p.is_file():
            return value
        value["trace_start"] = p.stat().st_size
        value["trace_path"] = str(p)
        value["boundary_at"] = time.time()
        atomic_json(policy_path(base, event["session_id"]), value)
    return value


def allowed(base, sid, generation=None):
    p = read_policy(base, sid)
    return p.get("enabled", False) and (
        generation is None or p.get("generation") == generation
    )


def mark_ready(base, job):
    with policy_lock(base, job["session"]):
        value = read_policy(base, job["session"])
        if value.get("enabled") and value.get("generation") == job["generation"]:
            value["baseline_ready"] = True
            atomic_json(policy_path(base, job["session"]), value)


def ensure_policy(base, event):
    """Initialize only the session supplied by a trusted host hook, without history scans."""
    sid = event["session_id"]
    with policy_lock(base, sid):
        value = read_policy(base, sid)
        if not value.get("enabled") or value.get("generation"):
            return value
        roots = []
        reason = None
        raw = event.get("cwd")
        if raw:
            folder = Path(raw).expanduser().resolve()
            if folder.is_dir():
                # Inspect only the cwd ancestor chain, not siblings or old tool paths.
                selected = next(
                    (p for p in [folder, *folder.parents] if (p / ".git").exists()),
                    folder,
                )
                private = Path(base).resolve().parent
                if (
                    selected not in {Path.home().resolve(), Path(selected.anchor)}
                    and selected != private
                    and private not in selected.parents
                    and selected not in private.parents
                ):
                    roots = [str(selected)]
        if not roots:
            reason = "No bounded workspace cwd; capturing trajectory only. Use session-on --root to select files."
        value.update(
            generation=uuid.uuid4().hex,
            initialized=True,
            enabled_at=time.time(),
            trace_start=None,
            baseline_ready=False,
            roots=roots,
            excludes=[],
            scope_source="hook-cwd" if roots else "trajectory-only",
            scope_notice=reason,
            updated_at=time.time(),
        )
        atomic_json(policy_path(base, sid), value)
        return value
