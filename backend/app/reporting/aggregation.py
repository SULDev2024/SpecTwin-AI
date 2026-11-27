"""Calculate statistics once, preserve missingness and construct Russian report sections."""

import hashlib
import json
from collections import Counter
from pathlib import Path, PureWindowsPath
from time import perf_counter

from app.document_processing.common import DocumentError, stable_id
from app.document_processing.evidence import validate_reference
from app.reporting.localization import ru
from app.reporting.quality import executive, expression_text, review
from app.reporting.security import sanitize
from app.schemas.reports import (
    ReportClarification,
    ReportCorrectionSummary,
    ReportCoverage,
    ReportData,
    ReportDocumentSummary,
    ReportEvidence,
    ReportEvidencePassport,
    ReportExecutiveSummary,
    ReportFinding,
    ReportFormalVerification,
    ReportGraphSummary,
    ReportLimitation,
    ReportMetadata,
    ReportMetrics,
    ReportRequirementAssessment,
    ReportSection,
    ReportSimulationSummary,
)
from app.storage.intelligence import canonical_hash


def location(ref):
    loc = ref.location
    fields = loc.model_dump(mode="json")
    parts = [f"{k}={v}" for k, v in fields.items() if v is not None and v != []]
    return f"{ref.source_id}; блок {ref.block_id}; [{ref.start}:{ref.end}]; " + "; ".join(parts)


