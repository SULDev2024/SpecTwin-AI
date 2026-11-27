"""Offline formal-rule validation and Z3 execution. No live option exists."""

import argparse
import json
from pathlib import Path

from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.schemas.documents import ParsedDocument
from app.schemas.formal import FormalExpression, VerificationRequest, VerificationResult
from app.schemas.graphs import KnowledgeGraph
from app.schemas.intelligence import AnalysisResult
from app.schemas.investigations import InvestigationResult
from app.verification.fixtures import build
from app.verification.formalization import formalize
from app.verification.integration import coordinator_context, overlay, simulation_contract
from app.verification.solver import verify
from app.verification.validation import validate


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "validate",
            "run",
            "formalize",
            "demo",
            "status",
            "rules",
            "core",
            "witnesses",
            "assignments",
            "coverage",
            "metrics",
            "export",
            "coordinator",
            "simulation-contract",
        ],
    )
    parser.add_argument("input")
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--graph", type=Path)
    parser.add_argument("--analysis", type=Path)
    parser.add_argument("--investigation", type=Path)
    parser.add_argument("--parsed-output", type=Path)
    parser.add_argument("--request-output", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    def load(path, schema):
        if path.stat().st_size > 10_000_000:
            raise ValueError("Artifact exceeds CLI size limit")
        return schema.model_validate_json(path.read_bytes())

    try:
        if args.command in {"run", "validate", "formalize", "demo"}:
            if args.command == "demo":
                document, request = build(args.input)
                if args.input == "malicious":
                    FormalExpression.model_validate(request)
                if args.parsed_output:
                    atomic_json(args.parsed_output, document.model_dump_json(indent=2))
                if args.request_output:
                    atomic_json(args.request_output, request.model_dump_json(indent=2))
            else:
                document = load(Path(args.input), ParsedDocument)
                request = (
                    formalize(document.content)
                    if args.command == "formalize"
                    else (load(args.rules, VerificationRequest) if args.rules else None)
                )
                if request is None:
                    parser.error("--rules is required for validation/execution")
            graph = load(args.graph, KnowledgeGraph) if args.graph else None
            analysis = load(args.analysis, AnalysisResult) if args.analysis else None
            investigation = (
                load(args.investigation, InvestigationResult) if args.investigation else None
            )
            if args.command == "formalize":
                value = request.model_dump(mode="json")
            elif args.command == "validate":
                admitted = validate(
                    request,
                    document.content,
                    graph=graph,
                    analysis=analysis,
                    investigation=investigation,
                )
                value = {
                    "admitted_rule_ids": [r.rule_id for r in admitted.rules]
                    if admitted.compiler is not None
                    and not any(i.severity == "error" for i in admitted.issues)
                    else [],
                    "statuses": admitted.statuses,
                    "issues": [i.model_dump(mode="json") for i in admitted.issues],
                    "solver_executed": False,
                }
            else:
                result = verify(
                    request,
                    document.content,
                    graph=graph,
                    analysis=analysis,
                    investigation=investigation,
                )
                if graph:
                    result.overlay = overlay(result, graph)
                value = result.model_dump(mode="json")
        else:
            result = load(Path(args.input), VerificationResult)
            if args.command == "coordinator":
                value = coordinator_context(result)
            elif args.command == "simulation-contract":
                value = simulation_contract(result)
            elif args.command in {"status", "export"}:
                value = (
                    result.model_dump(mode="json")
                    if args.command == "export"
                    else {
                        "solver_status": result.solver_status,
                        "formal_status": result.formal_status,
                        "formalization_qualification": result.formalization_qualification,
                    }
                )
            else:
                key = {"witnesses": "conflicts", "assignments": "assignment"}.get(
                    args.command, args.command
                )
                value = result.model_dump(mode="json")[key]
        atomic_json(args.output, json.dumps(value, ensure_ascii=False, indent=2))
        print(json.dumps({"status": "ok", "live_requests": 0}))
        return 0
    except (ValueError, OSError, DocumentError) as exc:
        print(json.dumps({"status": "failed", "error": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
