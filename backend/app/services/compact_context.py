"""Lossless original-block transport, explicit coverage, and conservative offline planning."""

import json
import math

from app.document_processing.evidence import validate_reference
from app.services.gemini import InferenceError

VERSION = "context-3a.1"


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class CompactContext:
    def __init__(self, document):
        self.document = document
        self.sections = {s.section_id: "H" + str(i + 1) for i, s in enumerate(document.sections)}
        self.headings = [
            {
                "id": self.sections[s.section_id],
                "title": s.title,
                "parent": self.sections.get(s.parent_id),
                "level": s.level,
            }
            for s in document.sections
        ]
        self.sources, self.references, included, excluded = [], {}, [], []
        for i, block in enumerate(document.blocks):
            alias = "S" + str(i + 1)
            if not block.original_text.strip():
                excluded.append({"block_id": block.block_id, "reason": "whitespace_only"})
                continue
            validate_reference(document, block.source)
            self.references[alias] = block.source
            self.sources.append(
                {
                    "id": alias,
                    "h": self.sections.get(block.source.location.section_id),
                    "k": block.kind,
                    "t": block.original_text,
                }
            )
            included.append(
                {
                    "id": alias,
                    "block_id": block.block_id,
                    "source_id": block.source.source_id,
                    "start": block.source.start,
                    "end": block.source.end,
                }
            )
        self.manifest = {
            "version": VERSION,
            "included": included,
            "excluded": excluded,
            "represented": [],
            "total_blocks": len(document.blocks),
            "overlap_copies": 0,
            "policy": "Original nonblank blocks once; no chunks, normalization or summaries.",
        }

    def payload(self, sources=None, requirements=None):
        value = {"headings": self.headings, "sources": self.sources if sources is None else sources}
        if requirements is not None:
            value["requirements"] = requirements
        return value

    def resolve(self, alias, allowed):
        if alias not in allowed or alias not in self.references:
            raise ValueError("Unknown or unsupplied evidence source")
        ref = self.references[alias]
        validate_reference(self.document, ref)
        return ref


def expected_output(stage, items):
    """Planning heuristic, NOT a prediction or upper bound on provider output."""
    if stage == "extraction":
        # Tables/lists/code can encode several requirements; use both size and lines.
        return 128 + sum(
            60 + max(math.ceil(len(x["t"]) / 4), x["t"].count("\n") * 28) for x in items
        )
    return 256 + len(items) * 90 if stage == "individual" else 4000


def batches(context, stage, items, limits):
    """Keep original blocks/requirements intact. Oversized atomic content blocks safely."""
    result, batch = [], []
    maximum = limits.max_source_blocks if stage == "extraction" else limits.max_requirements
    output_room = min(
        limits.max_expected_output_tokens,
        getattr(limits, stage + "_output_tokens") - getattr(limits, stage + "_thinking"),
    )

    def fits(proposed):
        payload = context.payload(proposed) if stage == "extraction" else {"requirements": proposed}
        # Leave room for schema, task prompt and criteria; exact preparation rechecks input.
        return (
            len(proposed) <= maximum
            and math.ceil(len(compact_json(payload)) / 3) + 1800 <= limits.max_input_tokens
            and expected_output(stage, proposed) <= output_room
        )

    for item in items:
        if not fits(batch + [item]):
            if batch:
                result.append(batch)
                batch = []
            if not fits([item]):
                raise InferenceError(
                    "atomic_batch_budget",
                    "An intact source/requirement exceeds the batch budget; no content dropped.",
                )
        batch.append(item)
    if batch:
        result.append(batch)
    return result
