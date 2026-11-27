from datetime import UTC, datetime
from time import perf_counter

from app.document_processing.common import (
    PARSER_VERSION,
    PDF_PARSER_VERSION,
    cache_identity,
    normalize,
    stable_id,
    validate_input,
)
from app.document_processing.evidence import block_reference
from app.document_processing.parsers import (
    enforce_limits,
    parse_docx,
    parse_markdown,
    parse_pdf,
    parse_text,
)
from app.document_processing.segmentation import create_chunks, estimate_tokens, extract_candidates
from app.schemas.documents import (
    DocumentContent,
    DocumentManifest,
    DocumentTable,
    ParsedDocument,
    ParsingSettings,
    ProcessingMetadata,
    Section,
    SourceReference,
    Statistics,
    TableCell,
    TableRow,
    TextBlock,
)


def parse_document(data: bytes, filename: str, settings: ParsingSettings | None = None):
    started = perf_counter()
    settings = settings or ParsingSettings()
    fmt = validate_input(data, filename, settings)
    document_id, fingerprint = cache_identity(data, fmt, settings)
    extraction = {"pdf": parse_pdf, "md": parse_markdown, "docx": parse_docx, "txt": parse_text}[
        fmt
    ](data, settings)
    enforce_limits(extraction, settings, started)
    blocks = []
    sections = []
    stack = []
    tables = []
    for ordinal, raw in enumerate(extraction.blocks):
        block_id = stable_id("blk", document_id, ordinal, raw.text, raw.location.model_dump())
        if raw.kind == "heading":
            while stack and stack[-1].level >= raw.heading_level:
                stack.pop()
            section_id = stable_id("sec", document_id, block_id)
            path = [section.title for section in stack] + [raw.heading_title]
            raw.location.section_id = section_id
            raw.location.heading_path = path
        elif stack:
            raw.location.section_id = stack[-1].section_id
            raw.location.heading_path = stack[-1].heading_path.copy()
        # Base reference is replaced with its canonical range identity immediately below.
        ref = SourceReference(
            source_id="pending",
            document_id=document_id,
            block_id=block_id,
            start=0,
            end=len(raw.text),
            quote=raw.text,
            location=raw.location,
        )
        block = TextBlock(
            block_id=block_id,
            kind=raw.kind,
            original_text=raw.text,
            normalized_text=normalize(raw.text, code=raw.kind == "code"),
            source=ref,
            heading_level=raw.heading_level,
            heading_title=raw.heading_title,
            list_level=raw.list_level,
            list_ordered=raw.list_ordered,
            list_group=raw.list_group,
            inline_code=raw.inline_code,
        )
        block.source = block_reference(block)
        blocks.append(block)
        if raw.kind == "heading":
            section = Section(
                section_id=section_id,
                title=raw.heading_title,
                level=raw.heading_level,
                parent_id=stack[-1].section_id if stack else None,
                heading_path=path,
                heading_source=block.source,
            )
            sections.append(section)
            stack.append(section)
        for section in stack:
            section.block_ids.append(block_id)
        if raw.kind == "table":
            rows = []
            for row_number, row in enumerate(raw.rows, 1):
                cells = []
                for cell in row:
                    location = cell.location.model_copy(deep=True)
                    location.section_id = raw.location.section_id
                    location.heading_path = raw.location.heading_path.copy()
                    source = SourceReference(
                        source_id=stable_id(
                            "src", block_id, cell.start, cell.end, location.model_dump()
                        ),
                        document_id=document_id,
                        block_id=block_id,
                        start=cell.start,
                        end=cell.end,
                        quote=cell.text,
                        location=location,
                    )
                    cells.append(TableCell(text=cell.text, source=source))
                rows.append(TableRow(index=row_number, cells=cells))
            tables.append(
                DocumentTable(table_id=stable_id("tbl", block_id), source=block.source, rows=rows)
            )
    for page in extraction.pages:
        page.block_ids = [
            block.block_id for block in blocks if block.source.location.page == page.number
        ]
    candidates, warnings = extract_candidates(blocks, tables)
    chunks = create_chunks(blocks, settings)
    explicit = [candidate.explicit_id for candidate in candidates if candidate.explicit_id]
    candidate_blocks = {ref.block_id for candidate in candidates for ref in candidate.sources}
    characters = sum(len(block.original_text) for block in blocks)
    stats = Statistics(
        pages=len(extraction.pages),
        blocks=len(blocks),
        sections=len(sections),
        tables=len(tables),
        characters=characters,
        normalized_characters=sum(len(block.normalized_text) for block in blocks),
        words=sum(len(block.original_text.split()) for block in blocks),
        explicit_candidates=len(explicit),
        unique_explicit_ids=len(set(explicit)),
        heuristic_candidates=len(candidates) - len(explicit),
        unclassified_blocks=sum(block.block_id not in candidate_blocks for block in blocks),
        chunks=len(chunks),
        approximate_tokens=estimate_tokens("".join(b.original_text for b in blocks)),
    )
    all_warnings = extraction.warnings + warnings
    nonempty = any(block.original_text.strip() for block in blocks)
    status = (
        "failed"
        if not nonempty
        else ("partial" if any(w.affects_completeness for w in all_warnings) else "complete")
    )
    manifest = DocumentManifest(
        sections=[
            {
                "section_id": section.section_id,
                "title": section.title,
                "level": section.level,
                "parent_id": section.parent_id,
            }
            for section in sections
        ],
        explicit_ids=list(dict.fromkeys(explicit)),
        candidate_locations=[
            {
                "candidate_id": candidate.candidate_id,
                "classification": candidate.classification,
                "source_ids": [ref.source_id for ref in candidate.sources],
            }
            for candidate in candidates
        ],
        table_locations=[
            {
                "table_id": table.table_id,
                "source_id": table.source.source_id,
                "location": table.source.location,
            }
            for table in tables
        ],
        chunk_ids=[chunk.chunk_id for chunk in chunks],
        statistics=stats,
    )
    content = DocumentContent(
        document_id=document_id,
        fingerprint=fingerprint,
        file_format=fmt,
        parser_version=PDF_PARSER_VERSION if fmt == "pdf" else PARSER_VERSION,
        settings=settings,
        encoding=extraction.encoding,
        status=status,
        blocks=blocks,
        sections=sections,
        pages=extraction.pages,
        tables=tables,
        requirements=candidates,
        chunks=chunks,
        warnings=all_warnings,
        statistics=stats,
        manifest=manifest,
    )
    return ParsedDocument(
        metadata=ProcessingMetadata(
            original_filename=filename,
            file_size=len(data),
            processed_at=datetime.now(UTC),
            duration_seconds=round(perf_counter() - started, 6),
        ),
        content=content,
    )
