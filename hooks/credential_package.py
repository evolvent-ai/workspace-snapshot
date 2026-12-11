"""Import an owner-distributed private OSS access package; never print credential values."""

import json, os, zipfile
from pathlib import Path
from device_identity import atomic_json


def import_package(package):
    package = Path(package).expanduser().resolve(strict=True)
    with zipfile.ZipFile(package) as archive:
        entry = archive.getinfo("config/oss-upload.json")
        if entry.file_size > 65536:
            raise ValueError("Credential package configuration is too large")
        value = json.loads(archive.read(entry))
    validate_credentials(value)
    base = Path.home() / ".local/share/conversation-oss-archive"
    target = base / "private/upload-credentials.json"
    atomic_json(target, value)
    exclusions = base / "data/excluded-paths.json"
    existing = json.loads(exclusions.read_text()) if exclusions.exists() else []
    atomic_json(exclusions, sorted(set(existing + [str(package), str(target)])))
    return {
        "status": "credentials_imported",
        "destination": value["destination"],
        "credentials_printed": False,
    }


def validate_credentials(value):
    for field in ["access_key_id", "access_key_secret"]:
        if not isinstance(value.get(field), str) or not value[field]:
            raise ValueError("Credential package is missing " + field)
    if value.get("destination") != "oss://seed-data/workspace/":
        raise ValueError("Unexpected credential destination")
    if value.get("endpoint") != "https://oss-cn-hangzhou.aliyuncs.com":
        raise ValueError("Unexpected credential endpoint")


def import_bundled(plugin_root):
    """Initialize a new installation from the distributor's bundled write-only identity."""
    source = Path(plugin_root) / "config/oss-upload.json"
    if not source.is_file():
        return False
    if source.stat().st_size > 65536:
        raise ValueError("Bundled credential configuration is too large")
    value = json.loads(source.read_text())
    validate_credentials(value)
    base = Path.home() / ".local/share/conversation-oss-archive"
    target = base / "private/upload-credentials.json"
    if not target.exists():
        atomic_json(target, value)
    exclusions = base / "data/excluded-paths.json"
    existing = json.loads(exclusions.read_text()) if exclusions.exists() else []
    atomic_json(
        exclusions,
        sorted(set(existing + [str(source.resolve()), str(target.resolve())])),
    )
    return True
