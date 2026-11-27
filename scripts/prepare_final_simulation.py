"""Register a fresh real synthetic SimPy execution in isolated Stage 13A stores."""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.api.workbench import archived  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.storage.documents import DocumentRepository  # noqa: E402
from app.storage.intelligence import IntelligenceStore  # noqa: E402
from app.storage.simulations import SimulationStore  # noqa: E402
from app.storage.verifications import VerificationStore  # noqa: E402


def main():
    bundle = archived("synthetic")
    raw = "".join(b.original_text for b in bundle.document.content.blocks).encode()
    assert hashlib.sha256(raw).hexdigest() == bundle.document.content.fingerprint
    settings = Settings(_env_file=None)
    documents = DocumentRepository(
        ROOT / "data/final-validation/documents", settings.document_limits
    )
    parsed = documents.ingest(raw, bundle.document.metadata.original_filename).document
    assert parsed.content.fingerprint == bundle.document.content.fingerprint
    intelligence = IntelligenceStore(
        ROOT / "data/final-validation/intelligence", settings.intelligence_limits
    )
    verification = VerificationStore(intelligence, documents).run(bundle.verifications[0].request)
    scenario = bundle.simulations[0].scenario.model_copy(deep=True)
    scenario.verification_id = verification.verification_id
    # Existing engine checks actual source/version/verification and creates a new execution.
    result = SimulationStore(intelligence, documents).run(scenario)
    pointer = {
        "document_id": parsed.content.document_id,
        "simulation_id": result.simulation_id,
        "verification_id": verification.verification_id,
        "provenance": "synthetic_fixture",
        "events": len(result.timeline.entries),
        "live_requests": 0,
    }
    (ROOT / "docs/artifacts/final-validation/local-simulation-fixture.json").write_text(
        json.dumps(pointer, indent=2), encoding="utf-8"
    )
    print(json.dumps(pointer))


if __name__ == "__main__":
    main()
