import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from app.document_processing.common import DocumentError
from app.document_processing.engine import parse_document
from app.document_processing.evidence import all_references, retrieve_evidence
from app.schemas.documents import ParsedDocument, ParsingSettings


def atomic_json(path, text):
    path = Path(path)
    if path.name == ".env" or path.name.startswith(".env."):
        raise DocumentError("unsafe_output", "Refusing to overwrite an environment file.", 400)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".spectwin-", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Offline SpecTwin document processing; no LLM calls."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    parse = commands.add_parser("parse")
    parse.add_argument("input", type=Path)
    parse.add_argument("--output", required=True, type=Path)
    parse.add_argument(
        "--encoding", choices=["auto", "utf-8", "utf-8-sig", "cp1251", "koi8-r"], default="auto"
    )
    parse.add_argument("--chunk-characters", type=int, default=2400)
    parse.add_argument("--overlap-characters", type=int, default=160)
    evidence = commands.add_parser("evidence")
    evidence.add_argument("document", type=Path, help="Previously parsed JSON artifact")
    evidence.add_argument("source_id")
    args = parser.parse_args(argv)
    try:
        if args.command == "parse":
            settings = ParsingSettings(
                text_encoding=args.encoding,
                chunk_characters=args.chunk_characters,
                overlap_characters=args.overlap_characters,
            )
            if args.input.resolve() == args.output.resolve():
                raise DocumentError(
                    "unsafe_output", "Output must not overwrite the input document.", 400
                )
            with args.input.open("rb") as stream:
                data = stream.read(settings.max_file_bytes + 1)
            parsed = parse_document(data, args.input.name, settings)
            atomic_json(args.output, parsed.model_dump_json(indent=2))
            print(
                json.dumps(
                    {
                        "document_id": parsed.content.document_id,
                        "status": parsed.content.status,
                        "statistics": parsed.content.statistics.model_dump(),
                        "warnings": [warning.model_dump() for warning in parsed.content.warnings],
                    },
                    ensure_ascii=True,
                    indent=2,
                )
            )
            return 1 if parsed.content.status == "failed" else 0
        parsed = ParsedDocument.model_validate_json(args.document.read_bytes())
        ref = next(
            (ref for ref in all_references(parsed.content) if ref.source_id == args.source_id), None
        )
        if ref is None:
            raise DocumentError("source_not_found", "Evidence source not found.", 404)
        print(
            json.dumps(
                retrieve_evidence(parsed.content, [ref]).model_dump(mode="json"),
                ensure_ascii=True,
                indent=2,
            )
        )
        return 0
    except DocumentError as exc:
        print(
            json.dumps({"code": exc.code, "message": exc.message, "processing_status": "failed"}),
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError):
        print(
            json.dumps(
                {"code": "invalid_input", "message": "Input, output or settings are invalid."}
            ),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
