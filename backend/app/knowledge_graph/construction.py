"""Stage 2/3/4 adapters. This module has no provider dependency or inference path."""

import re
from collections import defaultdict

from app.document_processing.common import stable_id
from app.knowledge_graph.engine import SYMMETRIC, GraphEngine, graph_identity
from app.schemas.graphs import (
    GraphEdge,
    GraphMetadata,
    GraphNode,
    GraphValidationIssue,
    KnowledgeGraph,
    RelationshipProvenance,
)
from app.schemas.graphs import (
    NodeType as N,
)
from app.schemas.graphs import (
    RelationshipType as R,
)
from app.schemas.graphs import (
    RelationshipVerificationStatus as V,
)
from app.storage.intelligence import canonical_hash

CATEGORIES = {
    "functional": N.functional,
    "non_functional": N.non_functional,
    "business_rule": N.business_rule,
    "acceptance_criterion": N.acceptance,
    "api": N.api,
    "data": N.data,
}


def build_graph(document, *, mode="document_only", analysis=None, investigation=None):
    if mode not in {"document_only", "validated_analysis", "investigation", "synthetic"}:
        raise ValueError("Unknown construction mode")
    if mode == "document_only" and (analysis or investigation):
        raise ValueError("Document-only mode cannot consume semantic inputs")
    if mode == "investigation" and investigation is None:
        raise ValueError("Existing investigation required")
    if investigation:
        if analysis is not None and analysis != investigation.analysis:
            raise ValueError("Conflicting analysis and investigation inputs")
        if investigation.schema_version != "4.0.0":
            raise ValueError("Unsupported investigation schema")
        analysis = investigation.analysis
    if mode == "validated_analysis" and analysis is None:
        raise ValueError("Existing validated analysis required")
    if analysis:
        if (
            analysis.request.document_id != document.document_id
            or analysis.document_fingerprint != document.fingerprint
            or analysis.parser_version != document.parser_version
            or analysis.schema_version != "3.0.2"
            or not analysis.requirements
            or analysis.status not in {"completed", "partial"}
        ):
            raise ValueError("Unavailable or incompatible semantic input")
        fixture = analysis.request.mode == "fixture" or any(
            r.extraction_method == "fixture_replay" for r in analysis.requirements
        )
        if fixture and mode != "synthetic":
            raise ValueError("Fixture inputs require synthetic mode")
    metadata = GraphMetadata(
        document_id=document.document_id,
        document_fingerprint=document.fingerprint,
        parser_version=document.parser_version,
        mode=mode,
        graph_version=canonical_hash(
            {
                "document": document.model_dump(mode="json"),
                "analysis": analysis.model_dump(mode="json") if analysis else None,
                "investigation": investigation.model_dump(mode="json") if investigation else None,
            }
        ),
        analysis_id=analysis.analysis_id if analysis else None,
        investigation_id=investigation.investigation_id if investigation else None,
        limitations=[
            "Source validity does not establish semantic correctness.",
            "No formal verification; no exhaustive semantic extraction.",
        ]
        + (
            ["Document-only nodes are Stage 2 candidates, not semantic requirements."]
            if analysis is None
            else analysis.limitations
        ),
        input_provenance={"synthetic": mode == "synthetic"},
    )
    if investigation:
        metadata.input_provenance["investigation"] = {
            k: investigation.model_dump(mode="json")[k]
            for k in (
                "revision",
                "contributions",
                "accepted_findings",
                "rejected_findings",
                "evidence_outcomes",
                "disagreements",
                "execution_provenance",
            )
        }
    elif analysis:
        metadata.input_provenance["rejected"] = [
            r.model_dump(mode="json") for r in analysis.rejected
        ]
    nodes, edges, issues = {}, {}, []

    def node(key, type, label, refs=(), text="", original=None, classification=None, payload=None):
        identity = stable_id("node", document.document_id, key)
        if identity in nodes:
            raise ValueError("Duplicate input identity")
        nodes[identity] = GraphNode(
            node_id=identity,
            document_id=document.document_id,
            type=type,
            label=label[:160],
            text=text,
            sources=list(refs),
            original_identifier=original,
            classification=classification,
            origin="synthetic"
            if mode == "synthetic"
            else (
                "gemini"
                if analysis and type not in {N.document, N.section, N.evidence}
                else "document"
            ),
            analysis_id=metadata.analysis_id,
            investigation_id=metadata.investigation_id,
            payload=payload or {},
        )
        return identity

    def edge(a, b, type, refs, rationale, method="document", status=V.explicit, finding=None):
        if a == b:
            return
        if type in SYMMETRIC:
            a, b = sorted((a, b))
        identity = stable_id("edge", a, b, type)
        if identity in edges:
            return
        edges[identity] = GraphEdge(
            edge_id=identity,
            source=a,
            target=b,
            type=type,
            verification=status,
            provenance=RelationshipProvenance(
                method="synthetic" if mode == "synthetic" else method,
                sources=list(refs),
                rationale=rationale,
                analysis_id=metadata.analysis_id,
                investigation_id=metadata.investigation_id,
                finding_id=finding,
                uncertainty=[] if status == V.explicit else ["Semantics unverified"],
            ),
        )

    root = node(document.document_id, N.document, "Source document")
    sections = {}
    for section in document.sections:
        sections[section.section_id] = node(
            section.section_id, N.section, section.title, [section.heading_source]
        )
    for section in document.sections:
        edge(
            sections.get(section.parent_id, root),
            sections[section.section_id],
            R.contains,
            [section.heading_source],
            "Recovered section hierarchy",
        )
    evidence = {}

    def support(identity, refs):
        for ref in refs:
            if ref.source_id not in evidence:
                evidence[ref.source_id] = node(
                    ref.source_id, N.evidence, ref.quote[:100], [ref], ref.quote
                )
                edge(
                    sections.get(ref.location.section_id, root),
                    evidence[ref.source_id],
                    R.contains,
                    [ref],
                    "Source block belongs to recovered section",
                )
            edge(identity, evidence[ref.source_id], R.supported, [ref], "Exact source reference")

    for block in document.blocks:
        support(sections.get(block.source.location.section_id, root), [block.source])
    requirements, originals = {}, defaultdict(list)
    records = analysis.requirements if analysis else document.requirements
    for record in records:
        if analysis:
            key, original, text = (
                record.requirement_id,
                record.original_identifier,
                record.statement,
            )
            refs = [e.reference for e in record.evidence]
            classification, type = (
                record.category.value,
                CATEGORIES.get(record.category, N.requirement),
            )
        else:
            key, original, text = record.candidate_id, record.explicit_id, record.original_text
            refs, classification, type = record.sources, record.classification, N.requirement
            # Prefix classifications remain explicitly deterministic candidates.
            if original and re.match(r"AC[-_ ]?\d", original, re.I):
                type = N.acceptance
        if not refs:
            raise ValueError("Requirement evidence required")
        identity = node(
            key,
            type,
            original or text,
            refs,
            text,
            original,
            classification,
            record.model_dump(mode="json"),
        )
        requirements[key] = identity
        if original:
            originals[original].append(identity)
        for parent in sorted({sections.get(ref.location.section_id, root) for ref in refs}):
            edge(parent, identity, R.contains, refs, "Requirement source location")
        support(identity, refs)
        if not analysis:
            nodes[identity].validation_status = "source_validated_candidate"
    for original, ids in originals.items():
        if len(ids) > 1:
            issues.append(
                GraphValidationIssue(
                    code="duplicate_original_identifier",
                    message=f"Ambiguous original identifier: {original}",
                )
            )
    # Identifier mention is REFERENCES; only an anchored explicit depends-on phrase is dependency.
    identifier_pattern = (
        re.compile(
            r"(?<![\w-])(?:"
            + "|".join(re.escape(k) for k in sorted(originals, key=lambda k: (-len(k), k)))
            + r")(?![\w-])"
        )
        if originals
        else None
    )
    for identity in requirements.values():
        source = nodes[identity]
        source_text = "\n".join(ref.quote for ref in source.sources)
        for mentioned in set(re.findall(r"\b(?:REQ|FR|NFR|BR|AC|API|DATA)-\d+\b", source_text)):
            if mentioned not in originals:
                issues.append(
                    GraphValidationIssue(
                        code="unresolved_reference",
                        item_id=identity,
                        message=f"No observed requirement for identifier: {mentioned}",
                    )
                )
        for original in sorted(
            set(identifier_pattern.findall(source_text)) if identifier_pattern else []
        ):
            targets = originals[original]
            if original == source.original_identifier:
                continue
            if len(targets) != 1:
                issues.append(
                    GraphValidationIssue(
                        code="ambiguous_reference",
                        item_id=identity,
                        message=f"Reference cannot resolve uniquely: {original}",
                    )
                )
                continue
            target = targets[0]
            edge(identity, target, R.references, source.sources, "Explicit identifier mention")
            if re.search(
                r"\bdepends\s+on\s+" + re.escape(original) + r"(?![\w-])", source_text, re.I
            ):
                edge(
                    identity,
                    target,
                    R.depends,
                    source.sources,
                    "Explicit English 'depends on IDENTIFIER' construction",
                )
            if source.type == N.acceptance and re.search(
                r"\btests\s+" + re.escape(original) + r"(?![\w-])", source_text, re.I
            ):
                edge(
                    target,
                    identity,
                    R.tested,
                    source.sources,
                    "Explicit acceptance criterion 'tests IDENTIFIER' construction",
                )
            if source.type in {N.api, N.data, N.component} and re.search(
                r"\bimplements\s+" + re.escape(original) + r"(?![\w-])", source_text, re.I
            ):
                edge(
                    target,
                    identity,
                    R.implemented,
                    source.sources,
                    "Explicit technical artifact 'implements IDENTIFIER' construction",
                )
            if source.type == N.business_rule and re.search(
                r"\bconstrains\s+" + re.escape(original) + r"(?![\w-])", source_text, re.I
            ):
                edge(
                    identity,
                    target,
                    R.constrains,
                    source.sources,
                    "Explicit business rule 'constrains IDENTIFIER' construction",
                )
    if analysis:
        for record in analysis.requirements:
            owner = requirements[record.requirement_id]
            refs = [e.reference for e in record.evidence]
            if record.actor:
                actor = node(
                    record.requirement_id + ":actor", N.actor, record.actor, refs, record.actor
                )
                edge(
                    owner,
                    actor,
                    R.related,
                    refs,
                    "Actor extracted in semantic requirement",
                    "gemini",
                    V.grounded,
                )
            for i, text in enumerate(record.constraints):
                constraint = node(
                    f"{record.requirement_id}:constraint:{i}", N.constraint, text, refs, text
                )
                edge(
                    constraint,
                    owner,
                    R.constrains,
                    refs,
                    "Extracted applicable constraint",
                    "gemini",
                    V.grounded,
                )
            for related in record.related_requirement_ids:
                if related not in requirements:
                    raise ValueError("Unknown semantic requirement relationship")
                edge(
                    requirements[record.requirement_id],
                    requirements[related],
                    R.related,
                    [e.reference for e in record.evidence],
                    "Extracted related requirement IDs",
                    "gemini",
                    V.grounded,
                )
                other = requirements[related]
                for artifact, requirement in ((owner, other), (other, owner)):
                    if nodes[requirement].type not in {
                        N.requirement,
                        N.functional,
                        N.non_functional,
                        N.business_rule,
                        N.constraint,
                    }:
                        continue
                    relationship = (
                        {N.acceptance: R.tested, N.api: R.implemented, N.data: R.implemented}
                    ).get(nodes[artifact].type)
                    if relationship:
                        edge(
                            requirement,
                            artifact,
                            relationship,
                            refs,
                            "Candidate artifact mapping from extracted related IDs and type",
                            "deterministic",
                            V.candidate,
                        )
        findings = (
            [a.finding for a in investigation.accepted_findings]
            if investigation
            else analysis.findings
        )
        for finding in findings:
            if finding.verification_status != "source_validated_semantics_unverified":
                raise ValueError("Rejected finding cannot create relationships")
            if any(r not in requirements for r in finding.requirement_ids):
                raise ValueError("Finding contains unknown requirements")
            refs = [e.reference for e in finding.evidence]
            if finding.category in {"contradiction", "acceptance_mismatch", "api_inconsistency"}:
                if len({(r.block_id, r.start, r.end) for r in refs}) < 2:
                    raise ValueError("Potential conflict needs distinct supporting spans")
            f = node(
                finding.finding_id,
                N.finding,
                finding.explanation,
                refs,
                finding.explanation,
                payload=finding.model_dump(mode="json"),
            )
            support(f, refs)
            for req in finding.requirement_ids:
                edge(
                    requirements[req],
                    f,
                    R.finding,
                    refs,
                    finding.explanation,
                    "accepted_finding",
                    V.grounded,
                    finding.finding_id,
                )
            # Finding node is a hyperedge preserving the complete affected set, never a clique.
            recommendation = node(
                finding.finding_id + ":recommendation",
                N.recommendation,
                finding.recommendation.text,
                refs,
                finding.recommendation.text,
            )
            edge(
                f,
                recommendation,
                R.recommendation,
                refs,
                "Original finding recommendation",
                "accepted_finding",
                V.grounded,
                finding.finding_id,
            )
        for i, question in enumerate(analysis.clarification_questions):
            if any(r not in requirements for r in question.requirement_ids):
                raise ValueError("Unknown clarification requirement")
            refs = [ref for r in question.requirement_ids for ref in nodes[requirements[r]].sources]
            if not refs:
                continue
            q = node(
                f"question:{i}:{question.text}", N.question, question.text, refs, question.text
            )
            for r in question.requirement_ids:
                edge(
                    requirements[r],
                    q,
                    R.clarification,
                    refs,
                    "Extracted clarification question",
                    "gemini",
                    V.grounded,
                )
    artifact = KnowledgeGraph(
        graph_id=graph_identity(metadata, list(nodes.values()), list(edges.values())),
        metadata=metadata,
        nodes=sorted(nodes.values(), key=lambda n: n.node_id),
        edges=sorted(edges.values(), key=lambda e: e.edge_id),
        validation=issues,
    )
    GraphEngine(artifact, document)
    return artifact
