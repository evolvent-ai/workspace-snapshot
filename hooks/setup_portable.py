"""One-time local setup; no system packages, OSS settings, or hook-trust edits."""

import datetime
import json
import os
from pathlib import Path
import shlex
import shutil
import tempfile
import re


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
            command = 'set "PLUGIN_DATA=%s" && "%s" %s' % (data, launcher, mode)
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
        kept = [
            group
            for group in entries
            if not any(
                any(
                    name in handler.get("command", "")
                    for name in ("conversation-oss-archive", "workspace-snapshot")
                )
                for handler in group.get("hooks", [])
            )
        ]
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
        import subprocess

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
        "default_session_enabled": True,
        "retired_runtimes": retired,
        "next_step": "Review and trust the four hooks in Codex Settings > Hooks",
    }
