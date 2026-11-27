"""Create one new, explicitly synthetic editable workspace for local browser validation."""

import hashlib
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.core.config import Settings  # noqa: E402
from app.corrections.engine import CorrectionService  # noqa: E402
from app.document_processing.cli import atomic_json  # noqa: E402
from app.document_processing.common import stable_id  # noqa: E402
from app.evidence_verification.fixtures import build  # noqa: E402
from app.schemas.corrections import CorrectionRequest  # noqa: E402
from app.schemas.evidence import EvidenceVerificationRequest, FindingIntake  # noqa: E402
from app.schemas.intelligence import EvidenceCitation  # noqa: E402
from app.services.intelligence import ground  # noqa: E402
from app.storage.documents import DocumentRepository  # noqa: E402
from app.storage.evidence import EvidenceStore  # noqa: E402
from app.storage.intelligence import IntelligenceStore  # noqa: E402


def main():
    base, old_request, _ = build("ambiguity")
    source = "".join(b.original_text for b in base.content.blocks).encode()
    if hashlib.sha256(source).hexdigest() != base.content.fingerprint:
        raise ValueError("Deterministic fixture source bytes differ")
    identity = uuid.uuid4().hex
    source += ("\n\n# SYNTHETIC browser validation run " + identity + "\n").encode()
    settings = Settings(_env_file=None)
    documents = DocumentRepository(
        ROOT / "data/final-validation/documents", settings.document_limits
    )
    parsed = documents.ingest(source, "synthetic-stage13a-" + identity[:8] + ".md").document
    store = IntelligenceStore(
        ROOT / "data/final-validation/intelligence", settings.intelligence_limits
    )
    finding = old_request.candidates[0].finding.model_copy(deep=True)
    finding.finding_id = stable_id("finding", "stage13a", identity)
    finding.requirement_ids = [r.candidate_id for r in parsed.content.requirements]
    finding.evidence = ground(
        parsed.content,
        [
            EvidenceCitation(
                source_id=r.sources[0].source_id, quote=r.sources[0].quote, match="exact"
            )
            for r in parsed.content.requirements
        ],
    )
    run = EvidenceStore(store, documents).run(
        EvidenceVerificationRequest(
            document_id=parsed.content.document_id,
            document_fingerprint=parsed.content.fingerprint,
            candidates=[FindingIntake(finding=finding)],
            mode="fixture",
            provenance="synthetic_fixture",
            author="stage13a-synthetic-validation",
        )
    )
    workspace = CorrectionService(documents, store).create(
        CorrectionRequest(
            document_id=parsed.content.document_id,
            document_fingerprint=parsed.content.fingerprint,
            finding_id=finding.finding_id,
            passport_id=run.passports[0].passport_id,
            provenance="synthetic_fixture",
            author="stage13a-synthetic-validation",
        )
    )
    pointer = dict(
        document_id=parsed.content.document_id,
        correction_id=workspace.correction_id,
        provenance="synthetic_fixture",
    )
    target = ROOT / "docs/artifacts/final-validation/mutation-fixture.json"
    atomic_json(target, json.dumps(pointer, indent=2))
    print(json.dumps(pointer))


if __name__ == "__main__":
    main()
