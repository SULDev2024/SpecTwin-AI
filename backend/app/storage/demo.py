"""Locate the original archive or the hash-verified, curated submission snapshot."""

import hashlib
import json

from app.document_processing.common import DocumentError


def latest_database(root):
    original = root / "data/intelligence/stage13b-workspace/full-v2t/intelligence.sqlite3"
    if original.is_file():
        return original
    directory = root / "demo/latest"
    path = directory / "intelligence.sqlite3"
    manifest = directory / "snapshot-manifest.json"
    if any(p.is_symlink() or p.is_junction() for p in (directory, path, manifest)):
        raise DocumentError("unsafe_demo_snapshot", "Demo snapshot links are forbidden.", 409)
    try:
        expected = json.loads(manifest.read_bytes())["database_sha256"]
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("Snapshot differs")
    except (OSError, ValueError, KeyError) as exc:
        raise DocumentError(
            "demo_snapshot_invalid", "Compatible demo snapshot required.", 409
        ) from exc
    return path
