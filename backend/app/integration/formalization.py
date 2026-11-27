"""Batched semantic-to-formal candidates through the existing quota/cache service.

No live mode is accepted here. Admission is the unchanged Stage 6 validator.
"""

import re

from app.document_processing.common import DocumentError, stable_id
from app.integration.formalization_prompts import VERSION, metadata
from app.schemas.formal import FormalRule, VerificationRequest
from app.schemas.integration import FormalizationResponse, FormalizationRun
from app.schemas.intelligence import AnalysisRequest
from app.services.gemini import InferenceError, cache_identity
from app.storage.integration import IntegrationStore
from app.storage.intelligence import canonical_hash
from app.verification.validation import validate


def eligibility(analysis):
    result = []
    for requirement in analysis.requirements:
        findings = [f for f in analysis.findings if requirement.requirement_id in f.requirement_ids]
        categories = {
            f.category.value if hasattr(f.category, "value") else f.category for f in findings
        }
        numerical = bool(
            re.search(r"\d|\btrue\b|\bfalse\b|FORMAL", requirement.original_source_text, re.I)
        )
        suitable = bool(
            categories
            & {"contradiction", "acceptance_mismatch", "logic_conflict", "numerical_inconsistency"}
        ) or (numerical and not categories)
        editorial = bool(categories) and categories <= {
            "ambiguity",
            "missing_information",
            "terminology",
            "unverifiable",
            "overspecification",
        }
        if editorial:
            suitable = False
        result.append(
            {
                "requirement_id": requirement.requirement_id,
                "eligible": suitable,
                "finding_ids": [f.finding_id for f in findings],
                "reason": "supported_constraint_candidate_requires_validated_model"
                if suitable
                else "insufficient_or_nonformal_semantics_human_clarification_required",
                "semantic_correctness_established": False,
            }
        )
    return result


def payload_for(analysis, ids):
    return {
        "version": VERSION,
        "requirements": [
            r.model_dump(mode="json") for r in analysis.requirements if r.requirement_id in ids
        ],
        "findings": [
            f.model_dump(mode="json")
            for f in analysis.findings
            if set(f.requirement_ids) & set(ids)
        ],
        "qualification": (
            "Only original evidence is authoritative; missing "
            "scope/units/exceptions must remain unsupported."
        ),
    }


