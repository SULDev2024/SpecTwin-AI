"""Read-only federation of completed coordinator submissions. No imports or DB writes."""

import hashlib
import json
import os
import sqlite3
from pathlib import Path

from app.document_processing.common import DocumentError
from app.knowledge_graph.engine import GraphEngine
from app.schemas.graphs import KnowledgeGraph
from app.schemas.intelligence import AnalysisResult
from app.schemas.investigations import InvestigationResult
from app.schemas.reports import ReportData, ReportManifest
from app.storage.documents import DocumentRepository
from app.storage.reports import ReportStore

ROOT = Path(__file__).resolve().parents[3]


class SubmissionCatalog:
    def __init__(self, root=None):
        self.root = root or ROOT
        self.archive = self.root / "docs/artifacts/stage-13b"

    def safe(self, path, root):
        if not path.resolve().is_relative_to(root.resolve()) or any(
            p.is_symlink() or p.is_junction() for p in (path, *path.parents)
        ):
            raise DocumentError("unsafe_submission", "Submission path is unsafe.", 409)
        return path

    def entries(self):
        result = []
        if not self.archive.exists():
            return result
        # Discover nested CLI namespaces too, without following links or unbounded traversal.
        self.safe(self.archive, self.root)
        paths = []
        for count, (directory, children, files) in enumerate(
            os.walk(self.archive, followlinks=False)
        ):
            if count >= 10000:
                break
            children[:] = sorted(
                name
                for name in children
                if not (Path(directory) / name).is_symlink()
                and not (Path(directory) / name).is_junction()
            )
            if "submission-manifest.json" in files:
                paths.append(Path(directory) / "submission-manifest.json")
        for path in sorted(paths)[:1000]:
            try:
                directory = self.safe(path.parent, self.archive)
                self.safe(path, self.archive)
                if path.stat().st_size > 10_000_000:
                    continue
                receipt = json.loads(path.read_bytes())
                manifest_path = self.safe(directory / "report-manifest.json", self.archive)
                manifest = ReportManifest.model_validate_json(manifest_path.read_bytes())
                report_path = self.safe(directory / "report.json", self.archive)
                artifact = next(a for a in manifest.output_files if a.format == "json")
                if (
                    artifact.filename != "report.json"
                    or report_path.stat().st_size != artifact.bytes
                ):
                    continue
                raw = report_path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != artifact.sha256:
                    continue
                report = ReportData.model_validate_json(raw)
                if report.metadata.report_id != manifest.report_id:
                    continue
                documents = DocumentRepository(directory / "source-artifacts")
                self.safe(documents.root, self.archive)
                parsed = documents.get(report.metadata.document_id)
                if (
                    parsed.content.fingerprint != report.metadata.document_fingerprint
                    or receipt.get("document_fingerprint", parsed.content.fingerprint)
                    != parsed.content.fingerprint
                ):
                    continue
                suffix = directory.relative_to(self.archive)
                store = self.root / "data/intelligence/stage13b-workspace" / suffix
                if not (store / "intelligence.sqlite3").is_file():
                    store = directory / "working-artifacts"
                self.safe(store, self.root)
                result.append(
                    dict(
                        directory=directory,
                        store=store,
                        report=report,
                        manifest=manifest,
                        document=parsed,
                        receipt=receipt,
                    )
                )
            except (OSError, ValueError, StopIteration, DocumentError):
                # A malformed/incomplete publication cannot hide other valid runs.
                continue
        return sorted(result, key=lambda e: e["report"].metadata.generated_at, reverse=True)

    def select(self, document_id=None, run_id=None, *, entries=None):
        return next(
            (
                e
                for e in (self.entries() if entries is None else entries)
                if (not document_id or e["document"].content.document_id == document_id)
                and (not run_id or e["report"].metadata.report_id == run_id)
            ),
            None,
        )

    def official(self, *, entries=None):
        # The immutable official archive identifies the source; newer compatible publications
        # supply its current view. Never replace another document with a same-named upload.
        pointer = self.safe(
            self.archive / "full-v2t/submission-report-final-v2/report.json", self.archive
        )
        if not pointer.is_file():
            return None
        meta = json.loads(pointer.read_bytes())["metadata"]
        return next(
            (
                e
                for e in (self.entries() if entries is None else entries)
                if e["report"].metadata.document_id == meta["document_id"]
                and e["report"].metadata.document_fingerprint == meta["document_fingerprint"]
                and not e["report"].metadata.synthetic
            ),
            None,
        )

    def read(self, entry, table, identity, schema):
        assert table in {"runs", "knowledge_graphs", "investigations"}
        path = self.safe(entry["store"] / "intelligence.sqlite3", self.root)
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            columns = "body" if table == "runs" else "body,checksum"
            row = db.execute(f"SELECT {columns} FROM {table} WHERE id=?", (identity,)).fetchone()
        if not row or (len(row) > 1 and hashlib.sha256(row[0].encode()).hexdigest() != row[1]):
            raise DocumentError("submission_corrupt", "Submission record integrity differs.", 409)
        return schema.model_validate_json(row[0])

    def bundle(self, entry, *, entries=None):
        from app.api.workbench import WorkbenchData, summary

        report, document = entry["report"], entry["document"]
        meta = report.metadata
        analysis = (
            self.read(entry, "runs", meta.analysis_id, AnalysisResult) if meta.analysis_id else None
        )
        graph = (
            self.read(entry, "knowledge_graphs", meta.graph_id, KnowledgeGraph)
            if meta.graph_id
            else None
        )
        investigations = (
            [self.read(entry, "investigations", meta.investigation_id, InvestigationResult)]
            if meta.investigation_id
            else []
        )
        if analysis and (
            analysis.analysis_id != meta.analysis_id
            or analysis.request.document_id != meta.document_id
            or analysis.document_fingerprint != document.content.fingerprint
            or analysis.parser_version != document.content.parser_version
        ):
            raise DocumentError("submission_mismatch", "Analysis source differs.", 409)
        if graph:
            if graph.graph_id != meta.graph_id or graph.metadata.document_id != meta.document_id:
                raise DocumentError("submission_mismatch", "Graph source differs.", 409)
            GraphEngine(graph, document.content)
        for investigation in investigations:
            if (
                investigation.document_id != meta.document_id
                or investigation.document_fingerprint != meta.document_fingerprint
                or investigation.analysis.analysis_id != meta.analysis_id
            ):
                raise DocumentError("submission_mismatch", "Investigation source differs.", 409)
        reports, manifests = [report], [entry["manifest"]]
        related_id = entry["receipt"].get("source_report_id")
        if related_id and report.configuration and report.configuration.profile == "executive":
            related = self.select(run_id=related_id, entries=entries)
            if (
                related
                and related["report"].metadata.analysis_id == meta.analysis_id
                and related["report"].metadata.document_fingerprint == meta.document_fingerprint
            ):
                reports.append(related["report"])
                manifests.append(related["manifest"])
        return WorkbenchData(
            model=analysis.model if analysis else "gemini-2.5-flash",
            workspace=dict(
                key="local", read_only=True, provenance="persisted_coordinator_submission"
            ),
            documents=[summary(document)],
            document=document,
            analysis=analysis,
            graph=graph,
            investigations=investigations,
            passports=[x.passport for x in report.passports],
            corrections=[x.workspace for x in report.corrections],
            reports=reports,
            manifests=manifests,
            verifications=[x.result for x in report.formal],
            simulations=[x.result for x in report.simulations],
            limitations=[x.message for x in report.limitations]
            + ["Archived run is read-only. Missing formal models/scenarios were not executed."],
        )

    def download(self, entry, format):
        artifact = next((a for a in entry["manifest"].output_files if a.format == format), None)
        if not artifact or artifact.filename != "report." + format:
            raise DocumentError("report_format_unavailable", "Report format unavailable.", 404)
        path = ReportStore(entry["directory"])._safe(entry["directory"] / artifact.filename)
        if (
            path.stat().st_size != artifact.bytes
            or hashlib.sha256(path.read_bytes()).hexdigest() != artifact.sha256
        ):
            raise DocumentError("report_corrupt", "Report integrity differs.", 409)
        return path


class FederatedDocuments(DocumentRepository):
    def __init__(self, repository, catalog):
        super().__init__(repository.root, repository.settings)
        self.catalog = catalog

    def get(self, document_id):
        try:
            return super().get(document_id)
        except DocumentError as exc:
            if exc.code != "document_not_found":
                raise
            entry = self.catalog.select(document_id)
            if not entry:
                raise
            return entry["document"]

    def list(self, offset=0, limit=50, *, entries=None):
        from app.api.workbench import summary

        inventory = {d.document_id: d for d in super().list(0, 10000)}
        for entry in self.catalog.entries() if entries is None else entries:
            doc = entry["document"]
            inventory.setdefault(doc.content.document_id, summary(doc))
        return sorted(inventory.values(), key=lambda d: d.document_id)[offset : offset + limit]
