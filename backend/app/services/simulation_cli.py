"""Offline SimPy scenarios, witness initialization, replay, comparison and JSON inspection."""

import argparse
import json
from pathlib import Path
from time import perf_counter

import simpy
from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.schemas.documents import ParsedDocument
from app.schemas.formal import VerificationResult
from app.schemas.graphs import KnowledgeGraph
from app.schemas.intelligence import AnalysisResult
from app.schemas.investigations import InvestigationResult
from app.schemas.simulations import VERSION, SimulationResult, SimulationScenario
from app.simulation.engine import context_version, input_identity, run
from app.simulation.fixtures import build
from app.simulation.integration import coordinator_context, from_witness
from app.simulation.scenarios import compare, content_matches
from app.simulation.validation import prepare


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "validate",
            "run",
            "demo",
            "witness",
            "replay",
            "compare",
            "timeline",
            "states",
            "conflicts",
            "violations",
            "coverage",
            "metrics",
            "export",
            "coordinator",
        ],
    )
    parser.add_argument("input")
    for name in (
        "scenario",
        "result",
        "alternative",
        "verification",
        "graph",
        "analysis",
        "investigation",
        "parsed-output",
        "scenario-output",
    ):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--witness-index", type=int, default=0)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    def load(path, schema):
        if path is None or path.stat().st_size > 20_000_000:
            raise ValueError("Missing or oversized artifact")
        return schema.model_validate_json(path.read_bytes())

    try:
        if args.command in {"run", "demo", "witness", "replay", "compare"} and args.output.exists():
            raise ValueError("Refusing to overwrite a prior simulation execution artifact")
        if args.command in {"validate", "run", "demo", "witness", "replay", "compare"}:
            context = {
                name: load(getattr(args, name), schema) if getattr(args, name) else None
                for name, schema in (
                    ("graph", KnowledgeGraph),
                    ("analysis", AnalysisResult),
                    ("investigation", InvestigationResult),
                    ("verification", VerificationResult),
                )
            }
            if args.command == "demo":
                document, scenario = build(args.input)
                if args.parsed_output:
                    atomic_json(args.parsed_output, document.model_dump_json(indent=2))
            else:
                document = load(Path(args.input), ParsedDocument)
                scenario = load(args.scenario, SimulationScenario) if args.scenario else None
            if args.command == "witness":
                if context["verification"] is None:
                    raise ValueError("Witness conversion requires an actual verification artifact")
                converted = from_witness(context["verification"], args.witness_index)
                scenario = converted.scenario
                if scenario is None:
                    atomic_json(args.output, converted.model_dump_json(indent=2))
                    return 0
            if args.command == "replay":
                original = load(args.result, SimulationResult)
                scenario = original.scenario
                if (
                    original.engine_version != VERSION
                    or original.simpy_version != simpy.__version__
                    or (not content_matches(original))
                    or original.input_identity
                    != input_identity(scenario, document.content, context_version(**context))
                ):
                    raise ValueError("Replay source, context or version is incompatible")
                started = perf_counter()
                replayed = run(scenario, document.content, **context)
                replayed.replay_of = original.simulation_id
                value = {
                    "original_simulation_id": original.simulation_id,
                    "replay": replayed.model_dump(mode="json"),
                    "substantive_match": original.substantive_hash == replayed.substantive_hash,
                    "replay_seconds": perf_counter() - started,
                }
            elif scenario is None:
                parser.error("--scenario is required")
            elif args.command == "validate":
                prepared = prepare(scenario, document.content, **context)
                value = {
                    "status": prepared.error_status or "valid",
                    "warnings": [w.model_dump(mode="json") for w in prepared.warnings],
                    "simpy_executed": False,
                }
            elif args.command == "compare":
                alternative = load(args.alternative, SimulationScenario)
                value = compare(
                    scenario, alternative, lambda s: run(s, document.content, **context)
                ).model_dump(mode="json")
            else:
                value = run(scenario, document.content, **context).model_dump(mode="json")
            if args.scenario_output:
                atomic_json(args.scenario_output, scenario.model_dump_json(indent=2))
        else:
            result = load(Path(args.input), SimulationResult)
            if not content_matches(result):
                raise ValueError("Simulation content integrity failed")
            value = {
                "timeline": result.timeline.model_dump(mode="json"),
                "states": [s.model_dump(mode="json") for s in result.timeline.snapshots],
                "conflicts": [
                    c.model_dump(mode="json") for e in result.timeline.entries for c in e.conflicts
                ],
                "violations": [
                    v.model_dump(mode="json") for e in result.timeline.entries for v in e.violations
                ],
                "coverage": result.coverage.model_dump(mode="json"),
                "metrics": result.metrics.model_dump(mode="json"),
                "export": result.model_dump(mode="json"),
                "coordinator": coordinator_context(result),
            }[args.command]
        atomic_json(args.output, json.dumps(value, ensure_ascii=False, indent=2))
        print(json.dumps({"status": "ok", "live_requests": 0}))
        return 0
    except (ValueError, OSError, DocumentError) as exc:
        print(json.dumps({"status": "failed", "error": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
