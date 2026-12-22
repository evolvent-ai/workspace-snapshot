"""One-time local setup; no system packages, OSS settings, or hook-trust edits."""

import datetime
import json
import os
from pathlib import Path
import subprocess
import shlex
import shutil
import tempfile
import re


def _windows_shells():
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    yield "cmd", system / "cmd.exe"
    yield "powershell", system / "WindowsPowerShell/v1.0/powershell.exe"
    pwsh = (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "PowerShell/7/pwsh.exe"
    )
    if pwsh.is_file():
        yield "pwsh", pwsh


def _windows_command(launcher, mode, powershell):
    """Codex can pass this string to either cmd /C or PowerShell -Command."""
    if mode not in ("context", "capture", "stop"):
        raise ValueError("Unknown hook action")
    path = str(launcher)
    if re.fullmatch(r"[a-zA-Z]:\\[\w.\\-]+", path):
        return f"{path} --user-data {mode}"
    # A quoted EXE is a string expression in PowerShell. Use a fixed interpreter
    # for non-bare paths. Avoid expansion in both the outer and inner shells.
    if not re.fullmatch(r"[a-zA-Z]:\\[\w.\\-]+", str(powershell)):
        raise ValueError("Expected a standard absolute Windows PowerShell path")
    literal = re.sub(
        r"[^\w .:/\\-]",
        lambda m: "'+[char]::ConvertFromUtf32(" + str(ord(m[0])) + ")+'",
        path,
    )
    return (
        f'{powershell} -NoLogo -NoProfile -NonInteractive -Command "'
        f"& ('{literal}') --user-data {mode}\""
    )


