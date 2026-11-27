"""Clearly separate optional private regression cases from redistributable synthetic tests."""

import inspect
from pathlib import Path

import pytest


def pytest_collection_modifyitems(items):
    root = Path(__file__).resolve().parents[2]
    if (root / "docs/artifacts/official-sample.parsed.json").exists():
        return
    for item in items:
        name = Path(str(item.path)).name
        private = name in {"test_integration13b0.py", "test_submission_final.py"}
        private |= "pilot" in item.fixturenames
        private |= "handoff" in item.fixturenames
        try:
            source = inspect.getsource(item.obj)
        except (TypeError, OSError):
            source = ""
        private |= any(
            term in source
            for term in (
                "data/samples/requirements.md",
                "official-sample.parsed.json",
                "/workspaces/pilot",
                "/studios/pilot",
                'archived("pilot")',
                "--existing-pilot",
            )
        )
        if private:
            item.add_marker(
                pytest.mark.skip(
                    reason=("Requires private organizer artifacts, not redistributed. "
                        "See the separate private compatibility suite.")
                )
            )
