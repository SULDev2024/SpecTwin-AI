"""Format adapters produce extraction records, never execute source content."""

import io
import re
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from app.document_processing.common import DocumentError, decode_text
from app.schemas.documents import Page, ParsingSettings, ParsingWarning, SourceLocation
from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from markdown_it import MarkdownIt


@dataclass
class RawCell:
    text: str
    start: int
    end: int
    location: SourceLocation


@dataclass
class RawBlock:
    text: str
    kind: str = "paragraph"
    location: SourceLocation = field(default_factory=SourceLocation)
    heading_level: int | None = None
    heading_title: str | None = None
    list_level: int | None = None
    list_ordered: bool | None = None
    list_group: int | None = None
    inline_code: list[str] = field(default_factory=list)
    rows: list[list[RawCell]] = field(default_factory=list)


@dataclass
class Extraction:
    blocks: list[RawBlock] = field(default_factory=list)
    pages: list[Page] = field(default_factory=list)
    warnings: list[ParsingWarning] = field(default_factory=list)
    encoding: str | None = None


def warning(code, message, location=None, partial=False):
    return ParsingWarning(
        code=code, message=message, location=location, affects_completeness=partial
    )


def enforce_limits(result: Extraction, settings: ParsingSettings, started: float):
    if len(result.blocks) > settings.max_blocks:
        raise DocumentError("block_limit", "Document exceeds the source block limit.", 413)
    if sum(len(block.text) for block in result.blocks) > settings.max_characters:
        raise DocumentError(
            "character_limit", "Document exceeds the extracted character limit.", 413
        )
    if sum(len(row) for block in result.blocks for row in block.rows) > settings.max_cells:
        raise DocumentError("cell_limit", "Document exceeds the table cell limit.", 413)
    if time.perf_counter() - started > settings.max_processing_seconds:
        raise DocumentError(
            "processing_timeout", "Document exceeded the processing time budget.", 413
        )


def markdown_cells(line: str):
    """Raw cell ranges; ignore escaped pipes and pipes inside inline code."""
    boundaries = []
    code_ticks = 0
    index = 0
    while index < len(line.rstrip("\r\n")):
        char = line[index]
        if char == "\\":
            index += 2
            continue
        if char == "`":
            end = index
            while end < len(line) and line[end] == "`":
                end += 1
            count = end - index
            code_ticks = 0 if count == code_ticks else (count if code_ticks == 0 else code_ticks)
            index = end
            continue
        if char == "|" and not code_ticks:
            boundaries.append(index)
        index += 1
    end = len(line.rstrip("\r\n"))
    points = [-1] + boundaries + [end]
    spans = [(left + 1, right) for left, right in zip(points, points[1:])]
    if boundaries and not line[: boundaries[0]].strip():
        spans = spans[1:]
    if boundaries and not line[boundaries[-1] + 1 : end].strip():
        spans = spans[:-1]
    for start, stop in spans:
        raw = line[start:stop]
        left = len(raw) - len(raw.lstrip())
        right = len(raw.rstrip())
        yield start + left, start + max(left, right)


def parse_markdown(data: bytes, settings: ParsingSettings) -> Extraction:
    text, encoding = decode_text(data, settings)
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    tokens = MarkdownIt("commonmark", {"html": False}).enable("table").parse(text)
    result = Extraction(encoding=encoding)
    ranges = []
    lists = []
    group = 0
    table_end = -1
    table_number = 0
    for index, token in enumerate(tokens):
        if token.type in {"bullet_list_open", "ordered_list_open"}:
            group += 1
            lists.append((group, token.type == "ordered_list_open"))
        if token.type in {"bullet_list_close", "ordered_list_close"}:
            lists.pop()
        if not token.map or token.map[0] < table_end:
            continue
        kind = {
            "heading_open": "heading",
            "paragraph_open": "list_item" if lists else "paragraph",
            "fence": "code",
            "code_block": "code",
            "table_open": "table",
        }.get(token.type)
        if not kind:
            continue
        first, last = token.map
        start, stop = offsets[first], offsets[last]
        raw = text[start:stop]
        block = RawBlock(raw, kind, SourceLocation(line_start=first + 1, line_end=last))
        if kind == "heading":
            block.heading_level = int(token.tag[1:])
            block.heading_title = tokens[index + 1].content
        if kind == "list_item":
            block.list_level = len(lists)
            block.list_group, block.list_ordered = lists[-1]
        if kind in {"paragraph", "list_item", "heading"}:
            inline = tokens[index + 1] if index + 1 < len(tokens) else token
            block.inline_code = [
                child.content for child in inline.children or [] if child.type == "code_inline"
            ]
        if kind == "table":
            table_end = last
            table_number += 1
            relative = 0
            for line_index in range(first, last):
                line = lines[line_index]
                cells = list(markdown_cells(line))
                if cells and all(re.fullmatch(r":?-{3,}:?", line[a:b]) for a, b in cells):
                    relative += len(line)
                    continue
                row_index = len(block.rows) + 1
                block.rows.append(
                    [
                        RawCell(
                            line[a:b],
                            relative + a,
                            relative + b,
                            SourceLocation(
                                line_start=line_index + 1,
                                line_end=line_index + 1,
                                table=table_number,
                                row=row_index,
                                cell=cell_index + 1,
                            ),
                        )
                        for cell_index, (a, b) in enumerate(cells)
                    ]
                )
                relative += len(line)
        ranges.append((start, stop, block))
    # Preserve every decoded character, including separators and unsupported syntax.
    cursor = 0
    for start, stop, block in sorted(ranges, key=lambda item: item[0]):
        if start < cursor:
            raise DocumentError("markdown_structure", "Overlapping Markdown source ranges.")
        if start > cursor:
            result.blocks.append(
                RawBlock(
                    text[cursor:start],
                    "unclassified",
                    SourceLocation(
                        line_start=text[:cursor].count("\n") + 1,
                        line_end=max(1, text[:start].count("\n")),
                    ),
                )
            )
        result.blocks.append(block)
        cursor = stop
    if cursor < len(text):
        result.blocks.append(
            RawBlock(
                text[cursor:],
                "unclassified",
                SourceLocation(
                    line_start=text[:cursor].count("\n") + 1,
                    line_end=len(lines),
                ),
            )
        )
    result.warnings.append(
        warning(
            "MARKDOWN_LITERAL_EVIDENCE",
            "Raw Markdown is retained; markup is not rendered and links are not followed.",
        )
    )
    return result


