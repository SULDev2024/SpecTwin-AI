"""Synthetic technology probes, not production requirements analysis."""

import argparse
import json
import sys
import tempfile
from pathlib import Path
from time import perf_counter
from typing import TypedDict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))


def langgraph_check():
    from langgraph.graph import END, START, StateGraph

    class State(TypedDict):
        requirement: str
        finding: str
        order: list[str]

    def analyze(state):
        return {"finding": state["requirement"].upper(), "order": ["analysis"]}

    def verify(state):
        assert state["finding"] == state["requirement"].upper()
        return {"order": state["order"] + ["verification"]}

    graph = StateGraph(State)
    graph.add_node("analysis", analyze)
    graph.add_node("verification", verify)
    graph.add_edge(START, "analysis")
    graph.add_edge("analysis", "verification")
    graph.add_edge("verification", END)
    result = graph.compile().invoke({"requirement": "synthetic", "finding": "", "order": []})
    assert result["order"] == ["analysis", "verification"]
    return {"order": result["order"], "finding": result["finding"]}


def z3_check():
    from z3 import Int, Solver, sat, unsat

    amount = Int("amount")
    solver = Solver()
    solver.add(amount >= 0, amount <= 100)
    consistent = solver.check()
    assert consistent == sat
    solver = Solver()
    solver.assert_and_track(amount > 100, "above")
    solver.assert_and_track(amount <= 100, "below")
    contradictory = solver.check()
    assert contradictory == unsat
    core = sorted(str(item) for item in solver.unsat_core())
    assert core == ["above", "below"]
    return {"consistent": str(consistent), "contradictory": str(contradictory), "core": core}


def simpy_check():
    import simpy

    env = simpy.Environment()
    state = {"spending": 0, "crossing_time": None}

    def spend():
        for amount in [40, 35, 30]:
            yield env.timeout(2)
            state["spending"] += amount
            if state["spending"] > 100 and state["crossing_time"] is None:
                state["crossing_time"] = env.now

    env.process(spend())
    env.run()
    assert state == {"spending": 105, "crossing_time": 6}
    return state


def networkx_check():
    import networkx as nx

    graph = nx.DiGraph([("REQ-1", "REQ-2"), ("REQ-2", "REQ-3")])
    assert set(graph.nodes) == {"REQ-1", "REQ-2", "REQ-3"}
    assert set(graph.edges) == {("REQ-1", "REQ-2"), ("REQ-2", "REQ-3")}
    assert nx.descendants(graph, "REQ-1") == {"REQ-2", "REQ-3"}
    return {"nodes": graph.number_of_nodes(), "edges": graph.number_of_edges()}


def pdf_check():
    from pypdf import PdfReader
    from reportlab.pdfgen.canvas import Canvas

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "synthetic.pdf"
        c = Canvas(str(path))
        for text in ["Synthetic requirement one", "Synthetic requirement two"]:
            c.drawString(72, 72, text)
            c.showPage()
        c.save()
        pages = {i + 1: p.extract_text().strip() for i, p in enumerate(PdfReader(path).pages)}
        assert pages == {1: "Synthetic requirement one", 2: "Synthetic requirement two"}
    return {"pages": pages}


def sqlite_check():
    from sqlalchemy import create_engine, text

    with tempfile.TemporaryDirectory() as directory:
        engine = create_engine("sqlite:///" + str(Path(directory) / "synthetic.db"))
        try:
            with engine.begin() as connection:
                connection.execute(text("CREATE TABLE checks (id INTEGER, value TEXT)"))
                connection.execute(
                    text("INSERT INTO checks VALUES (:id, :value)"), {"id": 1, "value": "synthetic"}
                )
            with engine.connect() as connection:
                row = connection.execute(text("SELECT id, value FROM checks")).one()
                assert tuple(row) == (1, "synthetic")
        finally:
            engine.dispose()
    return {"record": {"id": 1, "value": "synthetic"}, "temporary_resources_removed": True}


def gemini_check():
    from scripts.gemini_diagnostics import audited_gemini_probe

    return audited_gemini_probe()


CHECKS = {
    "langgraph": langgraph_check,
    "z3": z3_check,
    "simpy": simpy_check,
    "networkx": networkx_check,
    "pdf": pdf_check,
    "sqlite": sqlite_check,
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-gemini", action="store_true")
    parser.add_argument("--gemini-config", action="store_true", help="Offline secure config audit")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.gemini_config:
        if args.live_gemini:
            parser.error("--gemini-config is offline and cannot be combined with --live-gemini")
        from scripts.gemini_diagnostics import configuration_audit

        print(json.dumps(configuration_audit(), indent=2))
        return 0
    results = {}
    checks = dict(CHECKS)
    if args.live_gemini:
        checks["gemini"] = gemini_check
    else:
        results["gemini"] = {"status": "SKIPPED", "reason": "Requires --live-gemini"}
    for name, check in checks.items():
        started = perf_counter()
        try:
            results[name] = check() if name == "gemini" else {"status": "PASS", "details": check()}
        except Exception as exc:
            # Never serialize exception text: SDK errors may echo credentials or request data.
            code = getattr(exc, "code", None)
            results[name] = {
                "status": "FAIL",
                "reason": type(exc).__name__,
                "code": code if isinstance(code, int) else None,
                "explanation": (
                    f"{name} probe failed; HTTP 400 means the API rejected the request. "
                    "Authentication/generation cannot be confirmed."
                    if name == "gemini" and code == 400
                    else f"{name} probe failed; inspect dependency/configuration availability."
                ),
            }
        results[name]["elapsed_seconds"] = round(perf_counter() - started, 3)
    rendered = json.dumps(results, indent=2)
    print(rendered)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    return int(any(item["status"] == "FAIL" for item in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
