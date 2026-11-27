"""Thin input-to-report coordinator over the existing LangGraph and domain services."""

import uuid
from datetime import UTC, datetime
from time import perf_counter

from app.corrections.engine import CorrectionService
from app.document_processing.common import DocumentError, stable_id
from app.integration.coverage import coverage_inventory
from app.integration.formalization import FormalizationService
from app.integration.semantic import review_candidates
from app.knowledge_graph.construction import build_graph
from app.reporting.service import ReportService
from app.schemas.corrections import CorrectionRequest
from app.schemas.evidence import EvidenceClaim, EvidenceVerificationRequest
from app.schemas.formal import VerificationRequest
from app.schemas.integration import ExecutionPhase, IntegrationRun
from app.schemas.investigations import InvestigationRequest
from app.schemas.reports import ReportConfiguration, ReportRequest
from app.services.gemini import GeminiService
from app.services.investigations import InvestigationService
from app.simulation.integration import from_witness
from app.storage.corrections import CorrectionStore
from app.storage.evidence import EvidenceStore
from app.storage.graphs import GraphStore
from app.storage.integration import IntegrationStore
from app.storage.intelligence import canonical_hash
from app.storage.investigations import InvestigationStore
from app.storage.reports import ReportStore
from app.storage.simulations import SimulationStore
from app.storage.verifications import VerificationStore
from app.verification.formalization import formalize

PHASES = (
    "input_validation",
    "document_parsing",
    "source_indexing",
    "semantic_extraction",
    "individual_assessment",
    "global_consistency",
    "investigation_consolidation",
    "graph",
    "formalization",
    "verification",
    "simulation",
    "evidence",
    "corrections",
    "report",
    "manifest",
)


def forbidden_provider(**kwargs):
    raise RuntimeError("Stage 13A cannot construct a provider client")


