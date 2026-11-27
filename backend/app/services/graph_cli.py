"""Offline graph commands, with no live flag or provider initialization."""

import argparse
import json
from pathlib import Path

from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.knowledge_graph.construction import build_graph
from app.knowledge_graph.engine import GraphEngine
from app.schemas.documents import ParsedDocument
from app.schemas.graphs import GraphQuery, KnowledgeGraph
from app.schemas.intelligence import AnalysisResult
from app.schemas.investigations import InvestigationResult


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "build",
            "metrics",
            "coverage",
            "contradictions",
            "dependencies",
            "traceability",
            "impact",
            "export",
            "demo",
        ],
    )
    parser.add_argument("parsed_document", type=Path)
    parser.add_argument("--graph", type=Path)
    parser.add_argument("--analysis", type=Path)
    parser.add_argument("--investigation", type=Path)
    parser.add_argument("--node")
    parser.add_argument("--depth", type=int, default=2)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument(
        "--format", choices=["json", "node_link", "graphml", "react_flow"], default="json"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            from app.knowledge_graph.fixtures import synthetic_document

            parsed = synthetic_document()
            atomic_json(args.parsed_document, parsed.model_dump_json(indent=2))
            artifact = build_graph(parsed.content, mode="synthetic")
        else:
            parsed = ParsedDocument.model_validate_json(args.parsed_document.read_bytes())
            if args.command == "build":
                analysis = (
                    AnalysisResult.model_validate_json(args.analysis.read_bytes())
                    if (args.analysis)
                    else None
                )
                investigation = (
                    InvestigationResult.model_validate_json(args.investigation.read_bytes())
                    if args.investigation
                    else None
                )
                artifact = build_graph(
                    parsed.content,
                    analysis=analysis,
                    investigation=investigation,
                    mode="investigation"
                    if investigation
                    else ("validated_analysis" if analysis else "document_only"),
                )
            else:
                if args.graph is None:
                    parser.error("--graph is required for queries")
                artifact = KnowledgeGraph.model_validate_json(args.graph.read_bytes())
        engine = GraphEngine(artifact, parsed.content)
        if args.command in {"build", "demo"}:
            result = artifact.model_dump(mode="json")
        elif args.command in {"metrics", "coverage"}:
            result = getattr(engine, args.command)().model_dump(mode="json")
        elif args.command == "contradictions":
            result = [n.model_dump(mode="json") for n in engine.contradictions()]
        elif args.command == "dependencies":
            result = engine.dependencies(args.node)
        elif args.command in {"traceability", "impact"}:
            query = GraphQuery(node_id=args.node, depth=args.depth, limit=args.limit)
            result = (
                engine.query(query, impact=True)
                if args.command == "impact"
                else engine.traceability(query)
            ).model_dump(mode="json")
        else:
            result = engine.export(args.format)
        if isinstance(result, str):
            atomic_json(args.output, result)
        else:
            atomic_json(args.output, json.dumps(result, ensure_ascii=False, indent=2))
        print(json.dumps({"status": "ok", "live_requests": 0}))
        return 0
    except (ValueError, OSError, DocumentError) as exc:
        print(json.dumps({"status": "failed", "error": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
