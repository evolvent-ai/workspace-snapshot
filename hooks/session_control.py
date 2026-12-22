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


def protected_root(path, private):
    return (
        path in {Path.home().resolve(), Path(path.anchor), private}
        or private in path.parents
        or path in private.parents
    )


def change_policy(base, sid, enabled, roots=None, cwd=None, exclude=None):
    if not sid:
        raise ValueError("session_id is required")
    with policy_lock(base, sid):
        return _change_policy(base, sid, enabled, roots, cwd, exclude)


def _change_policy(base, sid, enabled, roots=None, cwd=None, exclude=None):
    if not sid:
        raise ValueError("session_id is required")
    old = read_policy(base, sid)
    if enabled and not roots and exclude is None and old.get("scope_source") == "auto":
        if old.get("enabled"):
            return {k: v for k, v in old.items() if k != "trace_start"}
        # A resumed automatic session must not reuse file selections or trace
        # offsets across its opt-out boundary.
        value = {
            "session_id": sid,
            "enabled": True,
            "scope_source": "auto",
            "roots": [],
            "excludes": old.get("excludes", []),
            "updated_at": time.time(),
        }
    elif enabled:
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
            if protected_root(p, private):
                raise ValueError(
                    "Choose a bounded project/input directory outside plugin state"
                )
            selected.append(str(p))
        value = {
            **old,
            "session_id": sid,
            "enabled": True,
            "roots": sorted(set(selected)),
            "initialized": True,
            "scope_source": "manual",
            "scope_notice": None,
            "scope_reason": None,
            "root_sources": {},
            "git_root": None,
            "coverage_gaps": [],
            "excludes": exclude if exclude is not None else old.get("excludes", []),
            "updated_at": time.time(),
        }
        if (
            old.get("scope_source") != "manual"
            or sorted(set(selected)) != old.get("roots")
            or value["excludes"] != old.get("excludes", [])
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
        if value["generation"] != old.get("generation"):
            value["scope_revision"] = value["generation"]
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
        if (
            value.get("enabled")
            and value.get("generation") == job["generation"]
            and value.get("roots")
            and value.get("scope_revision")
            == json.loads(job["policy"]).get("scope_revision")
        ):
            value["baseline_ready"] = True
            atomic_json(policy_path(base, job["session"]), value)


def _path(raw):
    if not isinstance(raw, str) or not raw or not Path(raw).is_absolute():
        return None
    try:
        return Path(raw).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None


def _worktree(folder, private):
    if not folder or protected_root(folder, private):
        return None
    for parent in (folder, *folder.parents):
        try:
            if (parent / ".git").exists():
                return None if protected_root(parent, private) else str(parent)
        except OSError:
            break
    return None


def collect_sources(base, cwd, *, prompt=None, tool=None, args=None):
    """Use v0.6.1 path evidence, never tool output or arbitrary search directories."""
    from session_capture import discover, referenced_directories

    private = Path(base).resolve().parent
    paths = {}
    gaps = []
    # Missing cwd must not resolve relative references against the plugin process.
    folder = _path(cwd)
    current = str(folder) if folder and folder.is_dir() else None
    directories = referenced_directories(prompt, current) if prompt else []
    accesses = []
    if isinstance(tool, str) and tool:
        try:
            accesses, _, gaps = discover(tool, args, current)
        except (TypeError, ValueError, RuntimeError, OSError, AttributeError):
            gaps = ["unrecognized-tool-input"]
    candidates = [(x, "user-directory") for x in directories]
    candidates.extend((a["path"], "tool-file") for a in accesses)
    for raw, source in candidates:
        path = _path(raw)
        if not path or protected_root(path, private):
            continue
        if source == "tool-file" and not path.is_file():
            continue
        if source == "user-directory" and not path.is_dir():
            continue
        if path.name == "oss-upload.json" and path.parent.name == "config":
            continue
        # Never turn a tool argument naming a symlink into a recursive root.
        if Path(raw).is_symlink() or ".git" in path.parts:
            continue
        repo = _worktree(path if path.is_dir() else path.parent, private)
        if repo:
            paths[repo] = "git-worktree"
        else:
            paths[str(path)] = source
    return paths, gaps


def _update_scope(value, sources, gaps):
    # Keep session evidence separate from the current Hook's Git checkout.
    observed = dict(value.get("root_sources", {}))
    observed.update(sources)
    value["root_sources"] = observed
    value["coverage_gaps"] = sorted(set(value.get("coverage_gaps", [])) | set(gaps))
    choices = set(observed)
    if value.get("git_root"):
        choices.add(value["git_root"])
    paths = {Path(x) for x in choices}
    roots = sorted(str(p) for p in paths if paths.isdisjoint(p.parents))
    if roots != value.get("roots"):
        value["scope_revision"] = uuid.uuid4().hex
        if not roots or not value.get("roots"):
            value["baseline_ready"] = False
    value["roots"] = roots
    if roots:
        value.update(scope_notice=None, scope_reason=None)
    else:
        value.update(
            scope_reason="no_file_sources",
            baseline_ready=False,
            scope_notice="当前仅采集轨迹。尚未发现 Git 工作树、工具涉及的文件或用户明确引用的目录，后续 Hook 会继续识别。",
        )


def merge_trace_sources(base, policy, sources, gaps):
    """Merge only this job's evidence into its snapshot, not newer tool events."""
    if not sources and not gaps:
        return
    _update_scope(policy, sources, gaps)
    sid = policy["session_id"]
    with policy_lock(base, sid):
        live = read_policy(base, sid)
        if (
            live.get("enabled")
            and live.get("generation") == policy["generation"]
            and live.get("scope_source") == "auto"
        ):
            _update_scope(live, sources, gaps)
            if live["roots"] == policy["roots"]:
                policy["scope_revision"] = live.get("scope_revision")
            atomic_json(policy_path(base, sid), live)


def ensure_policy(base, event, *, record_boundary=False):
    """Select files from this session's Hooks without pre-registering a project."""
    sid = event["session_id"]
    with policy_lock(base, sid):
        value = read_policy(base, sid)
        if not value.get("enabled"):
            return value
        old = value.copy()
        now = time.time()
        if not value.get("generation"):
            value.update(
                generation=uuid.uuid4().hex,
                initialized=True,
                enabled_at=now,
                trace_start=None,
                baseline_ready=False,
            )
        roots = value.setdefault("roots", [])
        value.setdefault("excludes", [])
        # Legacy manual policies may have no source or a stale trajectory-only hint.
        source = value.get("scope_source")
        manual = source == "manual" or (
            source != "auto"
            and (
                bool(value["excludes"])
                or len(roots) > 1
                or (roots and source != "hook-cwd")
            )
        )
        if manual:
            value.update(scope_source="manual", scope_notice=None, scope_reason=None)
            if not roots or any(_path(raw) != Path(raw) for raw in roots):
                value.update(
                    scope_reason="root_unavailable",
                    scope_notice="指定路径无法访问或指向已改变，请检查 roots。",
                )
        else:
            if source != "auto" and old.get("generation"):
                # Preserve pending uploads, but do not rediscover paths from text
                # that predates this upgrade.
                trace = _path(event.get("transcript_path") or old.get("trace_path"))
                value["discovery_start"] = (
                    trace.stat().st_size if trace and trace.is_file() else None
                )
            if "discovery_start" in value and value["discovery_start"] is None:
                trace = _path(event.get("transcript_path"))
                if trace and trace.is_file():
                    value["discovery_start"] = trace.stat().st_size
            cwd = event.get("cwd")
            folder = _path(cwd)
            git_root = (
                _worktree(folder, Path(base).resolve().parent)
                if folder and folder.is_dir()
                else None
            )
            if git_root != value.get("git_root") or source != "auto":
                value["baseline_ready"] = False
                value["scope_revision"] = uuid.uuid4().hex
            value.update(scope_source="auto", git_root=git_root)
            sources, gaps = collect_sources(
                base,
                cwd,
                prompt=event.get("prompt")
                if event.get("hook_event_name") == "UserPromptSubmit"
                else None,
                tool=event.get("tool_name")
                if event.get("hook_event_name") in {"PreToolUse", "PostToolUse"}
                else None,
                args=event.get("tool_input", {}),
            )
            _update_scope(value, sources, gaps)
        if value != old:
            value["updated_at"] = now
            atomic_json(policy_path(base, sid), value)
        return _initialize_boundary(base, event) if record_boundary else value


def trace_sources(base, cwd, line):
    """Only user messages and tool calls in the new, enabled transcript interval."""
    try:
        record = json.loads(line)
    except ValueError:
        return cwd, {}, ["malformed-transcript-record"]
    if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
        return cwd, {}, []
    payload = record["payload"]
    if record.get("type") == "turn_context":
        return payload.get("cwd") or cwd, {}, []
    if record.get("type") != "response_item":
        return cwd, {}, []
    kind = payload.get("type")
    if kind == "message" and payload.get("role") == "user":
        content = payload.get("content", [])
        if not isinstance(content, (str, list)):
            return cwd, {}, ["unrecognized-user-content"]
        text = (
            content
            if isinstance(content, str)
            else "\n".join(
                item["text"]
                for item in (content or [])
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            )
        )
        return cwd, *collect_sources(base, cwd, prompt=text)
    if kind in {"function_call", "custom_tool_call"}:
        return cwd, *collect_sources(
            base,
            cwd,
            tool=payload.get("name"),
            args=payload.get("arguments", payload.get("input", {})),
        )
    return cwd, {}, []
