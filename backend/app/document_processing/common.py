import hashlib
import json
import re
import unicodedata
from importlib.metadata import version
from pathlib import PureWindowsPath

from app.schemas.documents import ParsingSettings

PARSER_VERSION = "2.0.0"
PDF_PARSER_VERSION = "2.1.0"


class DocumentError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def normalize(text: str, *, code: bool = False) -> str:
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u00a0", " ")
    if code:
        return text  # Preserve indentation and JSON/example whitespace.
    return re.sub(r"\s+", " ", text).strip()


def stable_id(prefix: str, *parts) -> str:
    digest = hashlib.sha256(
        json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return prefix + "_" + digest[:32]


def cache_identity(data: bytes, fmt: str, settings: ParsingSettings) -> tuple[str, str]:
    fingerprint = hashlib.sha256(data).hexdigest()
    # Preserve existing non-PDF identity hashes; this legacy label is data, not a dependency.
    dependencies = {
        "PyMuPDF": "1.26.7",
        **{name: version(name) for name in ("python-docx", "markdown-it-py")},
    }
    parser_version = PARSER_VERSION
    if fmt == "pdf":
        parser_version = PDF_PARSER_VERSION
        dependencies = {name: version(name) for name in ("pypdf", "pdfplumber", "pdfminer.six")}

    return stable_id(
        "doc", fingerprint, fmt, parser_version, dependencies, settings.model_dump()
    ), fingerprint


def safe_filename(filename: str) -> str:
    if (
        not filename
        or len(filename) > 200
        or filename in {".", ".."}
        or any(ord(char) < 32 or char in '/\\<>:"|?*' for char in filename)
        or PureWindowsPath(filename).name != filename
        or filename.endswith((" ", "."))
    ):
        raise DocumentError(
            "unsafe_filename", "Use a simple filename without path components.", 400
        )
    return filename


def validate_input(data: bytes, filename: str, settings: ParsingSettings) -> str:
    safe_filename(filename)
    if not data:
        raise DocumentError("empty_file", "The document is empty.")
    if len(data) > settings.max_file_bytes:
        raise DocumentError("file_too_large", "Document exceeds the configured upload limit.", 413)
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension not in {"pdf", "md", "txt", "docx"}:
        raise DocumentError("unsupported_format", "Supported formats: PDF, MD, DOCX and TXT.", 415)
    if extension == "pdf" and not data.startswith(b"%PDF-"):
        raise DocumentError("format_mismatch", "The file does not have a PDF signature.")
    if extension == "docx" and not data.startswith(b"PK\x03\x04"):
        raise DocumentError("format_mismatch", "The file is not a DOCX ZIP package.")
    if extension in {"md", "txt"} and data.startswith(
        (b"%PDF-", b"PK\x03\x04", b"\x89PNG", b"\xff\xd8", b"\xd0\xcf\x11\xe0")
    ):
        raise DocumentError("format_mismatch", "Binary content does not match the text extension.")
    return extension


def decode_text(data: bytes, settings: ParsingSettings) -> tuple[str, str]:
    encoding = settings.text_encoding
    if encoding == "auto":
        # No unreliable encoding guessing. Legacy Cyrillic is an explicit opt-in.
        encoding = "utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8"
    try:
        text = data.decode(encoding, errors="strict")
    except UnicodeError:
        raise DocumentError(
            "decoding_failed", "Text decoding failed. Select UTF-8, cp1251 or koi8-r explicitly."
        )
    if any(ord(char) < 32 and char not in "\n\r\t\f" for char in text):
        raise DocumentError("binary_text", "Unexpected binary/control characters in text input.")
    if not text.strip():
        raise DocumentError("empty_text", "The document contains no readable text.")
    if len(text) > settings.max_characters:
        raise DocumentError(
            "character_limit", "Document exceeds the extracted character limit.", 413
        )
    return text, encoding