class FormalizationService:
    def __init__(self, documents, intelligence, gemini):
        self.documents, self.intelligence, self.gemini = documents, intelligence, gemini
        self.store = IntegrationStore(intelligence)

    def run(
        self,
        analysis,
        *,
        mode="cache_only",
        graph=None,
        batch_size=4,
        allow_assumptions=False,
        force_ids=None,
    ):
        if mode not in {"cache_only", "fixture"}:
            raise DocumentError(
                "stage13a_live_disabled", "Formalization is offline/cache-only.", 403
            )
        if mode == "fixture" and self.gemini.settings.app_env == "production":
            raise DocumentError("fixture_disabled", "Synthetic execution is development-only.", 403)
        if not 1 <= batch_size <= 8:
            raise DocumentError("formalization_batch_limit", "Batch size is 1..8.", 422)
        document = self.documents.get(analysis.request.document_id).content
        if (
            document.fingerprint != analysis.document_fingerprint
            or document.parser_version != analysis.parser_version
        ):
            raise DocumentError("formalization_context_mismatch", "Analysis source differs.", 409)
        synthetic = analysis.request.mode == "fixture"
        if synthetic != (mode == "fixture"):
            raise DocumentError(
                "formalization_provenance",
                "Synthetic responses cannot populate genuine caches.",
                409,
            )
        inventory = eligibility(analysis)
        ids = [row["requirement_id"] for row in inventory if row["eligible"]]
        if force_ids is not None:
            # Explicit test/model-adapter scope, never infer official business policy.
            if not synthetic or not set(force_ids) <= set(ids):
                raise DocumentError(
                    "formalization_eligibility", "Explicit scope is not eligible.", 422
                )
            ids = list(force_ids)
        signature = canonical_hash(
            {
                "analysis": {
                    "id": analysis.analysis_id,
                    "requirements": [r.model_dump(mode="json") for r in analysis.requirements],
                    "findings": [f.model_dump(mode="json") for f in analysis.findings],
                },
                "prompt": metadata(),
                "model": self.gemini.settings.gemini_model,
                "max_output_tokens": self.gemini.limits.max_output_tokens,
                "thinking_budget": self.gemini.limits.thinking_budget,
                "version": VERSION,
                "schema": FormalizationResponse.model_json_schema(),
                "mode": mode,
                "graph": graph.graph_id if graph else None,
                "batch_size": batch_size,
                "allow_assumptions": allow_assumptions,
                "ids": ids,
            }
        )
        identity = stable_id("formalization", signature)
        try:
            run = self.store.get(identity, "formalization")
        except DocumentError as exc:
            if exc.code != "integration_not_found":
                raise
            run = FormalizationRun(
                formalization_id=identity,
                document_id=document.document_id,
                document_fingerprint=document.fingerprint,
                analysis_id=analysis.analysis_id,
                input_identity=signature,
                mode=mode,
                eligibility=inventory,
            )
        if run.status == "completed":
            return run
        run.status = "running"
        self.store.save(run)
        if not ids:
            run.status = "not_applicable"
            run.limitations = ["No supported formalization candidates; no inference requested."]
            return self.store.save(run)
        for offset in range(0, len(ids), batch_size):
            batch = ids[offset : offset + batch_size]
            payload = payload_for(analysis, batch)
            system, content, generation, estimate = self.gemini.prepare(
                "formalization_candidates", payload, FormalizationResponse, "ru"
            )
            if len(system) + len(content) > self.gemini.limits.max_input_characters:
                run.status = "partial"
                run.limitations.append("formalization_context_budget")
                break
            key = cache_identity(
                document,
                "formalization_candidates",
                payload,
                "ru",
                FormalizationResponse,
                self.gemini.settings.gemini_model,
                {"api_version": "v1beta", "parameters": generation},
            )
            if key in run.completed_batches:
                continue
            accepted = []
            unsupported = []
            rejected = []

            def checked(response):
                accepted.clear()
                unsupported.clear()
                rejected.clear()
                returned = {r.requirement_id for r in response.rules} | {
                    u.requirement_id for u in response.unsupported
                }
                if returned != set(batch) or (
                    {r.requirement_id for r in response.rules}
                    & {u.requirement_id for u in response.unsupported}
                ):
                    rejected.append({"code": "formalization_inventory_mismatch"})
                    return False
                candidates = []
                for rule in response.rules:
                    if (
                        rule.provenance.human_reviewed
                        or rule.provenance.method == "human"
                        or rule.status == "human_reviewed"
                    ):
                        rejected.append(
                            {
                                "code": "untrusted_human_review_declaration",
                                "requirement_id": rule.requirement_id,
                            }
                        )
                        continue
                    normalized = rule.model_dump(mode="json")
                    normalized["provenance"] = {
                        "method": "synthetic" if synthetic else "gemini_candidate",
                        "human_reviewed": False,
                        "description": "Candidate; interpretation unverified.",
                    }
                    candidates.append(FormalRule.model_validate(normalized))
                if not candidates and response.unsupported and not rejected:
                    unsupported.extend(response.unsupported)
                    return True
                request = VerificationRequest(
                    document_id=document.document_id,
                    document_fingerprint=document.fingerprint,
                    analysis_id=analysis.analysis_id,
                    graph_id=graph.graph_id if graph else None,
                    rules=candidates,
                    allow_assumptions=allow_assumptions,
                )
                admitted = validate(request, document, analysis=analysis, graph=graph)
                if admitted.compiler is not None and not admitted.issues and not rejected:
                    accepted.extend(admitted.rules)
                else:
                    rejected.extend(i.model_dump(mode="json") for i in admitted.issues)
                    if candidates and not rejected:
                        rejected.append({"code": "formalization_not_admitted"})
                unsupported.extend(response.unsupported)
                return not rejected

            try:
                response, metric = self.gemini.request(
                    document,
                    "formalization_candidates",
                    payload,
                    FormalizationResponse,
                    AnalysisRequest(
                        document_id=document.document_id,
                        mode=mode,
                        max_requests=0,
                        authorize_live=False,
                    ),
                    identity,
                    checked,
                )
                run.metrics.append(metric)
                run.rules.extend(
                    r for r in accepted if r.rule_id not in {x.rule_id for x in run.rules}
                )
                run.unsupported.extend(unsupported)
                run.rejected.extend(rejected)
                run.limitations.extend(response.limitations)
                if metric.status != "success" or rejected:
                    run.status = "partial"
                    self.store.save(run)
                    break
                run.completed_batches.append(key)
                self.store.save(run)
            except InferenceError as exc:
                if hasattr(exc, "metric"):
                    run.metrics.append(exc.metric)
                run.status = "partial"
                run.limitations.append("formalization_" + exc.category)
                self.store.save(run)
                break
        else:
            run.status = "completed" if run.rules else "unsupported"
        run.limitations = list(
            dict.fromkeys(
                run.limitations
                + [
                    (
                        "Source-grounded candidates are not human-approved or "
                        "live-validated semantic formalizations."
                    )
                ]
            )
        )
        return self.store.save(run)