def aggregate(request, inputs, secrets=()):
    started = perf_counter()
    parsed, analysis, graph = inputs["parsed"], inputs["analysis"], inputs["graph"]
    doc = parsed.content
    config = request.configuration
    requirements, findings = [], []
    if analysis and (
        len(analysis.requirements) > config.max_requirements
        or len(analysis.findings) > config.max_findings
    ):
        raise DocumentError(
            "report_inventory_limit", "Report inventory exceeds configured limit.", 413
        )
    limitations = list(inputs["limitations"])
    limitations.extend(
        [
            ReportLimitation(
                code="stage3b_unresolved",
                message=(
                    "Проверка полного официального документа в Stage 3B остается незавершенной."
                ),
            ),
            ReportLimitation(
                code="source_not_semantics",
                message=(
                    "Подлинность цитаты не доказывает правильность смысловог"
                    "о вывода. Предложения и локальные согласования не являю"
                    "тся подтвержденными бизнес решениями."
                ),
            ),
            ReportLimitation(
                code="localization",
                message=(
                    "Заголовки и системные метки локализованы. Произвольные "
                    "исходные тексты и цитаты сохранены без автоматического "
                    "перевода."
                ),
            ),
        ]
    )
    if not analysis:
        limitations.append(
            ReportLimitation(
                code="no_semantic_analysis",
                message=(
                    "Семантический анализ не предоставлен. Кандидаты парсера"
                    " не являются проверенными требованиями."
                ),
            )
        )
    passports = {p.finding_id: p for p in inputs["passports"]}
    workspaces = inputs["corrections"]
    assessments = {a.requirement_id: a for a in analysis.assessments} if analysis else {}
    for r in analysis.requirements if analysis else []:
        for e in r.evidence:
            validate_reference(doc, e.reference)
        requirements.append(
            ReportRequirementAssessment(
                requirement_id=r.requirement_id,
                original_identifier=r.original_identifier,
                original_text=r.original_source_text,
                statement=r.statement,
                category=r.category,
                sources=[e.reference for e in r.evidence],
                assessment=assessments.get(r.requirement_id),
                finding_ids=[
                    f.finding_id for f in analysis.findings if r.requirement_id in f.requirement_ids
                ],
            )
        )
    for f in analysis.findings if analysis else []:
        for e in f.evidence:
            validate_reference(doc, e.reference)
        findings.append(
            ReportFinding(
                finding=f,
                evidence=[
                    ReportEvidence(
                        reference=e.reference,
                        cited_quote=e.cited_quote,
                        evidence_scope=e.evidence_scope,
                    )
                    for e in f.evidence
                ],
                passport_status=passports[f.finding_id].decision.status
                if f.finding_id in passports
                else "not_run",
                correction_statuses=[
                    w.status for w in workspaces if w.finding.finding_id == f.finding_id
                ],
            )
        )
    # Supplied passport findings without an analysis remain explicitly attributed intake records.
    if not analysis:
        for p in inputs["passports"]:
            findings.append(
                ReportFinding(
                    finding=p.finding,
                    evidence=[
                        ReportEvidence(
                            reference=e.reference,
                            cited_quote=e.cited_quote,
                            evidence_scope=e.evidence_scope,
                        )
                        for e in p.finding.evidence
                    ],
                    passport_status=p.decision.status,
                    correction_statuses=[
                        w.status for w in workspaces if w.finding.finding_id == p.finding_id
                    ],
                )
            )
    rejected = (
        [dict(origin="current", **r.model_dump(mode="json")) for r in analysis.rejected]
        if analysis
        else []
    )
    historical = (
        analysis.context_manifest.get("prior_consistency_rejections", []) if analysis else []
    )
    rejected.extend(dict(origin="historical", **r) for r in historical)
    supplied = set(analysis.coverage.extraction_source_block_ids) if analysis else set()
    valid_blocks = {b.block_id for b in doc.blocks}
    if not supplied <= valid_blocks:
        raise DocumentError(
            "report_coverage_mismatch", "Coverage contains foreign source blocks.", 409
        )
    reviewed = set(analysis.coverage.global_section_ids) if analysis else set()
    consistency = bool(
        analysis
        and "global" in analysis.completed_steps
        and not any(r.stage == "global" for r in analysis.rejected)
    )
    formal = inputs["formal"]
    simulations = inputs["simulations"]
    nonblank = {b.block_id for b in doc.blocks if b.original_text.strip()}
    assessed_blocks = {
        e.reference.block_id
        for requirement in (analysis.requirements if analysis else [])
        if requirement.requirement_id in assessments
        for e in requirement.evidence
    }
    coverage = ReportCoverage(
        nonblank_source_blocks=len(nonblank),
        blank_source_blocks=len(doc.blocks) - len(nonblank),
        individually_assessed_source_blocks=len(assessed_blocks & nonblank),
        unassessed_nonblank_source_blocks=len(nonblank - assessed_blocks),
        total_source_blocks=len(doc.blocks),
        supplied_source_blocks=len(supplied),
        unassessed_source_blocks=len(doc.blocks) - len(supplied),
        supplied_block_ids=sorted(supplied),
        semantic_requirements=len(requirements),
        individually_assessed=len(set(assessments) & {r.requirement_id for r in requirements}),
        reviewed_section_ids=sorted(reviewed),
        unassessed_section_ids=[s.section_id for s in doc.sections if s.section_id not in reviewed],
        consistency_complete=consistency,
        passport_count=len(passports),
        executable_rules=sum(len(v.rules) for v in formal),
        executed_simulations=sum(v.metrics.executed_events > 0 for v in simulations),
    )
    status = "document_only" if not analysis else "partial"
    if (
        analysis
        and analysis.status == "completed"
        and len(supplied) == len(doc.blocks)
        and consistency
        and len(assessments) == len(requirements)
        and not analysis.coverage.partial_reasons
    ):
        status = "completed"
    if analysis:
        limitations.extend(
            ReportLimitation(code="analysis_limitation", message=m)
            for m in dict.fromkeys(analysis.limitations + analysis.coverage.partial_reasons)
        )
    for field, code, text in (
        (
            formal,
            "formal_unavailable",
            "Совместимая математическая проверка отсутствует или не выполнялась.",
        ),
        (
            simulations,
            "simulation_unavailable",
            "Совместимая поведенческая симуляция не выполнялась.",
        ),
        (inputs["passports"], "passports_unavailable", "Паспорта доказательств не предоставлены."),
        (workspaces, "corrections_unavailable", "Рабочие области исправления не предоставлены."),
    ):
        if not field:
            limitations.append(ReportLimitation(code=code, message=text))
    graph_summary = None
    if graph:
        kinds = {
            "Requirement",
            "FunctionalRequirement",
            "NonFunctionalRequirement",
            "BusinessRule",
            "AcceptanceCriterion",
            "APIContract",
            "DataDefinition",
        }
        graph_summary = ReportGraphSummary(
            graph_id=graph.graph_id,
            mode=graph.metadata.mode,
            nodes=len(graph.nodes),
            edges=len(graph.edges),
            requirement_nodes=sum(n.type.value in kinds for n in graph.nodes),
            relationships=dict(Counter(e.type.value for e in graph.edges)),
            potential_contradictions=sum(
                e.type.value == "POTENTIALLY_CONTRADICTS" for e in graph.edges
            ),
            acceptance_linked_requirements=len(
                {e.source for e in graph.edges if e.type.value == "TESTED_BY"}
            ),
            limitations=graph.metadata.limitations + [i.message for i in graph.validation],
        )
    else:
        limitations.append(
            ReportLimitation(code="graph_unavailable", message="Совместимый граф не предоставлен.")
        )
    clarifications = []
    seen = set()
    for w in workspaces:
        for q in w.questions:
            answers = [a for a in w.answers if a.question_id == q.question_id]
            if answers and answers[-1].disposition not in {"unresolved", "defer"}:
                continue
            key = (w.finding.finding_id, tuple(sorted(w.proposal.requirement_ids)), q.text.strip())
            if key not in seen:
                seen.add(key)
                clarifications.append(
                    ReportClarification(
                        finding_id=w.finding.finding_id,
                        requirement_ids=w.proposal.requirement_ids,
                        question=q.text,
                        why=q.why,
                        status=w.status,
                        sources=q.sources,
                        alternatives=q.supported_interpretations,
                    )
                )
    if analysis:
        for q in analysis.clarification_questions:
            key = (None, tuple(sorted(q.requirement_ids)), q.text.strip())
            if key not in seen:
                seen.add(key)
                clarifications.append(
                    ReportClarification(
                        finding_id=None,
                        requirement_ids=q.requirement_ids,
                        question=q.text,
                        why="Исходный вопрос из анализа",
                        status="awaiting_clarification",
                        sources=[],
                    )
                )
    summary = ReportExecutiveSummary(
        requirement_count=len(requirements),
        assessed_count=coverage.individually_assessed,
        potential_findings=len(findings),
        supported_findings=sum(
            p.decision.status == "supported_finding" for p in passports.values()
        ),
        rejected_findings=sum(
            r["origin"] == "current" and r.get("kind") == "finding" for r in rejected
        ),
        historical_rejections=len(historical),
        clarification_count=len(clarifications),
        approved_corrections=sum(w.approval is not None for w in workspaces),
        applied_corrections=sum(w.revision is not None for w in workspaces),
        readiness=(
            "Недостаточно подтвержденных данных для положительного р"
            "ешения о готовности полного документа к разработке и те"
            "стированию."
        ),
    )
    hashes = {
        k: canonical_hash(
            v.model_dump(mode="json")
            if hasattr(v, "model_dump")
            else [x.model_dump(mode="json") for x in v]
        )
        for k, v in inputs.items()
        if k not in {"parsed", "limitations", "synthetic"} and v is not None
    }
    hashes["document"] = canonical_hash(doc.model_dump(mode="json"))
    source_files = sorted(Path(__file__).parent.glob("*.py"))
    source_identity = hashlib.sha256(
        "".join(hashlib.sha256(p.read_bytes()).hexdigest() for p in source_files).encode()
    ).hexdigest()
    report_id = stable_id("report", hashes, config.model_dump(mode="json"), "10.1", source_identity)
    metadata = ReportMetadata(
        engine_versions=dict(
            parser=doc.parser_version,
            analysis_schema=analysis.schema_version if analysis else "not_run",
            z3=formal[0].solver_version if formal else "not_run",
            simpy=simulations[0].simpy_version if simulations else "not_run",
        ),
        report_id=report_id,
        document_id=doc.document_id,
        document_fingerprint=doc.fingerprint,
        document_version=doc.fingerprint,
        analysis_id=analysis.analysis_id if analysis else None,
        investigation_id=inputs["investigation"].investigation_id
        if inputs["investigation"]
        else None,
        graph_id=graph.graph_id if graph else None,
        verification_ids=[v.verification_id for v in formal],
        simulation_ids=[s.simulation_id for s in simulations],
        passport_ids=[p.passport_id for p in passports.values()],
        correction_ids=[w.correction_id for w in workspaces],
        agent_source_identity=source_identity,
        model=analysis.model if analysis else None,
        provenance=analysis.execution_provenance if analysis else ["deterministic_document_only"],
        analysis_status=status,
        synthetic=inputs["synthetic"],
    )
    report = ReportData(
        configuration=config,
        metadata=metadata,
        document=ReportDocumentSummary(
            candidate_mapping=[
                dict(
                    candidate_id=x.candidate_id,
                    original_identifier=x.explicit_id,
                    text=x.original_text,
                    sources=[s.model_dump(mode="json") for s in x.sources],
                )
                for x in doc.requirements
            ],
            filename=PureWindowsPath(parsed.metadata.original_filename).name,
            format=doc.file_format,
            file_bytes=parsed.metadata.file_size,
            pages=len(doc.pages) if doc.file_format == "pdf" else None,
            sections=len(doc.sections),
            tables=len(doc.tables),
            blocks=len(doc.blocks),
            candidates=len(doc.requirements),
            semantic_requirements=len(requirements),
            parsing_warnings=[w.message for w in doc.warnings],
        ),
        summary=summary,
        requirements=requirements,
        findings=findings,
        rejected=rejected,
        graph=graph_summary,
        formal=[ReportFormalVerification(result=v) for v in formal],
        simulations=[ReportSimulationSummary(result=s) for s in simulations],
        passports=[ReportEvidencePassport(passport=p) for p in passports.values()],
        corrections=[ReportCorrectionSummary(workspace=w) for w in workspaces],
        clarifications=clarifications,
        coverage=coverage,
        limitations=limitations,
        sections=[],
        input_hashes=hashes,
        metrics=ReportMetrics(
            historical_inference=[m.model_dump(mode="json") for m in analysis.metrics.requests]
            if analysis
            else []
        ),
    )
    review(report)
    report.sections = executive(report) + sections(report, inputs)
    contents = ReportSection(
        section_id="contents", title="Содержание", headers=["Раздел", "Содержание"]
    )
    report.sections.insert(2, contents)
    contents.rows = [
        [str(i + 1), s.title]
        for i, s in enumerate(report.sections)
        if s.section_id
        in {
            "executive-1",
            "executive-2",
            "summary",
            "document",
            "methods",
            "registry",
            "global",
            "formal",
            "simulation",
            "passports",
            "corrections",
            "limitations",
        }
    ]
    if config.profile == "executive":
        from app.reporting.executive import build

        report.sections = build(report)
    report.metrics.aggregation_seconds = perf_counter() - started
    cleaned, count = sanitize(report.model_dump(mode="json"), secrets)
    report = ReportData.model_validate_json(json.dumps(cleaned, ensure_ascii=False))
    report.redactions = count
    if count:
        report.limitations.append(
            ReportLimitation(
                code="redacted",
                message=(
                    "Чувствительные данные в отображаемых текстах скрыты. "
                    "Первичные источники не изменены."
                ),
            )
        )
        report.sections.append(
            ReportSection(
                section_id="redacted",
                title="Защита данных",
                paragraphs=[
                    "Некоторые отображаемые строки маскированы из соображений безопасности."
                ],
            )
        )
    return report


