"""Real directed multigraph, conservative traversal, deterministic exports."""

import json
from collections import Counter, deque

import networkx as nx
from app.document_processing.common import DocumentError, stable_id
from app.document_processing.evidence import validate_reference
from app.schemas.graphs import (
    RULES_VERSION,
    VERSION,
    GraphCoverage,
    GraphMetrics,
    GraphQueryResult,
    ImpactAnalysisResult,
    KnowledgeGraph,
    TraceabilityResult,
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

SYMMETRIC = {R.related, R.contradicts, R.duplicates}
REQUIREMENTS = {N.requirement, N.functional, N.non_functional, N.business_rule, N.constraint}


def graph_identity(metadata, nodes, edges):
    return stable_id(
        "graph",
        metadata.model_dump(mode="json"),
        [n.model_dump(mode="json") for n in sorted(nodes, key=lambda n: n.node_id)],
        [e.model_dump(mode="json") for e in sorted(edges, key=lambda e: e.edge_id)],
    )


class GraphEngine:
    def __init__(self, artifact: KnowledgeGraph, document):
        KnowledgeGraph.model_validate(artifact.model_dump(mode="json"))
        self.artifact, self.document = artifact, document
        self.graph = nx.MultiDiGraph()
        self._edge_ids = set()
        self._loading = True
        self._validated_refs = set()
        if (
            artifact.metadata.schema_version != VERSION
            or artifact.metadata.rules_version != RULES_VERSION
            or artifact.metadata.document_id != document.document_id
            or artifact.metadata.document_fingerprint != document.fingerprint
            or artifact.metadata.parser_version != document.parser_version
        ):
            raise ValueError("Incompatible graph or document version")
        for node in artifact.nodes:
            self.add_node(node)
        for edge in artifact.edges:
            self.add_edge(edge)
        if artifact.graph_id != graph_identity(artifact.metadata, artifact.nodes, artifact.edges):
            raise ValueError("Graph identity does not match substantive content")
        self._loading = False

    def _reference(self, ref):
        key = ref.model_dump_json()
        if key not in self._validated_refs:
            validate_reference(self.document, ref)
            self._validated_refs.add(key)

    def _sync(self):
        if not self._loading:
            self.artifact.nodes = sorted(
                (d["record"] for _, d in self.graph.nodes(data=True)), key=lambda n: n.node_id
            )
            self.artifact.edges = sorted(self.edges(), key=lambda e: e.edge_id)
            self.artifact.graph_id = graph_identity(
                self.artifact.metadata, self.artifact.nodes, self.artifact.edges
            )

    def add_node(self, node):
        if node.node_id in self.graph or node.document_id != self.document.document_id:
            raise ValueError("Duplicate node or cross-document node")
        if node.type != N.document and not node.sources:
            raise ValueError("Source evidence required")
        if (
            node.analysis_id != self.artifact.metadata.analysis_id
            or node.investigation_id != self.artifact.metadata.investigation_id
        ):
            raise ValueError("Node provenance does not match graph")
        for ref in node.sources:
            self._reference(ref)
        self.graph.add_node(node.node_id, record=node)
        self._sync()

    def add_edge(self, edge):
        if edge.source not in self.graph or edge.target not in self.graph:
            raise ValueError("Unknown edge endpoint")
        if edge.source == edge.target:
            raise ValueError("Self-loops unsupported")
        if edge.edge_id in self._edge_ids:
            raise ValueError("Duplicate edge identifier")
        if edge.type in SYMMETRIC and edge.source > edge.target:
            raise ValueError("Symmetric endpoints must be canonical")
        if any(
            d["record"].type == edge.type
            for d in self.graph.get_edge_data(edge.source, edge.target, default={}).values()
        ):
            raise ValueError("Duplicate typed relationship")
        a, b = self.node(edge.source), self.node(edge.target)
        allowed_targets = {
            R.supported: {N.evidence},
            R.tested: {N.acceptance},
            R.implemented: {N.api, N.component, N.data},
            R.finding: {N.finding},
            R.recommendation: {N.recommendation},
            R.clarification: {N.question},
        }
        if edge.type in allowed_targets and b.type not in allowed_targets[edge.type]:
            raise ValueError("Invalid relationship direction or target type")
        if edge.type == R.contains and a.type not in {N.document, N.section}:
            raise ValueError("Containment must originate from document structure")
        if edge.type == R.depends and (a.type not in REQUIREMENTS or b.type not in REQUIREMENTS):
            raise ValueError("Dependencies must connect requirement-class nodes")
        if edge.type == R.constrains and a.type not in {N.constraint, N.business_rule}:
            raise ValueError("Constraint must originate from constraint or business rule")
        provenance = edge.provenance
        if (
            provenance.analysis_id != self.artifact.metadata.analysis_id
            or provenance.investigation_id != self.artifact.metadata.investigation_id
        ):
            raise ValueError("Relationship provenance does not match graph")
        for ref in edge.provenance.sources:
            self._reference(ref)
        self.graph.add_edge(edge.source, edge.target, key=edge.edge_id, record=edge)
        self._edge_ids.add(edge.edge_id)
        self._sync()

    def edge(self, identity):
        for edge in self.edges():
            if edge.edge_id == identity:
                return edge
        raise DocumentError("edge_not_found", "Graph edge not found.", 404)

    def components(self):
        return sorted([sorted(c) for c in nx.weakly_connected_components(self.graph)])

    def integration_context(self, finding_id=None):
        """Source-grounded future solver/simulation inputs, never solver results."""
        findings = self.contradictions()
        if finding_id:
            findings = [f for f in findings if f.node_id == finding_id]
            if not findings:
                raise DocumentError("finding_not_found", "Potential conflict not found.", 404)
        affected = {
            e.source for e in self.edges([R.finding]) if e.target in {f.node_id for f in findings}
        }
        neighbors = set(affected)
        for e in self.artifact.edges:
            if e.type in {R.constrains, R.tested, R.implemented, R.related}:
                if e.source in affected:
                    neighbors.add(e.target)
                if e.target in affected:
                    neighbors.add(e.source)
        return {
            "candidate_conflict_sets": [f.model_dump(mode="json") for f in findings],
            "requirements_and_artifacts": [
                self.node(n).model_dump(mode="json") for n in sorted(neighbors)
            ],
            "relationships": [
                e.model_dump(mode="json")
                for e in self.artifact.edges
                if e.source in neighbors or e.target in neighbors
            ],
            "formal_verification": "not_performed",
            "simulation": "not_performed",
        }

    def node(self, identity):
        if identity not in self.graph:
            raise DocumentError("node_not_found", "Graph node not found.", 404)
        return self.graph.nodes[identity]["record"]

    def edges(self, types=()):
        return [
            d["record"]
            for _, _, d in self.graph.edges(data=True)
            if not types or d["record"].type in types
        ]

    def dependency_graph(self):
        graph = nx.DiGraph()
        graph.add_nodes_from(n.node_id for n in self.artifact.nodes if n.type in REQUIREMENTS)
        graph.add_edges_from((e.source, e.target) for e in self.edges([R.depends]))
        return graph

    def dependencies(self, identity):
        self.node(identity)
        graph = self.dependency_graph()
        if identity not in graph:
            return {"direct": [], "upstream": [], "downstream": [], "paths": {}, "cycles": []}
        upstream, downstream = nx.descendants(graph, identity), nx.ancestors(graph, identity)
        return {
            "direct": sorted(graph.successors(identity)),
            "upstream": sorted(upstream),
            "downstream": sorted(downstream),
            "paths": {n: nx.shortest_path(graph, identity, n) for n in sorted(upstream)},
            "cycles": [sorted(c) for c in nx.strongly_connected_components(graph) if len(c) > 1],
            "cycle_interpretation": "requires_review",
        }

    def query(self, query, *, impact=False, trace=False):
        self.node(query.node_id)
        paths, edge_paths, explanations, categories = {query.node_id: [query.node_id]}, {}, {}, {}
        queue = deque([(query.node_id, 0)])
        truncated = False
        # Incoming DEPENDS_ON propagates from prerequisite to dependent. Artifacts are terminal.
        while queue:
            current, depth = queue.popleft()
            if depth >= query.depth:
                continue
            incident = sorted(
                [
                    (v, d["record"], "outgoing")
                    for _, v, d in self.graph.out_edges(current, data=True)
                ]
                + [
                    (u, d["record"], "incoming")
                    for u, _, d in self.graph.in_edges(current, data=True)
                ],
                key=lambda item: (item[0], item[1].edge_id),
            )
            for target, edge, direction in incident:
                category, propagate = "contextual", True
                if trace and edge.type == R.contains and direction == "outgoing":
                    continue
                if trace and self.node(current).type in {N.document, N.section}:
                    if edge.type != R.contains or direction != "incoming":
                        continue
                if impact:
                    if edge.type == R.depends and direction == "incoming":
                        category = (
                            "explicit_dependency"
                            if edge.verification == V.explicit
                            else ("candidate_semantic")
                        )
                        if categories.get(current) == "candidate_semantic":
                            category = "candidate_semantic"
                    elif (
                        edge.type in {R.tested, R.implemented, R.finding, R.supported}
                        and direction == "outgoing"
                    ) or (edge.type == R.constrains and direction == "incoming"):
                        category, propagate = "contextual_artifact", False
                    elif edge.type in SYMMETRIC:
                        category, propagate = "candidate_semantic", False
                    else:
                        continue
                elif (
                    query.direction != "both"
                    and direction != query.direction
                    and edge.type not in SYMMETRIC
                ):
                    continue
                if query.relationship_types and edge.type not in query.relationship_types:
                    continue
                if target in paths:
                    continue
                if len(paths) - 1 >= query.limit:
                    truncated = True
                    continue
                paths[target] = paths[current] + [target]
                edge_paths[target] = edge_paths.get(current, []) + [edge.edge_id]
                explanations[target] = f"{direction} {edge.type}: {edge.provenance.rationale}"
                categories[target] = category
                if propagate:
                    queue.append((target, depth + 1))
        paths.pop(query.node_id)
        refs = {r.source_id: r for n in paths for r in self.node(n).sources}
        values = dict(
            node_ids=list(paths),
            paths=paths,
            edge_paths=edge_paths,
            sources=list(refs.values()),
            explanations=explanations,
            truncated=truncated,
            limitations=["Observed paths are not exhaustive semantic proof."],
        )
        if impact:
            grouped = {}
            for identity in paths:
                grouped.setdefault(self.node(identity).type.value, []).append(identity)
            return ImpactAnalysisResult(
                **values,
                categories=categories,
                nodes_by_type=grouped,
                direct_requirements=[
                    n for n, p in paths.items() if self.node(n).type in REQUIREMENTS and len(p) == 2
                ],
                indirect_requirements=[
                    n for n, p in paths.items() if self.node(n).type in REQUIREMENTS and len(p) > 2
                ],
            )
        return GraphQueryResult(**values)

    def traceability(self, query):
        return TraceabilityResult(**self.query(query, trace=True).model_dump())

    def contradictions(self):
        return [
            n
            for n in self.artifact.nodes
            if n.type == N.finding
            and n.payload.get("category")
            in {"contradiction", "acceptance_mismatch", "api_inconsistency"}
        ]

    def coverage(self):
        requirements = {n.node_id for n in self.artifact.nodes if n.type in REQUIREMENTS}
        criteria = {n.node_id for n in self.artifact.nodes if n.type == N.acceptance}
        tested = self.edges([R.tested])
        confirmed = {e.source for e in tested if e.verification == V.explicit} & requirements
        candidate = ({e.source for e in tested} & requirements) - confirmed
        linked = {e.target for e in tested}
        source_linked = {e.source for e in self.edges([R.supported])} & requirements
        return GraphCoverage(
            denominator=len(requirements),
            confirmed=sorted(confirmed),
            candidate=sorted(candidate),
            without_observed_links=sorted(requirements - confirmed - candidate),
            orphan_acceptance_criteria=sorted(criteria - linked),
            unresolved_references=self.artifact.validation,
            confirmed_ratio=len(confirmed) / len(requirements) if requirements else None,
            source_linked_ratio=len(source_linked) / len(requirements) if requirements else None,
            limitations=self.artifact.metadata.limitations
            + [
                "Denominator excludes acceptance/API/data nodes; document candidates included.",
                "Linked criteria do not establish sufficient or correct tests.",
            ],
        )

    def metrics(self):
        coverage = self.coverage()
        dependency = self.dependency_graph()
        return GraphMetrics(
            total_nodes=self.graph.number_of_nodes(),
            total_edges=self.graph.number_of_edges(),
            nodes_by_type=dict(Counter(n.type.value for n in self.artifact.nodes)),
            edges_by_type=dict(Counter(e.type.value for e in self.artifact.edges)),
            relationships_by_method=dict(Counter(e.provenance.method for e in self.artifact.edges)),
            relationships_by_verification=dict(
                Counter(e.verification for e in self.artifact.edges)
            ),
            explicit_relationships=sum(e.verification == V.explicit for e in self.artifact.edges),
            inferred_relationships=sum(
                e.provenance.method == "deterministic" or e.verification == V.candidate
                for e in self.artifact.edges
            ),
            source_validated_relationships=sum(
                e.verification != V.candidate for e in self.artifact.edges
            ),
            unverified_candidate_relationships=sum(
                e.verification == V.candidate for e in self.artifact.edges
            ),
            potential_contradictions=len(self.contradictions()),
            connected_components=nx.number_weakly_connected_components(self.graph),
            isolated_requirements=sum(dependency.degree(n) == 0 for n in dependency),
            dependency_cycle_components=sum(
                len(c) > 1 for c in nx.strongly_connected_components(dependency)
            ),
            traceability_coverage=coverage.source_linked_ratio,
            acceptance_linkage_coverage=coverage.confirmed_ratio,
        )

    def export(self, format="json"):
        if format == "json":
            return self.artifact.model_dump(mode="json")
        if format == "react_flow":
            return {
                "metadata": self.artifact.metadata.model_dump(mode="json"),
                "nodes": [
                    {
                        "id": n.node_id,
                        "type": n.type.value,
                        "position": {"x": (i % 8) * 260, "y": (i // 8) * 140},
                        "data": n.model_dump(mode="json"),
                    }
                    for i, n in enumerate(self.artifact.nodes)
                ],
                "edges": [
                    {
                        "id": e.edge_id,
                        "source": e.source,
                        "target": e.target,
                        "data": e.model_dump(mode="json"),
                    }
                    for e in self.artifact.edges
                ],
            }
        graph = nx.MultiDiGraph()
        graph.graph["metadata"] = json.dumps(self.artifact.metadata.model_dump(mode="json"))
        graph.graph["graph_id"] = self.artifact.graph_id
        for n in self.artifact.nodes:
            graph.add_node(n.node_id, record=json.dumps(n.model_dump(mode="json")))
        for e in self.artifact.edges:
            graph.add_edge(
                e.source, e.target, key=e.edge_id, record=json.dumps(e.model_dump(mode="json"))
            )
        if format == "node_link":
            return nx.node_link_data(graph, edges="edges")
        if format == "graphml":
            return "\n".join(nx.generate_graphml(graph))
        raise ValueError("Unsupported export format")