def parse_text(data: bytes, settings: ParsingSettings) -> Extraction:
    text, encoding = decode_text(data, settings)
    result = Extraction(encoding=encoding)
    lines = text.splitlines(keepends=True)
    current = []
    first = 1

    def flush(last):
        if current:
            raw = "".join(current)
            kind = "list_item" if re.match(r"^\s*(?:[-*•]|\d+[.)])\s+", raw) else "paragraph"
            result.blocks.append(
                RawBlock(
                    raw,
                    kind,
                    SourceLocation(line_start=first, line_end=last),
                    list_level=1 if kind == "list_item" else None,
                )
            )
            current.clear()

    for number, line in enumerate(lines, 1):
        boundary = re.match(r"^\s*(?:[-*•]\s|\d+[.)]\s|(?:[A-ZА-ЯЁ]{1,8}-\d+)\b)", line)
        if boundary or not line.strip():
            flush(number - 1)
            first = number
        if not current:
            first = number
        current.append(line)
        if not line.strip():
            flush(number)
    flush(len(lines))
    return result


def validate_docx_archive(data: bytes, settings: ParsingSettings):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > settings.max_archive_members:
                raise DocumentError("archive_limit", "DOCX archive has too many members.", 413)
            if sum(member.file_size for member in members) > settings.max_archive_bytes:
                raise DocumentError("archive_limit", "DOCX expanded size exceeds the limit.", 413)
            names = [member.filename for member in members]
            if len(names) != len(set(names)):
                raise DocumentError("archive_duplicate", "DOCX archive has duplicate members.")
            if not {"[Content_Types].xml", "word/document.xml"}.issubset(names):
                raise DocumentError("invalid_docx", "ZIP package is not a Word document.")
            for member in members:
                name = member.orig_filename  # Inspect before Windows separator normalization.
                if (
                    "\\" in name
                    or ":" in name
                    or PurePosixPath(name).is_absolute()
                    or ".." in PurePosixPath(name).parts
                ):
                    raise DocumentError("unsafe_archive", "DOCX has unsafe archive member paths.")
                if member.flag_bits & 1:
                    raise DocumentError(
                        "encrypted_docx", "Encrypted DOCX packages are unsupported."
                    )
                if member.file_size > max(member.compress_size, 1) * settings.max_compression_ratio:
                    raise DocumentError(
                        "archive_ratio", "DOCX compression ratio exceeds the limit.", 413
                    )
                if name.endswith((".xml", ".rels")):
                    xml = archive.read(member)
                    # Normalize NULs to detect declarations in UTF-16/32 XML as well.
                    folded = xml.replace(b"\x00", b"").upper()
                    if b"<!DOCTYPE" in folded or b"<!ENTITY" in folded:
                        raise DocumentError("unsafe_xml", "DTD/entity declarations are forbidden.")
            return names
    except (zipfile.BadZipFile, RuntimeError, OSError):
        raise DocumentError("corrupt_docx", "DOCX archive cannot be read reliably.")


def table_block(matrix, location, cell_locations=None):
    raw = ""
    rows = []
    for row_index, row in enumerate(matrix, 1):
        cells = []
        for cell_index, value in enumerate(row, 1):
            value = value or ""
            start = len(raw)
            raw += value
            specific = (
                cell_locations[row_index - 1][cell_index - 1]
                if cell_locations
                else location.model_copy()
            )
            specific.table = location.table
            specific.row, specific.cell = row_index, cell_index
            cells.append(RawCell(value, start, len(raw), specific))
            raw += "\t" if cell_index < len(row) else "\n"
        rows.append(cells)
    return RawBlock(raw, "table", location, rows=rows)