def sections(r, inputs):
    def section(id, title, paragraphs=(), headers=(), rows=()):
        return ReportSection(
            section_id=id,
            title=title,
            paragraphs=list(paragraphs),
            headers=list(headers),
            rows=list(rows),
        )

    s, c = r.summary, r.coverage
    rejected_in_registry = sum(item.passport_status.startswith("rejected") for item in r.findings)
    overview = [
        ["Семантические требования", str(s.requirement_count)],
        ["Индивидуальные оценки", str(s.assessed_count)],
        [
            "Покрытие индивидуальных оценок",
            f"{c.individually_assessed} / {c.semantic_requirements} "
            f"({100 * c.individually_assessed / max(1, c.semantic_requirements):.2f}%)",
        ],
        [
            "Глобальная согласованность",
            "Выполнена"
            if c.consistency_complete
            else "Частично"
            if c.reviewed_section_ids
            else "Не выполнялась",
        ],
        [
            "Реестр замечаний (включая отклоненные)"
            if rejected_in_registry
            else "Потенциальные замечания",
            f"{s.potential_findings} ({s.potential_findings - rejected_in_registry} "
            f"потенциальных; {rejected_in_registry} отклонено)"
            if rejected_in_registry
            else str(s.potential_findings),
        ],
        ["Поддержано доступной проверкой", str(s.supported_findings)],
        ["Отклоненные записи текущего анализа", str(s.rejected_findings)],
        ["Исторические отклонения", str(s.historical_rejections)],
        ["Исходные блоки в контексте", f"{c.supplied_source_blocks} / {c.total_source_blocks}"],
        ["Блоки вне контекста (включая пустые)", str(c.unassessed_source_blocks)],
        ["Непустые исходные блоки", str(c.nonblank_source_blocks)],
        ["Пустые блоки-разделители", str(c.blank_source_blocks)],
        [
            "Блоки с индивидуально оцененными требованиями",
            str(c.individually_assessed_source_blocks),
        ],
        [
            "Непустые блоки без связи с индивидуальной оценкой",
            str(c.unassessed_nonblank_source_blocks),
        ],
        ["Одобренные исправления", str(s.approved_corrections)],
        ["Примененные редакции", str(s.applied_corrections)],
    ]
    result = [
        section(
            "summary",
            "Резюме проверки",
            [
                s.readiness,
                "СИНТЕТИЧЕСКАЯ ДЕМОНСТРАЦИЯ. Не результаты анализа банковского документа."
                if r.metadata.synthetic
                else "Потенциальные замечания не приравниваются к подтвержденным дефектам.",
                "Статус анализа: " + ru(r.metadata.analysis_status),
            ],
            ["Показатель", "Фактическое значение"],
            overview,
        )
    ]
    result.append(
        section(
            "document",
            "Паспорт документа",
            headers=["Показатель", "Значение"],
            rows=[
                ["Файл", r.document.filename],
                ["Формат", r.document.format],
                ["Размер байт", str(r.document.file_bytes)],
                ["Отпечаток SHA256", r.metadata.document_fingerprint],
                ["Страницы", str(r.document.pages) if r.document.pages else "Не применимо"],
                ["Разделы", str(r.document.sections)],
                ["Таблицы", str(r.document.tables)],
                ["Блоки", str(r.document.blocks)],
                ["Кандидаты парсера", str(r.document.candidates)],
                [
                    "Замечания парсера",
                    "\n".join(r.document.parsing_warnings) or "Нет зарегистрированных",
                ],
            ],
        )
    )
    result.append(
        section(
            "methods",
            "Методика и выполненные этапы",
            paragraphs=[
                (
                    "Детерминированный разбор выполнен. Семантические выводы"
                    " включены только из совместимого сохраненного анализа."
                ),
                (
                    "Граф, Z3, SimPy и паспорта представлены только при нали"
                    "чии реальных совместимых артефактов. Наличие библиотеки"
                    " не означает выполненную проверку."
                ),
                (
                    "Роли LangGraph используют общие результаты и не являютс"
                    "я независимыми мнениями моделей. Сертификация по станда"
                    "ртам не заявляется."
                ),
                (
                    "Генерация этого отчета не выполняет запросы к Gemini. П"
                    "роизвольные исходные повествовательные тексты не перево"
                    "дились."
                ),
            ],
        )
    )
    for i, req in enumerate(r.requirements):
        rows = (
            [
                [ru(x.criterion), ru(x.outcome), x.reason or "Без отдельного пояснения"]
                for x in req.assessment.criteria
            ]
            if req.assessment
            else [["Все критерии", "Не оценено", "Индивидуальная оценка не предоставлена"]]
        )
        result.append(
            section(
                f"req-{i}",
                f"Требование {req.original_identifier or 'R' + str(i + 1)} — {req.statement[:80]}",
                [
                    "Стабильный идентификатор: " + req.requirement_id,
                    "Категория: " + ru(req.category),
                    "Исходная формулировка: " + req.original_text,
                    "Источники: " + "\n".join(location(x) for x in req.sources),
                    "Связанные замечания: " + (", ".join(req.finding_ids) or "Не зарегистрированы"),
                ],
                ["Критерий", "Оценка", "Пояснение"],
                rows,
            )
        )
    if not r.requirements:
        result.append(
            section(
                "candidates",
                "Кандидаты парсера без семантической оценки",
                headers=["Идентификатор", "Исходный идентификатор", "Исходный текст"],
                rows=[
                    [x["candidate_id"], x["original_identifier"] or "Не задан", x["text"]]
                    for x in r.document.candidate_mapping
                ],
            )
        )
        result.append(
            section(
                "requirements",
                "Индивидуальная оценка требований",
                [
                    (
                        "Семантические требования и индивидуальные оценки не пре"
                        "доставлены. Кандидаты парсера не оценивались по качеств"
                        "у."
                    )
                ],
            )
        )
    result.append(
        section(
            "registry",
            "Консолидированные проблемы — темы для решения",
            headers=["Тема", "Классификация", "Наблюдения / критерии"],
            rows=[
                [
                    f.title,
                    f.classification,
                    str(len(f.finding_ids)) + " / " + ", ".join(ru(c) for c in f.criteria),
                ]
                for f in r.issue_groups
            ],
            paragraphs=[]
            if r.findings
            else ["Совместимых принятых замечаний нет. Это не доказывает отсутствие дефектов."],
        )
    )
    for i, f in enumerate(r.issue_groups):
        result.append(
            section(
                f"issue-{i}",
                f"Проблема {i + 1} — {f.title}",
                [
                    "Классификация: " + f.classification,
                    "Критерии сохранённых индивидуальных оценок: "
                    + ", ".join(ru(c) for c in f.criteria),
                    "Исходные наблюдения (не независимые дефекты): " + ", ".join(f.finding_ids),
                    "Потенциальные последствия: " + f.consequence,
                    "Источники проверяют цитату, но не подтверждают смысловой вывод.",
                ]
                + ["Цитата: " + e.quote + "\nИсточник: " + location(e) for e in f.sources],
                ["Элемент", "Предложение для согласования"],
                [
                    ["Исходное требование", f.original],
                    ["Проблема", f.problem],
                    ["Предлагаемое уточнение / исправление", f.proposed_correction],
                    ["Предлагаемый приёмочный тест", f.acceptance_test],
                ],
            )
        )
    result.append(
        section(
            "observation-trace",
            "Трассировка наблюдений и отклонённые гипотезы",
            [
                "Сохранённые AI-оценки не переписаны. Редакционное ревью отделено от паспорта. "
                "Полные пояснения и цитаты остаются в JSON."
            ],
            ["Наблюдение / критерий", "Ревью", "Примечание"],
            [
                [
                    f.finding.finding_id + " / " + ru(f.finding.criterion),
                    f.review_status,
                    f.review_note or ("Группа: " + (f.issue_group_id or "не назначена")),
                ]
                for f in r.findings
            ],
        )
    )
    result.append(
        section(
            "global",
            "Согласованность набора требований",
            [
                "Проверка полного набора завершена: "
                + ("Да в указанной области" if c.consistency_complete else "Нет"),
                "Рассмотренные разделы: "
                + (", ".join(c.reviewed_section_ids) or "Не зарегистрированы"),
                "Неоцененные разделы: "
                + (", ".join(c.unassessed_section_ids) or "Нет по зарегистрированному охвату"),
                "Замечания глобальной фазы: "
                + ", ".join(
                    f.finding.finding_id
                    for f in r.findings
                    if any(p.rsplit("_", 1)[-1] == "global" for p in f.finding.provenance)
                ),
            ],
        )
    )
    result.append(
        section(
            "graph",
            "Граф зависимостей и прослеживаемость",
            headers=["Показатель", "Значение"],
            rows=(
                [
                    ["Режим графа", r.graph.mode],
                    ["Узлы", str(r.graph.nodes)],
                    ["Связи", str(r.graph.edges)],
                    ["Узлы требований включая кандидатов", str(r.graph.requirement_nodes)],
                    ["Потенциальные противоречия", str(r.graph.potential_contradictions)],
                    ["Требования со связью TESTED_BY", str(r.graph.acceptance_linked_requirements)],
                ]
                + [[kind, str(count)] for kind, count in r.graph.relationships.items()]
            )
            if r.graph
            else [],
            paragraphs=r.graph.limitations if r.graph else ["Совместимый граф отсутствует."],
        )
    )
    result.append(
        section(
            "formal",
            "Математическая проверка",
            paragraphs=[
                "SAT или UNSAT относится к явно заданной модели, "
                "а не доказывает качество всего текста."
            ],
            headers=["Артефакт", "Статус", "Правила", "Запросы Z3", "Ограничения"],
            rows=[
                [
                    x.result.verification_id,
                    ru(x.result.solver_status),
                    str(len(x.result.rules)),
                    str(x.result.metrics.solver_queries),
                    "Результат только для модели; трактовки и допущения не одобрены человеком. "
                    "Полные данные сохранены в JSON.",
                ]
                for x in r.formal
            ]
            or [["Нет", "Не выполнялась", "0", "0", "Совместимые формализации отсутствуют"]],
        )
    )
    for i, x in enumerate(r.formal):
        result.append(
            section(
                f"formal-{i}",
                f"Свидетельства модели {i + 1}",
                [
                    "Ниже показаны достижимые входы, при которых последствия правил несовместимы. "
                    "SAT общей модели не исключает конфликтов на отдельных входах.",
                    *list(dict.fromkeys(a for z in x.result.rules for a in z.assumptions)),
                    "Полные AST, источники, ядра и присваивания доступны в JSON-отчёте.",
                ],
                ["Требования источника", "Контрпример: вход", "Результат"],
                [
                    [
                        "\n".join(
                            q.statement
                            for q in r.requirements
                            if q.requirement_id in w.core.requirement_ids
                        ),
                        "; ".join(
                            f"{v.name} = {v.value}" for v in w.triggering_state.values.values()
                        ),
                        f"Вход: {w.reachability_status}; последствия: {w.consequence_status}. "
                        "Трактовка не подтверждена человеком.",
                    ]
                    for w in x.result.conflicts
                ]
                or [
                    [
                        "Конфликт не найден",
                        "В пределах выполненных проверок",
                        "Не доказательство полной корректности",
                    ]
                ],
            )
        )
    result.append(
        section(
            "simulation",
            "Поведенческая симуляция",
            paragraphs=[
                "Моделирование не является наблюдением банковской производственной системы."
            ],
            headers=["Сценарий", "Статус", "События", "Конфликты", "Нарушения", "Достижимость"],
            rows=[
                [
                    x.result.scenario.label,
                    ru(x.result.status),
                    str(x.result.metrics.executed_events),
                    str(x.result.metrics.observed_conflicts),
                    str(x.result.metrics.observed_violations),
                    x.result.reachability,
                ]
                for x in r.simulations
            ]
            or [["Нет", "Не выполнялась", "0", "0", "0", "Нет сценария"]],
        )
    )
    for i, x in enumerate(r.simulations):
        result.append(
            section(
                f"timeline-{i}",
                f"Хронология сценария {i + 1}",
                [
                    x.result.scenario.label,
                    "Ожидаемые последствия по правилам модели (могут конфликтовать): "
                    + "; ".join(
                        expression_text(rule.consequence.expression)
                        for rule in x.result.scenario.rule_request.rules
                    ),
                    "Исходные тестовые входы: "
                    + "; ".join(
                        f"{v.definition.name} = {v.value}"
                        for v in x.result.scenario.initial_state.variables.values()
                    ),
                    "Итоговое состояние: "
                    + "; ".join(
                        f"{v.definition.name} = {v.value}"
                        for v in x.result.final_state.variables.values()
                    ),
                    *[a.text for a in x.result.scenario.assumptions],
                    "При конфликте переход не применяется; это реальный результат остановки "
                    "модели, а не выбранное бизнес-решение.",
                ],
                ["Событие", "Время", "Исход", "Изменения состояния"],
                [
                    [
                        str(e.sequence),
                        str(e.virtual_time),
                        str(e.outcome),
                        "; ".join(f"{a.variable_key} = {a.value}" for a in e.committed)
                        or ("Не применены: конфликт правил" if e.conflicts else "Нет изменений"),
                    ]
                    for e in x.result.timeline.entries
                ],
            )
        )
    result.append(
        section(
            "passports",
            "Паспорта доказательств",
            headers=["Замечание", "Решение", "Измерения проверки", "Уточнения"],
            rows=[
                [
                    p.passport.finding_id,
                    ru(p.passport.decision.status),
                    "\n".join(k + ": " + ru(v) for k, v in p.passport.decision.dimensions.items()),
                    "\n".join(p.passport.challenger.objections),
                ]
                for p in r.passports
            ],
            paragraphs=[
                (
                    "Независимая смысловая проверка не предполагается выполн"
                    "енной при отсутствии соответствующего артефакта."
                )
            ],
        )
    )
    result.append(
        section(
            "corrections",
            "Исправления SpecFlow",
            headers=["Замечание", "Состояние", "Согласование", "Редакция"],
            rows=[
                [
                    x.workspace.finding.finding_id,
                    ru(x.workspace.status),
                    "Локальная запись не удостоверяет организационные полномочия"
                    if x.workspace.approval
                    else "Нет одобрения",
                    x.workspace.revision.revision_id if x.workspace.revision else "Не применена",
                ]
                for x in r.corrections
            ],
            paragraphs=[
                (
                    "Проект рекомендации не является бизнес решением. Одобре"
                    "ние не означает завершенную повторную проверку."
                )
            ],
        )
    )
    for i, x in enumerate(r.corrections):
        w = x.workspace
        result.append(
            section(
                f"correction-{i}",
                f"Рабочая область исправления {i + 1}",
                [
                    "Идентификатор: " + w.correction_id,
                    "Исходный текст: " + json.dumps(w.proposal.original_text, ensure_ascii=False),
                    "Предлагаемый текст: "
                    + (
                        json.dumps(w.proposal.proposed_text, ensure_ascii=False)
                        if w.proposal.proposed_text
                        else "Не предложен требуется уточнение"
                    ),
                    "Альтернативы: "
                    + json.dumps(
                        [a.model_dump(mode="json") for a in w.proposal.alternatives],
                        ensure_ascii=False,
                    ),
                    "Возможное воздействие: "
                    + (
                        ", ".join(w.impact.affected_requirement_ids)
                        + f". Запросов графа: {len(w.impact.queries)}. "
                        + "Полные пути и исходные ссылки сохранены в каноническом JSON."
                        if w.impact
                        else "Не оценивалось"
                    ),
                    "Повторная проверка: "
                    + (str(w.revalidation.resolution) if w.revalidation else "Не выполнялась"),
                    "Сравнение политик: "
                    + json.dumps(
                        w.comparison.model_dump(mode="json") if w.comparison else None,
                        ensure_ascii=False,
                    ),
                ],
            )
        )
    result.append(
        section(
            "questions",
            "Вопросы для бизнес уточнения",
            headers=["Замечание", "Вопрос", "Причина", "Состояние"],
            rows=[
                [q.finding_id or "Из анализа", q.question, q.why, ru(q.status)]
                for q in r.clarifications
            ],
        )
    )
    result.append(
        section(
            "coverage",
            "Охват и ограничения",
            [c.interpretation],
            headers=["Код", "Ограничение"],
            rows=[[x.code, x.message] for x in r.limitations],
        )
    )
    result.append(
        section(
            "diagnostics",
            "Диагностические отклоненные записи",
            ["Отклоненные и исторические записи не включены в число принятых замечаний."],
            headers=["Фаза", "Тип", "Происхождение", "Причина"],
            rows=[
                [
                    str(x.get("stage")),
                    str(x.get("kind")),
                    str(x.get("origin")),
                    str(x.get("reason")),
                ]
                for x in r.rejected
            ],
        )
    )
    result.append(
        section(
            "appendix",
            "Техническое приложение",
            [
                "Версия агента: "
                + r.metadata.agent_version
                + "; отпечаток исходного кода: "
                + r.metadata.agent_source_identity,
                "Модель анализа: "
                + (r.metadata.model or "Не использовалась в семантическом анализе"),
                "Историческое происхождение: " + str(r.metadata.provenance),
                "Идентификаторы артефактов: "
                + json.dumps(r.metadata.model_dump(mode="json"), ensure_ascii=False),
                "Исторические метрики вывода: "
                + json.dumps(r.metrics.historical_inference, ensure_ascii=False),
                "Текущая генерация отчета: 0 запросов к провайдеру и 0 токенов вывода.",
                "Версии запросов: "
                + json.dumps(
                    inputs["analysis"].prompt_metadata if inputs["analysis"] else {},
                    ensure_ascii=False,
                ),
            ],
        )
    )
    return result
