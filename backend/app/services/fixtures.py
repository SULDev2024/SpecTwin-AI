"""Explicit local synthetic replay. No network and no live-response cache writes."""

import json
from pathlib import Path

from app.services.gemini import InferenceError


def load_fixtures(root: Path, name: str, document_fingerprint: str):
    # Name is additionally constrained by AnalysisRequest. Resolve before touching disk.
    if not name or not name.replace("_", "").replace("-", "").isalnum():
        raise InferenceError("fixture_missing", "A safe fixture name is required.")
    root = Path(root).resolve()
    path = root / (name + ".json")
    if path.is_symlink() or path.resolve().parent != root or not path.is_file():
        raise InferenceError("fixture_missing", "Fixture set is unavailable.")
    if path.stat().st_size > 2_000_000:
        raise InferenceError("fixture_size", "Fixture set is too large.")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if (
            value["provenance"] != "synthetic_fixture"
            or value["document_fingerprint"] != document_fingerprint
        ):
            raise ValueError("fixture identity")
    except (KeyError, ValueError, OSError):
        raise InferenceError(
            "fixture_invalid", "Fixture set is malformed or does not match the document."
        )

    def replay(stage, payload):
        if stage not in value["responses"]:
            raise InferenceError("fixture_missing", "Fixture stage is missing.")
        return value["responses"][stage]

    return replay
