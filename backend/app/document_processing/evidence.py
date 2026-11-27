import re

from app.document_processing.common import DocumentError, normalize, stable_id
from app.schemas.documents import DocumentContent, EvidenceResult, SourceReference, TextBlock


def block_reference(block: TextBlock, start=0, end=None) -> SourceReference:
    end = len(block.original_text) if end is None else end
    if not 0 <= start <= end <= len(block.original_text):
        raise DocumentError(
            "invalid_reference", "Character range is outside the source block.", 400
        )
    location = block.source.location.model_copy(deep=True)
    if location.line_start is not None:

        def line_breaks(value):
            return len(re.findall(r"\r\n|\r|\n", value))

        location.line_start += line_breaks(block.original_text[:start])
        last = block.original_text[start:end].rstrip("\r\n")
        location.line_end = location.line_start + line_breaks(last)
    return SourceReference(
        source_id=stable_id("src", block.block_id, start, end, location.model_dump()),
        document_id=block.source.document_id,
        block_id=block.block_id,
        start=start,
        end=end,
        quote=block.original_text[start:end],
        location=location,
    )


def all_references(document: DocumentContent):
    for block in document.blocks:
        yield block.source
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                yield cell.source
    for requirement in document.requirements:
        yield from requirement.sources
    for chunk in document.chunks:
        yield from chunk.sources


def lookup_source(document: DocumentContent, source_id: str) -> SourceReference:
    for reference in all_references(document):
        if reference.source_id == source_id:
            return reference
    raise DocumentError("source_not_found", "Source identifier was not found.", 404)


def validate_reference(document: DocumentContent, reference: SourceReference) -> str:
    if reference.document_id != document.document_id:
        raise DocumentError(
            "invalid_reference", "Source reference belongs to another document.", 400
        )
    block = next((item for item in document.blocks if item.block_id == reference.block_id), None)
    if block is None or not 0 <= reference.start <= reference.end <= len(block.original_text):
        raise DocumentError("invalid_reference", "Source block or range is invalid.", 400)
    expected = block_reference(block, reference.start, reference.end)
    # Cell refs have exact cell locations; they must match a registered table cell.
    if reference.location.cell is not None:
        expected = lookup_source(document, reference.source_id)
    if (
        reference != expected
        or reference.quote != block.original_text[reference.start : reference.end]
    ):
        raise DocumentError(
            "invalid_reference", "Source quote, coordinates or identity do not match.", 400
        )
    return reference.quote


def retrieve_evidence(
    document: DocumentContent,
    references: list[SourceReference],
    expected_text: str | None = None,
    normalized_match=False,
) -> EvidenceResult:
    if not references:
        raise DocumentError("invalid_reference", "At least one source reference is required.", 400)
    text = "\n".join(validate_reference(document, ref) for ref in references)
    mode = "exact"
    if expected_text is not None and text != expected_text:
        if normalized_match and normalize(text) == normalize(expected_text):
            mode = "normalized"
        else:
            raise DocumentError(
                "evidence_mismatch", "Expected evidence does not match source text.", 422
            )
    return EvidenceResult(
        match=mode, original_text=text, normalized_text=normalize(text), sources=references
    )