def parse_docx(data: bytes, settings: ParsingSettings) -> Extraction:
    names = validate_docx_archive(data, settings)
    started = time.perf_counter()
    try:
        document = Document(io.BytesIO(data))
        result = Extraction()
        paragraph_index = table_index = 0
        for item in document.iter_inner_content():
            if isinstance(item, Paragraph):
                paragraph_index += 1
                style = item.style.name if item.style else ""
                heading = re.match(r"Heading (\d+)$", style)
                numpr = item._p.xpath("./w:pPr/w:numPr")
                kind = (
                    "heading"
                    if heading
                    else (
                        "code"
                        if re.search(r"code|source", style, re.I)
                        else "list_item"
                        if numpr or style.startswith("List ")
                        else "paragraph"
                    )
                )
                levels = item._p.xpath("./w:pPr/w:numPr/w:ilvl/@w:val")
                result.blocks.append(
                    RawBlock(
                        item.text,
                        kind,
                        SourceLocation(paragraph=paragraph_index),
                        heading_level=int(heading[1]) if heading else None,
                        heading_title=item.text if heading else None,
                        list_level=int(levels[0]) + 1
                        if levels
                        else (1 if kind == "list_item" else None),
                    )
                )
            elif isinstance(item, Table):
                table_index += 1
                matrix = [[cell.text for cell in row.cells] for row in item.rows]
                result.blocks.append(table_block(matrix, SourceLocation(table=table_index)))
                if item._tbl.xpath(".//w:tc/w:tbl"):
                    result.warnings.append(
                        warning(
                            "DOCX_NESTED_TABLE",
                            "Nested tables are not fully represented.",
                            SourceLocation(table=table_index),
                            True,
                        )
                    )
                if item._tbl.xpath(".//w:gridSpan|.//w:vMerge"):
                    result.warnings.append(
                        warning(
                            "DOCX_MERGED_CELLS",
                            "Merged cells use the Word grid view; repeated cells may occur.",
                        )
                    )
            enforce_limits(result, settings, started)
        xml = document.element
        unsupported = xml.xpath(
            ".//w:drawing|.//w:pict|.//w:object|.//w:altChunk"
            "|.//w:ins|.//w:del|.//w:sdt|.//w:fldChar|.//w:footnoteReference"
        )
        extra_parts = any(
            re.match(r"word/(?:header|footer|footnotes|endnotes|comments)", name)
            or name.startswith("word/embeddings/")
            for name in names
        )
        if unsupported or extra_parts:
            result.warnings.append(
                warning(
                    "DOCX_UNSUPPORTED_CONTENT",
                    "Non-body or embedded content may be unextracted: drawings, objects, fields, "
                    "tracked changes, content controls, headers, footers and ancillary parts.",
                    partial=True,
                )
            )
        result.warnings.append(
            warning(
                "DOCX_NO_PAGINATION",
                "DOCX references use main-body paragraph/table indexes, not invented page numbers.",
            )
        )
        return result
    except DocumentError:
        raise
    except Exception:
        raise DocumentError("corrupt_docx", "Word document structure could not be parsed reliably.")


def pdf_reading_order(blocks, width):
    middle = width / 2
    left = [block for block in blocks if block.location.bbox[2] <= middle]
    right = [block for block in blocks if block.location.bbox[0] >= middle]
    overlap = any(
        a.location.bbox[1] < b.location.bbox[3] and b.location.bbox[1] < a.location.bbox[3]
        for a in left
        for b in right
    )
    if len(left) < 2 or len(right) < 2 or not overlap:
        return sorted(blocks, key=lambda b: (b.location.bbox[1], b.location.bbox[0])), False
    spanning = [block for block in blocks if block not in left and block not in right]
    pending = left + right
    ordered = []
    for anchor in sorted(spanning, key=lambda b: b.location.bbox[1]):
        before = [block for block in pending if block.location.bbox[3] <= anchor.location.bbox[1]]
        ordered.extend(
            sorted(
                before,
                key=lambda b: (
                    b.location.bbox[0] >= middle,
                    b.location.bbox[1],
                    b.location.bbox[0],
                ),
            )
        )
        pending = [block for block in pending if block not in before]
        ordered.append(anchor)
    ordered.extend(
        sorted(
            pending,
            key=lambda b: (b.location.bbox[0] >= middle, b.location.bbox[1], b.location.bbox[0]),
        )
    )
    return ordered, True


def parse_pdf(data: bytes, settings: ParsingSettings) -> Extraction:
    from app.document_processing.pdf_adapter import parse_pdf_impl

    return parse_pdf_impl(data, settings)
