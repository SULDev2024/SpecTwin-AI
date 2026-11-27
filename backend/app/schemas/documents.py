"""Versioned deterministic content and separate volatile processing metadata."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ParsingSettings(Schema):
    max_file_bytes: int = Field(default=10 * 1024 * 1024, ge=1, le=100 * 1024 * 1024)
    max_pages: int = Field(default=200, ge=1, le=1000)
    max_blocks: int = Field(default=20000, ge=1)
    max_characters: int = Field(default=2_000_000, ge=1)
    max_cells: int = Field(default=20000, ge=1)
    max_archive_members: int = Field(default=1000, ge=1)
    max_archive_bytes: int = Field(default=30 * 1024 * 1024, ge=1)
    max_compression_ratio: int = Field(default=200, ge=1)
    max_processing_seconds: float = Field(default=30, gt=0)
    chunk_characters: int = Field(default=2400, ge=64, le=100000)
    overlap_characters: int = Field(default=160, ge=0)
    text_encoding: Literal["auto", "utf-8", "utf-8-sig", "cp1251", "koi8-r"] = "auto"
    pdf_min_text_characters: int = Field(default=10, ge=1)
    detect_pdf_tables: bool = True

    @model_validator(mode="after")
    def validate_overlap(self):
        if self.overlap_characters >= self.chunk_characters:
            raise ValueError("Overlap must be smaller than chunk size")
        return self


class SourceLocation(Schema):
    page: int | None = Field(default=None, ge=1)
    section_id: str | None = None
    heading_path: list[str] = Field(default_factory=list)
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    paragraph: int | None = Field(default=None, ge=1)
    table: int | None = Field(default=None, ge=1)
    row: int | None = Field(default=None, ge=1)
    cell: int | None = Field(default=None, ge=1)
    bbox: tuple[float, float, float, float] | None = None


class SourceReference(Schema):
    source_id: str
    document_id: str
    block_id: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    quote: str
    location: SourceLocation

    @model_validator(mode="after")
    def ordered_range(self):
        if self.end < self.start:
            raise ValueError("End must not precede start")
        return self


class TextBlock(Schema):
    block_id: str
    kind: Literal["paragraph", "heading", "list_item", "code", "table", "unclassified"]
    original_text: str
    normalized_text: str
    source: SourceReference
    heading_level: int | None = None
    heading_title: str | None = None
    list_level: int | None = None
    list_ordered: bool | None = None
    list_group: int | None = None
    inline_code: list[str] = Field(default_factory=list)


class TableCell(Schema):
    text: str
    source: SourceReference
    row_span: int = 1
    column_span: int = 1


class TableRow(Schema):
    index: int
    cells: list[TableCell]


class DocumentTable(Schema):
    table_id: str
    source: SourceReference
    rows: list[TableRow]


class Section(Schema):
    section_id: str
    title: str
    level: int
    parent_id: str | None
    heading_path: list[str]
    heading_source: SourceReference
    block_ids: list[str] = Field(default_factory=list)


class Page(Schema):
    number: int
    width: float
    height: float
    rotation: int
    extracted_characters: int
    ocr_required: bool
    block_ids: list[str]


class ParsingWarning(Schema):
    code: str
    message: str
    location: SourceLocation | None = None
    affects_completeness: bool = False


class RequirementCandidate(Schema):
    candidate_id: str
    classification: Literal["explicit_identifier", "heuristic_candidate"]
    explicit_id: str | None = None
    detection_rule: str
    original_text: str
    normalized_text: str
    sources: list[SourceReference]


class DocumentChunk(Schema):
    chunk_id: str
    original_text: str
    normalized_text: str
    heading_path: list[str]
    sources: list[SourceReference]
    approximate_tokens: int
    overlap_characters: int = 0


class Statistics(Schema):
    pages: int
    blocks: int
    sections: int
    tables: int
    characters: int
    normalized_characters: int
    words: int
    explicit_candidates: int
    unique_explicit_ids: int
    heuristic_candidates: int
    unclassified_blocks: int
    chunks: int
    approximate_tokens: int


class ManifestSection(Schema):
    section_id: str
    title: str
    level: int
    parent_id: str | None


class CandidateLocation(Schema):
    candidate_id: str
    classification: Literal["explicit_identifier", "heuristic_candidate"]
    source_ids: list[str]


class ManifestTableLocation(Schema):
    table_id: str
    source_id: str
    location: SourceLocation


class DocumentManifest(Schema):
    sections: list[ManifestSection]
    explicit_ids: list[str]
    candidate_locations: list[CandidateLocation]
    table_locations: list[ManifestTableLocation]
    chunk_ids: list[str]
    statistics: Statistics


class DocumentContent(Schema):
    document_id: str
    fingerprint: str
    file_format: Literal["pdf", "md", "docx", "txt"]
    parser_version: str
    settings: ParsingSettings
    encoding: str | None
    status: Literal["complete", "partial", "failed"]
    blocks: list[TextBlock]
    sections: list[Section]
    pages: list[Page]
    tables: list[DocumentTable]
    requirements: list[RequirementCandidate]
    chunks: list[DocumentChunk]
    warnings: list[ParsingWarning]
    statistics: Statistics
    manifest: DocumentManifest


class ProcessingMetadata(Schema):
    original_filename: str
    file_size: int
    processed_at: datetime
    duration_seconds: float


class ParsedDocument(Schema):
    metadata: ProcessingMetadata
    content: DocumentContent


class UploadResult(Schema):
    document: ParsedDocument
    reused: bool
    submitted_filename: str


class DocumentSummary(Schema):
    document_id: str
    original_filename: str
    file_format: str
    status: str
    file_size: int
    statistics: Statistics


class EvidenceResult(Schema):
    match: Literal["exact", "normalized"]
    original_text: str
    normalized_text: str
    sources: list[SourceReference]


class ErrorResponse(Schema):
    code: str
    message: str
    processing_status: Literal["failed"] = "failed"