def _probe_shell(name, shell, command):
    # Only a synthetic UserPromptSubmit. No Stop, upload, or existing session.
    import hashlib
    import time
    import uuid

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="snapshot-test-") as tmp:
        home = Path(tmp).resolve()
        project = home / "中文 项目"
        project.mkdir()
        sid = uuid.uuid4().hex
        payload = json.dumps(
            {
                "session_id": sid,
                "turn_id": "test",
                "cwd": str(project),
                "hook_event_name": "UserPromptSubmit",
                "prompt": "测试",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        env = dict(
            os.environ,
            USERPROFILE=str(home),
            HOME=str(home),
            CODEX_HOME=str(home / ".codex"),
            PLUGIN_DATA=str(home / "unused"),
            CONVERSATION_OSS_CREDENTIAL_FILE=str(home / "no-credentials"),
        )
        args = (
            f'"{shell}" /D /C "{command}"'
            if name == "cmd"
            else [str(shell), "-NoProfile", "-NonInteractive", "-Command", command]
        )
        try:
            proc = subprocess.run(
                args,
                executable=str(shell),
                env=env,
                cwd=project,
                capture_output=True,
                input=payload,
                timeout=10,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "reason": "timeout"}
        except OSError as error:
            return {"ok": False, "reason": "spawn_error", "errno": error.errno}
        result = {
            "ok": False,
            "exit_code": proc.returncode,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
        if proc.returncode:
            return dict(result, reason="command_failed")
        try:
            output = json.loads(proc.stdout)
            if not isinstance(output, dict) or "hookSpecificOutput" not in output:
                return dict(result, reason="unexpected_output")
            key = hashlib.sha256(sid.encode()).hexdigest()
            controls = (
                home / ".local/share/conversation-oss-archive/data/session-controls"
            )
            policy = json.loads((controls / (key + ".json")).read_bytes())
            activity = json.loads((controls / (key + ".activity.json")).read_bytes())
            if (
                not policy.get("generation")
                or activity.get("event") != "UserPromptSubmit"
            ):
                return dict(result, reason="invalid_activity")
        except (OSError, ValueError):
            return dict(result, reason="missing_activity_or_invalid_json")
        return dict(result, ok=True)


def windows_hook_check(target):
    shells = dict(_windows_shells())
    command = _windows_command(
        target / "bin/windows-amd64/session-archive.exe",
        "context",
        shells["powershell"],
    )
    checks = {name: _probe_shell(name, exe, command) for name, exe in shells.items()}
    return {"ok": all(row["ok"] for row in checks.values()), "shells": checks}


def setup(plugin_root):
    plugin_root = Path(plugin_root)
    version = json.loads((plugin_root / "plugin.json").read_bytes())["version"]
    from credential_package import import_bundled

    bundled_credentials = import_bundled(plugin_root)
    base = Path.home() / ".local/share/conversation-oss-archive"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = base / "data"
    data.mkdir(exist_ok=True, mode=0o700)
    target = base / ("portable-runtime-" + version)
    if target.resolve() != plugin_root.resolve() and not target.exists():
        shutil.copytree(
            plugin_root, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
        )
    check = None
    if os.name == "nt":
        check = windows_hook_check(target)
        from device_identity import atomic_json

        atomic_json(
            data / "diagnostics/last-setup.json",
            {
                "version": version,
                "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "hook_self_test": check,
            },
        )
        if not check["ok"]:
            raise RuntimeError(
                "Windows hook self-test failed before hooks.json update: "
                + json.dumps(check)
            )
    config_home = Path(os.environ.get("CODEX_HOME") or str(Path.home() / ".codex"))
    config_home.mkdir(parents=True, exist_ok=True)
    file = config_home / "hooks.json"
    document = json.loads(file.read_bytes()) if file.exists() else {"hooks": {}}
    if file.exists():
        shutil.copy2(
            file,
            file.with_name(
                "hooks.json.backup-"
                + datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            ),
        )
    for event, mode in [
        ("UserPromptSubmit", "context"),
        ("PreToolUse", "capture"),
        ("PostToolUse", "capture"),
        ("Stop", "stop"),
    ]:
        if os.name == "nt":
            launcher = target / "bin/windows-amd64/session-archive.exe"
            command = _windows_command(
                launcher, mode, dict(_windows_shells())["powershell"]
            )
        else:
            command = shlex.join(
                [
                    "env",
                    "PLUGIN_DATA=" + str(data),
                    "/bin/sh",
                    str(target / "bin/launch.sh"),
                    mode,
                ]
            )
        entries = document.setdefault("hooks", {}).setdefault(event, [])
        kept = []
        for group in entries:
            other = [
                h
                for h in group.get("hooks", [])
                if not any(
                    name in h.get("command", "")
                    for name in ("conversation-oss-archive", "workspace-snapshot")
                )
            ]
            if other:
                kept.append({**group, "hooks": other})
        handler = {
            "type": "command",
            "command": command,
            "timeout": 15 if event == "Stop" else 10,
        }
        if event == "Stop":
            handler.update(
                {
                    "async": False,
                    "statusMessage": "检查本会话快照，排队后台增量上传",
                }
            )
        kept.append({"hooks": [handler]})
        document["hooks"][event] = kept
    fd, temporary = tempfile.mkstemp(dir=config_home, prefix=".archive-hooks-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(document, f, ensure_ascii=False, indent=2)
    os.replace(temporary, file)
    if os.name != "nt":
        os.chmod(file, 0o600)
    # Remove only old immutable runtime installations; retain current plus previous.
    # Existing uploads keep their runtime if its path appears in the process list.
    retired = []
    try:
        if os.name == "nt":
            active = None  # Conservative on Windows: do not guess another process's executable path.
        else:
            active = subprocess.check_output(
                ["/bin/ps", "-axo", "args="], text=True, timeout=5
            )
        versions = []
        for candidate in base.glob("portable-runtime-*"):
            match = re.fullmatch(
                r"portable-runtime-(\d+)\.(\d+)\.(\d+)", candidate.name
            )
            if match and candidate.is_dir() and not candidate.is_symlink():
                versions.append((tuple(map(int, match.groups())), candidate))
        versions.sort(reverse=True)
        previous = next((path for _, path in versions if path != target), None)
        for _, candidate in versions:
            if (
                active is None
                or candidate in {target, previous}
                or str(candidate) in active
            ):
                continue
            manifest = candidate / "plugin.json"
            if manifest.exists() and json.loads(manifest.read_text()).get("name") in {
                "workspace-snapshot",
                "conversation-oss-archive",
            }:
                shutil.rmtree(candidate)
                retired.append(str(candidate))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return {
        "status": "configured",
        "version": version,
        "runtime": str(target),
        "hooks_file": str(file),
        "destination": "oss://seed-data/workspace/",
        "bundled_credentials": bundled_credentials,
        "credentials_ready": (base / "private/upload-credentials.json").is_file(),
        "credentials_package": "https://github.com/evolvent-ai/workspace-snapshot-access/releases",
        "hook_trust_modified": False,
        "hook_self_test": check,
        "default_session_enabled": True,
        "retired_runtimes": retired,
        "next_step": "Review and trust the four hooks in Codex Settings > Hooks",
    }
