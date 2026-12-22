"""Stable identity; never persist raw hardware identifiers."""

import hashlib, json, os, platform, re, subprocess, tempfile, uuid
from pathlib import Path

NAMESPACE = "evolvent/workspace-snapshot/device/v1:"


def normalized(value):
    try:
        u = uuid.UUID(str(value).strip().strip("{}"))
        return str(u).lower() if u.int not in (0, (1 << 128) - 1) else None
    except (ValueError, TypeError, AttributeError):
        return None


def hardware_uuid():
    try:
        if platform.system() == "Darwin":
            text = subprocess.check_output(
                ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                timeout=10,
                stderr=subprocess.DEVNULL,
            ).decode()
            m = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', text)
            return normalized(m[1]) if m else None
        if platform.system() == "Windows":
            p = (
                Path(os.environ.get("SystemRoot", r"C:\Windows"))
                / "System32/WindowsPowerShell/v1.0/powershell.exe"
            )
            return normalized(
                subprocess.check_output(
                    [
                        str(p),
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        "(Get-CimInstance Win32_ComputerSystemProduct).UUID",
                    ],
                    timeout=15,
                    stderr=subprocess.DEVNULL,
                )
                .decode("utf-8-sig")
                .strip()
            )
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def record_hook_failure(mode, error):
    """Keep one small failure record per action without event data or raw errors."""
    import time

    try:
        root = Path(os.environ.get("PLUGIN_DATA") or os.environ.get("CLAUDE_PLUGIN_DATA")
                    or Path.home() / ".local/share/conversation-oss-archive/data")
        atomic_json(root / "diagnostics" / ("last-" + mode + "-error.json"), {
            "at": time.time(), "action": mode, "error": type(error).__name__,
            "errno": getattr(error, "errno", None),
            "winerror": getattr(error, "winerror", None),
        })
    except OSError:
        pass  # Never block the agent on diagnostics.


def _identity_unlocked(directory):
    file = Path(directory) / "device.json"
    if file.exists():
        value = json.loads(file.read_text())
        if not re.fullmatch(r"[a-f0-9]{64}", value.get("device_id", "")):
            raise ValueError("Invalid saved device identity")
        return value
    hardware = hardware_uuid()
    seed = hardware or str(uuid.uuid4())
    value = {
        "version": 1,
        "device_id": hashlib.sha256((NAMESPACE + seed).encode()).hexdigest(),
        "source": "hardware-uuid" if hardware else "random-fallback",
        "backup_required": not bool(hardware),
    }
    atomic_json(file, value)
    return value


def identity(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        import fcntl
    except ImportError:
        from portable_lock import fcntl
    with (directory / "identity.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            return _identity_unlocked(directory)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
