"""Portable archive selection must never admit an unverified packaged database."""

import hashlib
import json

import pytest
from app.document_processing.common import DocumentError
from app.storage.demo import latest_database


def test_portable_snapshot_hash_and_tamper_rejection(tmp_path):
    directory = tmp_path / "demo/latest"
    directory.mkdir(parents=True)
    path = directory / "intelligence.sqlite3"
    path.write_bytes(b"synthetic snapshot test")
    (directory / "snapshot-manifest.json").write_text(
        json.dumps({"database_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    )
    assert latest_database(tmp_path) == path
    path.write_bytes(b"changed synthetic snapshot")
    with pytest.raises(DocumentError, match="Compatible demo snapshot required"):
        latest_database(tmp_path)


def test_missing_portable_snapshot_is_rejected(tmp_path):
    with pytest.raises(DocumentError):
        latest_database(tmp_path)


def test_existing_development_archive_is_preserved(tmp_path):
    path = tmp_path / "data/intelligence/stage13b-workspace/full-v2t/intelligence.sqlite3"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"existing synthetic development store")
    assert latest_database(tmp_path) == path
