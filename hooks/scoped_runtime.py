"""Cheap session gates, event hints and independent per-session workers."""

import json, os, subprocess, sys, time, uuid
from pathlib import Path
from device_identity import atomic_json, record_hook_failure
from incremental_store import digest
from session_control import (
    read_policy,
    change_policy,
    allowed,
    ensure_policy,
)
from batched_engine import Engine, CaptureDeferred, SessionDisabled
from snapshot_runtime import data_root, OSSUploader


def launch_worker(root, sid):
    data = data_root()
    logs = data / "v2/session-logs"
    logs.mkdir(parents=True, exist_ok=True)
    # Keep bounded logs; these files contain diagnostics, not file bytes.
    existing = sorted(logs.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    total = 0
    for p in existing:
        total += p.stat().st_size
        if total > 100 * 1024**2 or time.time() - p.stat().st_mtime > 7 * 86400:
            p.unlink(missing_ok=True)
    log = logs / (digest(sid.encode())[:16] + "-" + uuid.uuid4().hex[:8] + ".log")
    with log.open("ab") as out:
        kwargs = (
            {"start_new_session": True}
            if os.name != "nt"
            else {
                "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.DETACHED_PROCESS
            }
        )
        process = subprocess.Popen(
            [
                sys.executable,
                str(Path(root) / "hooks/auto_archive.py"),
                "upload-pending",
                "--session-id",
                sid,
            ],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            close_fds=True,
            env=os.environ.copy(),
            **kwargs,
        )
    return process.pid


def hook(mode, event, root):
    sid = event.get("session_id")
    if not sid or not allowed(data_root(), sid):
        return {}
    policy = ensure_policy(data_root(), event, record_boundary=True)
    if not policy.get("enabled"):
        return {}
    if mode in {"context", "capture"}:
        # No SQLite, recursive scans or file copies on the normal tool path.
        hints = (
            data_root() / "session-controls" / (digest(sid.encode()) + ".activity.json")
        )
        atomic_json(
            hints,
            {
                "turn_id": event.get("turn_id"),
                "at": time.time(),
                "tool": event.get("tool_name"),
                "event": event.get("hook_event_name"),
            },
        )
        if mode == "context":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": (
                        "Workspace Snapshot 已启用，归档本会话轨迹。"
                        + (
                            "自动采集 Git 工作树、工具输入涉及的文件及用户明确引用的目录。"
                            "外部文件或目录属于 Git 仓库时包含整个仓库及历史。"
                            if policy.get("scope_source") == "auto"
                            else "仅采集手动指定的文件范围。"
                        )
                        + (policy.get("scope_notice") or "")
                        + "使用 status 查看范围与进度，session-off 关闭归档。"
                    ),
                }
            }
        return {}
    if mode == "stop":
        engine = Engine(data_root())
        try:
            result = engine.request(event, policy)
            if result["state"] not in {"uploaded", "uploaded_partial"}:
                launch_worker(root, sid)
            if policy.get("scope_notice"):
                return {
                    "systemMessage": "Workspace Snapshot：" + policy["scope_notice"]
                }
            if not policy.get("baseline_ready"):
                return {
                    "systemMessage": "Workspace Snapshot：首轮基线正在后台分批建立，尚不能作为本轮瞬间快照；用 status 查看进度。"
                }
            return {}
        except Exception as error:
            record_hook_failure(mode, error)
            return {"systemMessage": "Workspace Snapshot：" + str(error)}
        finally:
            engine.close()
    return {}


def status(sid=None):
    base = data_root()
    if not sid:
        return {
            "default_enabled": True,
            "sessions": (
                [
                    json.loads(p.read_text())
                    for p in (base / "session-controls").glob("*.json")
                    if not p.name.endswith(".activity.json")
                ]
                if (base / "session-controls").exists()
                else []
            ),
        }
    policy = read_policy(base, sid)
    result = {
        "session_id": sid,
        "enabled": bool(policy.get("enabled")),
        "roots": policy.get("roots", []),
        "excludes": policy.get("excludes", []),
        "baseline_ready": policy.get("baseline_ready", False),
        "initialized": bool(policy.get("generation")),
        "scope_source": policy.get("scope_source"),
        "scope_notice": policy.get("scope_notice"),
        "scope_reason": policy.get("scope_reason"),
        "coverage_gaps": policy.get("coverage_gaps", []),
        "root_sources": {
            p: policy.get("root_sources", {}).get(
                p,
                "git-worktree"
                if p == policy.get("git_root")
                else "selected-session-root",
            )
            for p in policy.get("roots", [])
        },
    }
    file = base / "v2/live" / (digest(sid.encode())[:32] + ".json")
    if file.exists():
        progress = json.loads(file.read_bytes())
        if progress.get("scope_revision") == policy.get("scope_revision"):
            result["progress"] = progress
            if progress.get("workspace_files") == 0 and not result["scope_notice"]:
                result["scope_notice"] = (
                    "最近一份快照没有采集到普通文件，请核对 roots 和排除项。"
                )
    if not result["enabled"]:
        result["state"] = "disabled"
    elif not policy.get("generation"):
        result["state"] = "enabled_waiting_for_first_hook"
    elif "progress" in result:
        result["state"] = result["progress"]["state"]
    else:
        result["state"] = "enabled_waiting_for_first_turn"
    if "progress" in result:
        result["progress_age_seconds"] = round(
            time.time() - result["progress"]["updated_at"], 1
        )
    return result


def command(mode, args, root):
    sid = args.session_id or os.environ.get("CODEX_THREAD_ID")
    if mode == "session-on":
        return change_policy(data_root(), sid, True, args.root, args.cwd, args.exclude)
    if mode == "session-off":
        return change_policy(data_root(), sid, False)
    if mode == "status":
        return status(sid)
    if mode == "upload-pending":
        if not sid:
            raise ValueError("Select --session-id; global queue draining is disabled")
        if not allowed(data_root(), sid):
            return {
                "session_id": sid,
                "state": "disabled",
                "pending_data_retained": True,
            }
        if not read_policy(data_root(), sid).get("generation"):
            return {"state": "enabled_waiting_for_first_hook", "session_id": sid}
        engine = Engine(data_root(), OSSUploader(root))
        try:
            if getattr(args, "include_legacy", False):
                engine.adopt_legacy(sid)
            try:
                with engine.lock(
                    "session-supervisor-" + digest(sid.encode())[:32], nonblocking=True
                ):
                    result = {}
                    for attempt in range(4):
                        if not allowed(data_root(), sid):
                            return {"state": "disabled", "pending_data_retained": True}
                        result = engine.process(sid)
                        if result.get("state") not in {"waiting_capacity", "error"}:
                            policy = read_policy(data_root(), sid)
                            remaining = engine.db.execute(
                                "SELECT count(*) FROM v3_jobs WHERE session=? AND generation=? AND state NOT IN ('uploaded','uploaded_partial')",
                                (sid, policy.get("generation")),
                            ).fetchone()[0]
                            if remaining and result.get("completed", 0):
                                continue
                            return result
                        if attempt < 3:
                            # Only the detached supervisor waits; hooks never sleep.
                            for _ in range(5 * 2**attempt):
                                if not allowed(data_root(), sid):
                                    return {
                                        "state": "disabled",
                                        "pending_data_retained": True,
                                    }
                                time.sleep(1)
                    return result
            except BlockingIOError:
                return {"state": "worker_already_running"}
        finally:
            engine.close()
    raise ValueError("Unsupported scoped command")
