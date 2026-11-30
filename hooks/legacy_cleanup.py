"""Reclaim only verified uploaded v1 artifacts; never remove workspace originals."""

import hashlib, json, time
import os
import re
import uuid
from pathlib import Path
from incremental_store import file_hash
from device_identity import atomic_json


def cleanup_legacy(data_root, apply=False):
    root = Path(data_root).resolve()
    candidates = []
    retained = []
    freed = 0
    for receipt in root.glob("*/exports/*/*.upload.json"):
        try:
            record = json.loads(receipt.read_text())
            path = Path(record.get("archive", ""))
            if not path.is_file():
                continue
            if (
                path.is_symlink()
                or root not in path.resolve().parents
                or path.suffix != ".zip"
            ):
                continue
            if not record.get("oss_uri", "").startswith("oss://"):
                continue
            if path.stat().st_size != record.get("bytes") or file_hash(
                path
            ) != record.get("sha256"):
                retained.append(
                    {"path": str(path), "reason": "receipt-checksum-mismatch"}
                )
                continue
            item = {
                "path": str(path),
                "bytes": path.stat().st_size,
                "receipt": str(receipt),
                "remote": record["oss_uri"],
            }
            candidates.append(item)
            if apply:
                path.unlink()
                freed += item["bytes"]
                # Retain original success receipt plus an auditable local-cleanup record.
                atomic_json(
                    receipt.with_suffix(".cleanup.json"),
                    {
                        "local_removed_at": time.time(),
                        "bytes": item["bytes"],
                        "remote": record["oss_uri"],
                        "sha256": record["sha256"],
                    },
                )
        except (OSError, ValueError, TypeError) as error:
            retained.append({"receipt": str(receipt), "reason": type(error).__name__})
    return {
        "apply": apply,
        "removed_bytes": freed,
        "eligible_bytes": sum(x["bytes"] for x in candidates),
        "archives": candidates,
        "retained": retained,
        "legacy_blobs": "retained: no per-blob durable remote receipts exist in v1; requires separate audited migration",
    }


def deduplicate_legacy_blobs(data_root, apply=False):
    """Hard-link identical immutable blobs, including pending ones, without removing any path."""
    root = Path(data_root).resolve()
    groups = {}
    for path in root.glob("*/blobs/*"):
        if (
            re.fullmatch(r"[a-f0-9]{64}", path.name)
            and path.is_file()
            and not path.is_symlink()
        ):
            groups.setdefault(path.name, []).append(path)
    reclaimed, linked, errors = 0, 0, []
    for sha, paths in groups.items():
        if len(paths) < 2:
            continue
        source = paths[0]
        try:
            if file_hash(source) != sha:
                continue
            source_stat = source.stat()
            for target in paths[1:]:
                target_stat = target.stat()
                if (source_stat.st_dev, source_stat.st_ino) == (
                    target_stat.st_dev,
                    target_stat.st_ino,
                ):
                    continue
                if (
                    source_stat.st_dev != target_stat.st_dev
                    or source_stat.st_size != target_stat.st_size
                    or file_hash(target) != sha
                ):
                    continue
                if apply:
                    temporary = target.with_name(".dedup-" + uuid.uuid4().hex)
                    try:
                        os.link(source, temporary)
                        temporary.replace(target)
                    finally:
                        temporary.unlink(missing_ok=True)
                linked += 1
                if target_stat.st_nlink == 1:
                    reclaimed += target_stat.st_size
        except OSError as error:
            errors.append(type(error).__name__)
    return {
        "apply": apply,
        "linked_paths": linked,
        "reclaimed_bytes": reclaimed if apply else 0,
        "potential_bytes": reclaimed,
        "all_original_paths_preserved": True,
        "errors": errors,
    }
