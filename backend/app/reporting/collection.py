"""Read-only compatible artifact collection. No provider or verification execution."""

from app.document_processing.common import DocumentError
from app.schemas.reports import ReportLimitation
from app.storage.corrections import CorrectionStore
from app.storage.evidence import EvidenceStore
from app.storage.graphs import GraphStore
from app.storage.investigations import InvestigationStore
from app.storage.simulations import SimulationStore
from app.storage.verifications import VerificationStore


def collect(request, documents, intelligence):
    parsed = documents.get(request.document_id)
    doc = parsed.content
    if doc.fingerprint != request.document_fingerprint:
        raise DocumentError("report_source_mismatch", "Report document fingerprint differs.", 409)
    result = dict(
        parsed=parsed,
        analysis=None,
        investigation=None,
        graph=None,
        formal=[],
        simulations=[],
        passports=[],
        corrections=[],
        limitations=[],
    )

    def load(identity, getter, compatible):
        try:
            value = getter(identity)
            if not compatible(value):
                raise ValueError("Incompatible report input")
            return value
        except (DocumentError, ValueError, TypeError, KeyError):
            result["limitations"].append(
                ReportLimitation(
                    code="unavailable_or_incompatible",
                    artifact_id=identity,
                    message="Артефакт недоступен, устарел или несовместим и исключен из сводки.",
                )
            )
            return None

    if request.investigation_id:
        investigation = load(
            request.investigation_id,
            InvestigationStore(intelligence).get,
            lambda x: (
                x.document_id == doc.document_id and x.document_fingerprint == doc.fingerprint
            ),
        )
        result["investigation"] = investigation
        if investigation:
            result["analysis"] = investigation.analysis
    if request.analysis_id:
        analysis = load(
            request.analysis_id,
            intelligence.get,
            lambda x: (
                x.request.document_id == doc.document_id
                and x.document_fingerprint == doc.fingerprint
                and x.parser_version == doc.parser_version
            ),
        )
        if analysis and result["analysis"] and analysis != result["analysis"]:
            raise DocumentError(
                "report_context_conflict", "Analysis and investigation differ.", 409
            )
        result["analysis"] = analysis or result["analysis"]
    analysis = result["analysis"]
    analysis_id = analysis.analysis_id if analysis else None
    synthetic = request.configuration.synthetic_demo or bool(
        analysis
        and (
            analysis.request.mode == "fixture"
            or any(r.extraction_method == "fixture_replay" for r in analysis.requirements)
        )
    )
    if request.graph_id:
        result["graph"] = load(
            request.graph_id,
            GraphStore(intelligence, documents).get,
            lambda x: (
                x.metadata.document_id == doc.document_id
                and x.metadata.document_fingerprint == doc.fingerprint
                and (not x.metadata.analysis_id or x.metadata.analysis_id == analysis_id)
                and (synthetic or x.metadata.mode != "synthetic")
            ),
        )
    for identities, store, field, check in (
        (
            request.verification_ids,
            VerificationStore(intelligence, documents),
            "formal",
            lambda x: (
                x.request.document_id == doc.document_id
                and x.document_fingerprint == doc.fingerprint
                and (not x.request.analysis_id or x.request.analysis_id == analysis_id)
                and (synthetic or all(r.provenance.method != "synthetic" for r in x.request.rules))
                and (not x.request.graph_id or x.request.graph_id == request.graph_id)
                and (
                    not x.request.investigation_id
                    or x.request.investigation_id == request.investigation_id
                )
            ),
        ),
        (
            request.simulation_ids,
            SimulationStore(intelligence, documents),
            "simulations",
            lambda x: (
                x.scenario.rule_request.document_id == doc.document_id
                and x.scenario.rule_request.document_fingerprint == doc.fingerprint
                and (
                    not x.scenario.rule_request.analysis_id
                    or x.scenario.rule_request.analysis_id == analysis_id
                )
                and (synthetic or x.scenario.provenance.kind != "synthetic")
                and (
                    synthetic
                    or all(
                        r.provenance.method != "synthetic" for r in x.scenario.rule_request.rules
                    )
                )
                and (
                    not x.scenario.rule_request.graph_id
                    or x.scenario.rule_request.graph_id == request.graph_id
                )
            ),
        ),
    ):
        for identity in dict.fromkeys(identities):
            value = load(identity, store.get, check)
            if value:
                result[field].append(value)
    for identity in dict.fromkeys(request.evidence_run_ids):
        run = load(
            identity,
            EvidenceStore(intelligence, documents).get,
            lambda x: (
                x.request.document_id == doc.document_id
                and x.request.document_fingerprint == doc.fingerprint
                and (
                    x.request.analysis_id == analysis_id
                    or (
                        not x.request.analysis_id
                        and analysis
                        and all(any(f == p.finding for f in analysis.findings) for p in x.passports)
                    )
                )
                and (synthetic or x.request.mode != "fixture")
                and (
                    not x.request.graph_id
                    or bool(result["graph"] and result["graph"].graph_id == x.request.graph_id)
                )
            ),
        )
        if run:
            for passport in run.passports:
                if not any(p.finding_id == passport.finding_id for p in result["passports"]):
                    result["passports"].append(passport)
    for identity in dict.fromkeys(request.correction_ids):
        w = load(
            identity,
            CorrectionStore(intelligence).get,
            lambda x: (
                x.request.document_id == doc.document_id
                and x.request.document_fingerprint == doc.fingerprint
                and (not x.request.analysis_id or x.request.analysis_id == analysis_id)
                and (synthetic or x.request.provenance != "synthetic_fixture")
                and (not x.request.graph_id or x.request.graph_id == request.graph_id)
                and (not analysis or any(f == x.finding for f in analysis.findings))
            ),
        )
        if w:
            result["corrections"].append(w)
    result["synthetic"] = synthetic
    return result