class ExecutionService:
    def execute_phase(self, document_id, phase, *, output, client_factory=None, **gates):
        from app.integration.live_execution import LiveExecutionService

        return LiveExecutionService(
            self.documents, self.intelligence, self.settings, output, client_factory=client_factory
        ).execute(document_id, phase, **gates)

    def __init__(self, documents, intelligence, settings, *, gemini=None, formal_gemini=None):
        self.documents, self.intelligence, self.settings = documents, intelligence, settings
        self.gemini = gemini or GeminiService(
            settings, intelligence, client_factory=forbidden_provider
        )
        self.formal_gemini = formal_gemini or self.gemini
        self.store = IntegrationStore(intelligence)

    def execute(self, request, *, synthetic=False, parsed_now=False, parse_seconds=0):
        if request.authorize_live or request.max_requests:
            raise DocumentError(
                "stage13a_live_disabled", "Stage 13A authorizes zero provider attempts.", 403
            )
        if synthetic and self.settings.app_env == "production":
            raise DocumentError("fixture_disabled", "Synthetic execution is development-only.", 403)
        if request.mode == "existing" and not (request.analysis_id or request.investigation_id):
            raise DocumentError(
                "integration_input_required", "Existing analysis or investigation required.", 422
            )
        parsed = self.documents.get(request.document_id)
        document = parsed.content
        signature = canonical_hash(
            {
                "request": request.model_dump(mode="json", exclude={"resume_id"}),
                "document": document.fingerprint,
                "parser": document.parser_version,
                "version": "13a.1",
                "synthetic": synthetic,
            }
        )
        if request.resume_id:
            run = self.store.get(request.resume_id)
            if run.input_identity != signature:
                raise DocumentError(
                    "integration_resume_mismatch", "Inputs or versions differ.", 409
                )
            run.attempts += 1
        else:
            run = IntegrationRun(
                execution_id="execution_" + uuid.uuid4().hex,
                request=request,
                input_identity=signature,
                document_fingerprint=document.fingerprint,
                provenance="synthetic_fixture" if synthetic else "offline",
                phases=[ExecutionPhase(name=n) for n in PHASES],
            )
        with InvestigationStore(self.intelligence).lease(run.execution_id):
            if request.resume_id and self.store.get(request.resume_id).updated_at != run.updated_at:
                raise DocumentError("integration_conflict", "Execution changed before resume.", 409)
            try:
                return self._execute(run, document, synthetic, parsed_now, parse_seconds)
            except Exception as exc:
                run.status = "failed"
                run.errors.append(
                    {
                        "phase": "input_validation",
                        "code": exc.code
                        if isinstance(exc, DocumentError)
                        else "integration_failed",
                    }
                )
                run.updated_at = datetime.now(UTC)
                self.store.save(run)
                raise

    def _execute(self, run, document, synthetic, parsed_now, parse_seconds):
        started = perf_counter()
        run.status = "running"
        run.errors = []
        self.store.save(run)
        request = run.request

        def mark(name, status, ids=(), seconds=0, code=None):
            phase = next(p for p in run.phases if p.name == name)
            phase.status = status
            phase.artifact_ids = list(ids)
            phase.seconds = seconds
            phase.code = code
            if ids:
                run.artifacts[name] = list(ids)
            run.updated_at = datetime.now(UTC)
            self.store.save(run)

        def step(name, fn, signature=None, restore=None):
            phase = next(p for p in run.phases if p.name == name)
            before = perf_counter()
            if (
                restore
                and run.coverage.get("phase_inputs", {}).get(name) == signature
                and phase.artifact_ids
                and (
                    phase.status in {"completed", "cache_reused", "human_clarification_required"}
                    or (name == "simulation" and phase.status == "blocked")
                    or (
                        name == "evidence"
                        and phase.status == "partial"
                        and request.semantic_review == "skip"
                    )
                )
            ):
                try:
                    value = restore(phase.artifact_ids)
                    mark(
                        name,
                        "human_clarification_required"
                        if phase.status == "human_clarification_required"
                        else phase.status
                        if phase.status in {"blocked", "partial"}
                        else "cache_reused",
                        phase.artifact_ids,
                        perf_counter() - before,
                    )
                    return value
                except (DocumentError, ValueError, IndexError):
                    pass
            mark(name, "running")
            try:
                value, status, ids = fn()
                mark(name, status, ids, perf_counter() - before)
                if signature:
                    run.coverage.setdefault("phase_inputs", {})[name] = signature
                    self.store.save(run)
                return value
            except Exception as exc:
                code = exc.code if isinstance(exc, DocumentError) else "integration_phase_failed"
                run.errors.append({"phase": name, "code": code})
                mark(name, "failed", seconds=perf_counter() - before, code=code)
                return None

        mark("input_validation", "completed")
        mark(
            "document_parsing",
            "completed" if parsed_now else "cache_reused",
            [document.document_id],
            parse_seconds,
        )
        begin = perf_counter()
        run.coverage = coverage_inventory(document) | {
            "phase_inputs": run.coverage.get("phase_inputs", {})
        }
        mark("source_indexing", "completed", seconds=perf_counter() - begin)
        analysis = None
        investigation = None
        if request.mode == "cache_only":
            previous = run.artifacts.get("investigation_consolidation", [])
            investigation = step(
                "investigation_consolidation",
                lambda: self._investigate(request, synthetic, previous),
            )
            if investigation:
                analysis = investigation.analysis
        elif request.mode == "existing":
            if request.investigation_id:
                investigation = InvestigationStore(self.intelligence).get(request.investigation_id)
                analysis = investigation.analysis
                if request.analysis_id and request.analysis_id != analysis.analysis_id:
                    raise DocumentError(
                        "integration_context_mismatch", "Analysis/investigation differ.", 409
                    )
                mark(
                    "investigation_consolidation", "cache_reused", [investigation.investigation_id]
                )
            elif request.analysis_id:
                analysis = self.intelligence.get(request.analysis_id)
                mark("investigation_consolidation", "skipped", code="no_investigation_supplied")
        else:
            mark("investigation_consolidation", "skipped", code="document_only")
        if analysis and (
            analysis.request.document_id != document.document_id
            or analysis.document_fingerprint != document.fingerprint
            or analysis.parser_version != document.parser_version
        ):
            raise DocumentError(
                "integration_context_mismatch", "Analysis source/version differs.", 409
            )
        if analysis and (analysis.request.mode == "fixture") != synthetic:
            raise DocumentError(
                "integration_provenance_mismatch", "Synthetic and genuine analysis cannot mix.", 409
            )
        for phase, key in [
            ("semantic_extraction", "extraction"),
            ("individual_assessment", "individual"),
            ("global_consistency", "global"),
        ]:
            if analysis:
                complete = key in analysis.completed_steps
                status = (
                    ("cache_reused" if request.mode == "existing" else "completed")
                    if complete
                    else "partial"
                    if (
                        analysis.requirements
                        if key == "extraction"
                        else analysis.assessments
                        if key == "individual"
                        else analysis.coverage.global_source_ids
                    )
                    else "blocked"
                )
                mark(
                    phase,
                    status,
                    [analysis.analysis_id],
                    code=None if complete else "analysis_phase_incomplete",
                )
            else:
                mark(
                    phase,
                    "skipped" if request.mode == "document_only" else "blocked",
                    code="no_semantic_input",
                )
        if analysis:
            run.artifacts["analysis"] = [analysis.analysis_id]
        current = canonical_hash(
            {
                "fingerprint": document.fingerprint,
                "analysis": analysis.model_dump(
                    mode="json", exclude={"metrics", "created_at", "updated_at"}
                )
                if analysis
                else None,
                "investigation_id": investigation.investigation_id if investigation else None,
            }
        )
        gs = GraphStore(self.intelligence, self.documents)
        graph = step(
            "graph",
            lambda: (
                self._existing_graph(gs, request.graph_id, document, analysis)
                if request.graph_id
                else gs.save(
                    build_graph(
                        document,
                        mode="synthetic"
                        if synthetic
                        else "investigation"
                        if investigation and analysis.requirements
                        else "validated_analysis"
                        if analysis and analysis.requirements
                        else "document_only",
                        analysis=analysis if analysis and analysis.requirements else None,
                        investigation=investigation
                        if investigation and analysis.requirements
                        else None,
                    )
                ),
                "completed",
                [],
            ),
            current,
            lambda ids: gs.get(ids[0]),
        )
        if graph:
            mark(
                "graph",
                next(p.status for p in run.phases if p.name == "graph"),
                [graph.graph_id],
                next(p.seconds for p in run.phases if p.name == "graph"),
            )
        verification_request = request.verification
        if request.formalization == "cache_only" and analysis and analysis.requirements:
            formal = step("formalization", lambda: self._formalize(analysis, graph, synthetic))
            if formal and formal.rules and formal.status == "completed":
                verification_request = VerificationRequest(
                    document_id=document.document_id,
                    document_fingerprint=document.fingerprint,
                    analysis_id=analysis.analysis_id,
                    graph_id=graph.graph_id if graph else None,
                    rules=formal.rules,
                    unsupported_requirement_ids=[u.requirement_id for u in formal.unsupported],
                )
        elif verification_request:
            mark("formalization", "cache_reused", code="explicit_structured_model")
        else:
            verification_request = formalize(document)
            mark(
                "formalization",
                "completed" if verification_request.rules else "unsupported",
                code=None if verification_request.rules else "no_supported_formal_model",
            )
        verification = None
        vs = VerificationStore(self.intelligence, self.documents)
        if verification_request and verification_request.rules:
            if (
                verification_request.document_id != document.document_id
                or verification_request.document_fingerprint != document.fingerprint
                or (
                    verification_request.analysis_id
                    and (not analysis or verification_request.analysis_id != analysis.analysis_id)
                )
                or (
                    verification_request.graph_id
                    and (not graph or verification_request.graph_id != graph.graph_id)
                )
            ):
                mark("verification", "blocked", code="formal_source_mismatch")
            elif (
                any(r.provenance.method == "synthetic" for r in verification_request.rules)
                != synthetic
                and synthetic is False
            ):
                mark("verification", "blocked", code="formal_provenance_mismatch")
            else:
                verification = step(
                    "verification",
                    lambda: self._verify(vs, verification_request),
                    canonical_hash(verification_request.model_dump(mode="json")),
                    lambda ids: vs.get(ids[0]),
                )
        else:
            mark("verification", "unsupported", code="no_validated_formalization")
        simulation = None
        ss = SimulationStore(self.intelligence, self.documents)
        scenario = request.scenario
        if not scenario and verification and verification.conflicts:
            prepared = from_witness(verification)
            if prepared.scenario:
                scenario = prepared.scenario
            else:
                mark(
                    "simulation",
                    "unsupported",
                    code="witness_requires_explicit_state_or_transition_mapping",
                )
        if scenario:
            if (
                scenario.rule_request.document_id != document.document_id
                or scenario.rule_request.document_fingerprint != document.fingerprint
                or (
                    scenario.rule_request.analysis_id
                    and (not analysis or scenario.rule_request.analysis_id != analysis.analysis_id)
                )
                or (
                    scenario.rule_request.graph_id
                    and (not graph or scenario.rule_request.graph_id != graph.graph_id)
                )
                or (
                    not synthetic
                    and any(r.provenance.method == "synthetic" for r in scenario.rule_request.rules)
                )
            ):
                mark("simulation", "blocked", code="simulation_source_mismatch")
            else:
                simulation = step(
                    "simulation",
                    lambda: self._simulate(ss, scenario),
                    canonical_hash(scenario.model_dump(mode="json")),
                    lambda ids: ss.get(ids[0]),
                )
        elif not verification or not verification.conflicts:
            mark(
                "simulation",
                "not_applicable" if verification else "unsupported",
                code="no_executable_witness_or_scenario",
            )
        evidence = None
        es = EvidenceStore(self.intelligence, self.documents, self.gemini)
        if request.evidence_run_ids:
            evidence = step(
                "evidence",
                lambda: self._existing_evidence(es, request.evidence_run_ids, document, analysis),
            )
        elif analysis and analysis.findings:
            candidates = review_candidates(analysis, verification.rules if verification else [])
            for candidate in candidates:
                required = set(candidate.finding.requirement_ids)
                if verification and any(
                    set(w.core.requirement_ids) == required for w in verification.conflicts
                ):
                    candidate.claims.append(
                        EvidenceClaim(
                            claim_id=stable_id(
                                "claim", candidate.finding.finding_id, verification.input_identity
                            ),
                            kind="logical_conclusion",
                            assertion="incompatible_mandatory_outcomes",
                            text=(
                                "Submitted modeled consequences are incompatible at a recorded "
                                "solver trigger; interpretation remains unreviewed."
                            ),
                            requirement_ids=candidate.finding.requirement_ids,
                            source_ids=[e.reference.source_id for e in candidate.finding.evidence],
                        )
                    )
                if simulation and any(
                    {
                        r.requirement_id
                        for r in simulation.scenario.rule_request.rules
                        if r.rule_id in conflict.rule_ids
                    }
                    == required
                    for event in simulation.timeline.entries
                    for conflict in event.conflicts
                ):
                    candidate.claims.append(
                        EvidenceClaim(
                            claim_id=stable_id(
                                "claim", candidate.finding.finding_id, simulation.input_identity
                            ),
                            kind="simulated_outcome",
                            assertion="modeled_conflict",
                            text=(
                                "Conflict observed in the recorded modeled scenario, not bank "
                                "production behavior."
                            ),
                            requirement_ids=candidate.finding.requirement_ids,
                            source_ids=[e.reference.source_id for e in candidate.finding.evidence],
                        )
                    )
            er = EvidenceVerificationRequest(
                document_id=document.document_id,
                document_fingerprint=document.fingerprint,
                analysis_id=analysis.analysis_id,
                graph_id=graph.graph_id if graph else None,
                verification_ids=[verification.verification_id] if verification else [],
                simulation_ids=[simulation.simulation_id] if simulation else [],
                mode="fixture"
                if synthetic
                else "cache_only"
                if request.semantic_review == "cache_only"
                else "offline",
                max_requests=10 if request.semantic_review == "cache_only" and not synthetic else 0,
                candidates=candidates,
                provenance="synthetic_fixture" if synthetic else "existing_analysis",
                output_language="ru",
            )
            evidence = step(
                "evidence",
                lambda: self._evidence(es, er),
                canonical_hash(er.model_dump(mode="json")),
                lambda ids: es.get(ids[0]),
            )
        else:
            mark(
                "evidence",
                "not_applicable" if analysis and analysis.status == "completed" else "blocked",
                code="no_valid_finding_inventory",
            )
        corrections = []
        if request.correction_ids:
            corrections = (
                step(
                    "corrections",
                    lambda: self._existing_corrections(request.correction_ids, document, analysis),
                )
                or []
            )
        elif evidence and request.prepare_corrections:
            corrections = (
                step(
                    "corrections",
                    lambda: self._corrections(evidence, analysis, graph, synthetic),
                    canonical_hash(
                        {"evidence": evidence.run_id, "graph": graph.graph_id if graph else None}
                    ),
                    lambda ids: [CorrectionStore(self.intelligence).get(x) for x in ids],
                )
                or []
            )
        else:
            mark(
                "corrections",
                "skipped" if not request.prepare_corrections else "blocked",
                code="no_compatible_passports",
            )
        rr = ReportRequest(
            document_id=document.document_id,
            document_fingerprint=document.fingerprint,
            analysis_id=analysis.analysis_id if analysis else None,
            investigation_id=investigation.investigation_id if investigation else None,
            graph_id=graph.graph_id if graph else None,
            verification_ids=[verification.verification_id] if verification else [],
            simulation_ids=[simulation.simulation_id] if simulation else [],
            evidence_run_ids=[evidence.run_id] if evidence else [],
            correction_ids=[w.correction_id for w in corrections],
            configuration=ReportConfiguration(formats=request.formats, synthetic_demo=synthetic),
        )
        report = step(
            "report",
            lambda: self._report(rr, run),
            canonical_hash(rr.model_dump(mode="json")),
            lambda ids: ReportStore(self.intelligence.root / "reports").get(ids[0]),
        )
        phase_inputs = run.coverage.get("phase_inputs", {})
        run.coverage = {**coverage_inventory(document, analysis), "phase_inputs": phase_inputs}
        run.status = (
            "failed"
            if not report
            else "partial"
            if request.mode == "document_only"
            or not analysis
            or analysis.status != "completed"
            or any(
                p.status in {"failed", "blocked", "partial", "human_clarification_required"}
                for p in run.phases
                if p.name != "manifest"
            )
            else "completed"
        )
        mark("manifest", "completed", [run.execution_id])
        run.total_seconds = perf_counter() - started
        run.updated_at = datetime.now(UTC)
        return self.store.save(run)

    def _investigate(self, request, synthetic, previous):
        value = InvestigationService(self.documents, self.intelligence, self.gemini).run(
            InvestigationRequest(
                document_id=request.document_id,
                mode="fixture" if synthetic else "cache_only",
                max_requests=0,
                resume_id=previous[0] if previous else None,
            )
        )
        return (
            value,
            "completed" if value.status == "completed" else "partial",
            [value.investigation_id],
        )

    def _formalize(self, analysis, graph, synthetic):
        value = FormalizationService(self.documents, self.intelligence, self.formal_gemini).run(
            analysis, graph=graph, mode="fixture" if synthetic else "cache_only"
        )
        return value, value.status, [value.formalization_id]

    def _verify(self, store, request):
        value = store.run(request)
        return (
            value,
            "completed" if value.solver_status in {"sat", "unsat"} else "partial",
            [value.verification_id],
        )

    def _simulate(self, store, scenario):
        value = store.run(scenario)
        return (
            value,
            "blocked"
            if value.status == "blocked_by_unresolved_conflict"
            else "completed"
            if value.status == "completed"
            else "partial",
            [value.simulation_id],
        )

    def _evidence(self, store, request):
        value = store.run(request)
        return (
            value,
            "partial"
            if any(
                p.decision.status
                in {"verification_incomplete", "insufficient_evidence", "clarification_required"}
                or p.decision.dimensions.get("semantic_support")
                in {"not_run", "unavailable", "insufficient_evidence"}
                for p in value.passports
            )
            else "completed",
            [value.run_id],
        )

    def _corrections(self, evidence, analysis, graph, synthetic):
        service = CorrectionService(self.documents, self.intelligence)
        values = [
            service.create(
                CorrectionRequest(
                    document_id=evidence.request.document_id,
                    document_fingerprint=evidence.request.document_fingerprint,
                    analysis_id=analysis.analysis_id,
                    graph_id=graph.graph_id if graph else None,
                    finding_id=p.finding_id,
                    passport_id=p.passport_id,
                    provenance="synthetic_fixture" if synthetic else "existing_analysis",
                )
            )
            for p in evidence.passports
        ]
        return (
            values,
            "human_clarification_required"
            if any(w.status == "awaiting_clarification" for w in values)
            else "completed"
            if values
            else "not_applicable",
            [w.correction_id for w in values],
        )

    def _report(self, request, run):
        execution = {
            "mode": run.request.mode,
            "completed": [p.name for p in run.phases if p.status in {"completed", "cache_reused"}],
            "partial": [
                p.name
                for p in run.phases
                if p.status in {"partial", "blocked", "unsupported", "human_clarification_required"}
            ],
            "failed": [p.name for p in run.phases if p.status == "failed"],
        }
        value = ReportService(
            self.documents,
            self.intelligence,
            secrets=(self.settings.gemini_api_key.get_secret_value(),),
        ).generate(request, execution=execution)
        return (
            value,
            "completed"
            if value.manifest.report_status == "generated"
            else "partial"
            if value.manifest.output_files
            else "failed",
            [value.report.metadata.report_id],
        )

    def _existing_graph(self, store, identity, document, analysis):
        value = store.get(identity)
        if (
            value.metadata.document_id != document.document_id
            or value.metadata.document_fingerprint != document.fingerprint
            or value.metadata.analysis_id != (analysis.analysis_id if analysis else None)
        ):
            raise DocumentError(
                "integration_context_mismatch", "Stored graph context differs.", 409
            )
        return value

    def _existing_evidence(self, store, identities, document, analysis):
        if len(identities) != 1:
            raise DocumentError(
                "integration_evidence_scope", "Select one compatible evidence run.", 422
            )
        value = store.get(identities[0])
        if (
            value.request.document_id != document.document_id
            or value.request.document_fingerprint != document.fingerprint
            or value.request.analysis_id != (analysis.analysis_id if analysis else None)
        ):
            raise DocumentError(
                "integration_context_mismatch", "Stored evidence context differs.", 409
            )
        return value, "cache_reused", identities

    def _existing_corrections(self, identities, document, analysis):
        values = [CorrectionStore(self.intelligence).get(i) for i in identities]
        if any(
            w.request.document_id != document.document_id
            or w.request.document_fingerprint != document.fingerprint
            or w.request.analysis_id != (analysis.analysis_id if analysis else None)
            for w in values
        ):
            raise DocumentError("integration_context_mismatch", "Correction source differs.", 409)
        return (
            values,
            "human_clarification_required"
            if any(w.approval is None for w in values)
            else "cache_reused",
            identities,
        )
