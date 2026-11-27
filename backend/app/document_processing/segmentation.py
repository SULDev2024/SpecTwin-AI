import math
import re

from app.document_processing.common import normalize, stable_id
from app.document_processing.evidence import block_reference
from app.schemas.documents import (
    DocumentChunk,
    DocumentTable,
    ParsingSettings,
    ParsingWarning,
    RequirementCandidate,
    SourceReference,
    TextBlock,
)

EXPLICIT = re.compile(
    r"(?m)^\s*(?:(?:[-+*•]|\d+[.)])\s+)?[*_`]*\s*"
    r"(?P<id>(?:NFR|FR|REQ|BR|AC|F|Ф|НФ|ФТ|НФТ|ТР|БТ)\s*[-‐‑–]\s*\d+)\b",
    re.I,
)
MODAL = re.compile(
    r"\b(?:shall|must|should|должен|должна|должно|должны|необходимо|"
    r"требуется|запрещено)\b|не\s+допускается",
    re.I,
)
CONTEXT = re.compile(r"requirements?|требован|acceptance|критери.*при[её]м|business rules", re.I)


def heuristic_rule(text, reference, block):
    options = {"да", "нет", "не требуется", "yes", "no", "not required", "not applicable", "n/a"}
    parts = [normalize(part).casefold() for part in re.split(r"[/|]", text)]
    if parts and all(part in options for part in parts):
        return None  # Categorical checkboxes/options are not standalone statements.
    if MODAL.search(text):
        return "modal_language"
    path = reference.location.heading_path
    if block.kind == "list_item" and CONTEXT.search(" / ".join(path)):
        return "list_in_requirement_section"
    if block.kind == "paragraph" and path and CONTEXT.search(path[-1]) and len(text.split()) >= 4:
        return "paragraph_in_requirement_section"
    return None


def extract_candidates(blocks: list[TextBlock], tables: list[DocumentTable]):
    candidates = []
    warnings = []
    consumed = set()
    by_id = {block.block_id: block for block in blocks}

    def detect(text, reference, block):
        matches = list(EXPLICIT.finditer(text))
        if matches:
            for index, match in enumerate(matches):
                start = reference.start + match.start()
                end = reference.start + (
                    matches[index + 1].start() if index + 1 < len(matches) else len(text)
                )
                source = block_reference(block, start, end)
                if reference.location.cell is not None:
                    # A table cell remains one source; partial cell candidates are conservative.
                    source = reference
                candidates.append(
                    RequirementCandidate(
                        candidate_id=stable_id("req", source.source_id, match.group("id")),
                        classification="explicit_identifier",
                        explicit_id=match.group("id"),
                        detection_rule="explicit_prefix_identifier",
                        original_text=source.quote,
                        normalized_text=normalize(source.quote),
                        sources=[source],
                    )
                )
        elif rule := heuristic_rule(text, reference, block):
            candidates.append(
                RequirementCandidate(
                    candidate_id=stable_id("req", reference.source_id, "heuristic"),
                    classification="heuristic_candidate",
                    detection_rule=rule,
                    original_text=text,
                    normalized_text=normalize(text),
                    sources=[reference],
                )
            )

    for index, block in enumerate(blocks):
        if block.block_id in consumed or block.kind in {"code", "heading", "unclassified", "table"}:
            continue
        before = len(candidates)
        detect(block.original_text, block.source, block)
        # An ID-only paragraph may introduce the following explanatory paragraph.
        if len(candidates) == before + 1 and candidates[-1].explicit_id:
            candidate = candidates[-1]
            tail = EXPLICIT.sub("", block.original_text).strip(" \t\r\n.*_:")
            if not tail:
                for next_block in blocks[index + 1 :]:
                    if not next_block.original_text.strip():
                        continue
                    if (
                        next_block.kind == "paragraph"
                        and not EXPLICIT.search(next_block.original_text)
                        and next_block.source.location.section_id
                        == block.source.location.section_id
                    ):
                        candidate.sources.append(next_block.source)
                        candidate.original_text += "\n" + next_block.original_text
                        candidate.normalized_text = normalize(candidate.original_text)
                        consumed.add(next_block.block_id)
                    break
    for table in tables:
        block = by_id[table.source.block_id]
        for row in table.rows:
            for cell in row.cells:
                detect(cell.text, cell.source, block)
    seen = set()
    for candidate in candidates:
        if candidate.explicit_id:
            canonical = re.sub(r"\s+", "", candidate.explicit_id).upper()
            if canonical in seen:
                warnings.append(
                    ParsingWarning(
                        code="DUPLICATE_REQUIREMENT_ID",
                        message="Duplicate explicit ID; every occurrence is retained.",
                        location=candidate.sources[0].location,
                    )
                )
            seen.add(canonical)
    return candidates, warnings


def estimate_tokens(text):
    # Conservative planning heuristic, deliberately not a tokenizer or API token count.
    return math.ceil(len(text) / 3)


def create_chunks(blocks: list[TextBlock], settings: ParsingSettings) -> list[DocumentChunk]:
    by_id = {block.block_id: block for block in blocks}
    units = []
    for block in blocks:
        start = 0
        while start < len(block.original_text):
            end = min(len(block.original_text), start + settings.chunk_characters)
            if end < len(block.original_text):
                boundary = max(
                    block.original_text.rfind("\n", start, end),
                    block.original_text.rfind(" ", start, end),
                )
                if boundary > start + settings.chunk_characters // 2:
                    end = boundary + 1
            units.append(block_reference(block, start, end))
            start = end
    chunks = []
    current: list[SourceReference] = []
    overlap = 0

    def emit():
        text = "\n".join(ref.quote for ref in current)
        normalized = "\n".join(
            normalize(ref.quote, code=by_id[ref.block_id].kind == "code") for ref in current
        )
        chunks.append(
            DocumentChunk(
                chunk_id=stable_id(
                    "chunk", [(ref.source_id, ref.start, ref.end) for ref in current]
                ),
                original_text=text,
                normalized_text=normalized,
                heading_path=current[-1].location.heading_path,
                sources=list(current),
                approximate_tokens=estimate_tokens(text),
                overlap_characters=overlap,
            )
        )

    for unit in units:
        same_section = current and (current[-1].location.section_id == unit.location.section_id)
        size = sum(len(ref.quote) for ref in current) + len(current)
        if current and (not same_section or size + len(unit.quote) > settings.chunk_characters):
            previous = list(current)
            emit()
            current = []
            overlap = 0
            room = settings.chunk_characters - len(unit.quote) - 1
            if same_section and room > 0:
                budget = min(room, settings.overlap_characters)
                for old in reversed(previous):
                    if budget <= 0:
                        break
                    if len(old.quote) <= budget:
                        current.insert(0, old)
                        overlap += len(old.quote)
                        budget -= len(old.quote) + 1
                    elif by_id[old.block_id].kind not in {"table", "code"}:
                        current.insert(
                            0, block_reference(by_id[old.block_id], old.end - budget, old.end)
                        )
                        overlap += budget
                        break
                    else:
                        break
        current.append(unit)
    if current:
        emit()
    return chunks
