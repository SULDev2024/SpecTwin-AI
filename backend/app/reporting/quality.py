"""Conservative presentation review; raw assessments, findings and passports stay intact."""
# ruff: noqa: E501

import re
from collections import defaultdict

from app.document_processing.common import stable_id
from app.schemas.reports import ReportIssueGroup, ReportSection


def expression_text(node):
    if node.op == "var":
        return node.name.replace("_", " ")
    if node.op == "const":
        return "да" if node.value is True else "нет" if node.value is False else str(node.value)
    op = {"eq": "=", "and": ";", "or": "или", "add": "+", "ge": ">=", "lt": "<", "not": "не"}.get(
        node.op, str(node.op)
    )
    return (" " + op + " ").join(expression_text(n) for n in node.args)


def review(report):
    report.issue_groups = []
    requirements = {r.requirement_id: r for r in report.requirements}
    groups = defaultdict(list)
    for item in report.findings:
        f = item.finding
        text = f.explanation.lower()
        source = "\n".join(e.cited_quote for e in item.evidence)
        base = f.explanation.split("Related criteria")[0].split("Uncertainty")[0].strip()
        get_data = bool(
            re.search(r"\bcurl\s+[^`\n]*(?<!\S)(?:-G|--get)(?:\s|$)[^`\n]*--data(?:\s|=)", source)
        )
        body_claim = ("curl" in text or "--data" in text) and any(
            w in text for w in ["тел", "body", "способом", "противореч"]
        )
        if get_data and body_claim:
            item.review_status = "false_positive_curl_get"
            item.review_note = (
                "В приведённой команде curl -G/--get переносит --data в query URL. "
                "Вывод о наличии тела не обоснован. Возможное замечание к Content-Type рассматривается отдельно."
            )
            continue
        if item.passport_status.startswith("rejected"):
            item.review_status = "rejected_evidence"
            item.review_note = (
                "Сохранён отказ проверки источников; запись не считается отдельной проблемой."
            )
            continue
        if len(base) < 45:
            item.review_status = "incomplete_explanation"
            item.review_note = "Короткое или оборванное пояснение: вывод требует восстановления, не считать доказанным дефектом."
            continue
        classification = "Уточнение / возможная неоднозначность"
        if "offline_z3_source_model" in f.provenance:
            topic = "model:" + ",".join(sorted(f.requirement_ids))
            classification = "Конфликт структурной модели при явных допущениях"
        elif "content-type" in text or "request body" in text or "тело запроса" in text:
            topic = "body_contract"
            classification = "Неоднозначность контракта, не доказанное логическое противоречие"
            item.review_note = "Заголовок Content-Type при отсутствии тела сам по себе не доказывает противоречие. Уточнить обязательность заголовка."
        elif any(
            w in text
            for w in [
                "get",
                "savelimit",
                "сохранения и чтения",
                "сохранение и чтение",
                "сохранять и читать",
                "сохранять и чт",
            ]
        ):
            topic = "api_read_write"
            classification = "Замечание к дизайну / неоднозначность назначения API"
        else:
            topic = (
                "scope:"
                + ",".join(sorted(f.requirement_ids))
                + ":"
                + ",".join(sorted({e.reference.block_id for e in item.evidence}))
            )
        item.review_status = "grouped_observation"
        groups[topic].append((item, classification))
    for number, entries in enumerate(groups.values(), 1):
        items = [x[0] for x in entries]
        reqs = list(dict.fromkeys(r for i in items for r in i.finding.requirement_ids))
        refs = {e.reference.source_id: e.reference for i in items for e in i.evidence}
        first = items[0].finding
        label = " / ".join(requirements[r].statement for r in reqs if r in requirements)
        group_id = stable_id("issue", sorted(i.finding.finding_id for i in items))
        for item in items:
            item.issue_group_id = group_id
        note = next((i.review_note for i in items if i.review_note), "")
        report.issue_groups.append(
            ReportIssueGroup(
                group_id=group_id,
                title=(label[:125] if label else first.explanation[:125]),
                classification=entries[0][1],
                finding_ids=[i.finding.finding_id for i in items],
                requirement_ids=reqs,
                criteria=sorted({i.finding.criterion.value for i in items}),
                sources=list(refs.values()),
                original="\n".join(requirements[r].statement for r in reqs if r in requirements),
                problem=note or first.explanation,
                consequence=first.impact,
                proposed_correction=first.recommendation.text,
                acceptance_test=(
                    "Предложение теста, не утверждённый критерий: проверить согласованное поведение "
                    "для приведённых исходных условий; сохранить трассу результата и сопоставить её с каждым источником. "
                    "До согласования бизнес-правила ожидаемый результат не придумывается."
                ),
            )
        )
    report.quality_review = dict(
        version="offline-presentation-1",
        raw_observations=len(report.findings),
        consolidated_issues=len(report.issue_groups),
        false_positive_ids=[
            i.finding.finding_id
            for i in report.findings
            if i.review_status == "false_positive_curl_get"
        ],
        incomplete_explanation_ids=[
            i.finding.finding_id
            for i in report.findings
            if i.review_status == "incomplete_explanation"
        ],
        grouping_policy="Общий предмет и источники; группы — темы для решения, не независимо подтверждённые дефекты.",
        accepted_assessments_unchanged=True,
        passport_decisions_unchanged=True,
    )


def executive(report):
    def section(id, title, paragraphs=(), headers=(), rows=()):
        return ReportSection(
            section_id=id,
            title=title,
            paragraphs=list(paragraphs),
            headers=list(headers),
            rows=list(rows),
        )

    q = report.quality_review
    high = sorted(
        report.issue_groups,
        key=lambda g: (not g.classification.startswith("Конфликт"), -len(g.finding_ids)),
    )[:5]
    one = section(
        "executive-1",
        "Резюме для принятия решения — качество и приоритеты",
        [
            f"Документ: {report.document.filename}. Требований: {report.summary.requirement_count}; оценено: {report.summary.assessed_count}. Полная готовность не подтверждена.",
            f"{q['raw_observations']} исходных наблюдений сгруппированы в {q['consolidated_issues']} тем. Повторные оценки разных критериев не являются независимыми дефектами.",
            f"Исключено из тем: {len(q['false_positive_ids'])} ошибочных cURL-наблюдений; {len(q['incomplete_explanation_ids'])} неполных пояснений. Все записи и цитаты сохранены в реестре.",
            "Бизнес-риски ниже — потенциальные последствия, а не измеренные потери. Изменения и тесты — предложения, требующие согласования.",
            "Риски приоритетных тем: " + " / ".join(g.consequence[:115] for g in high[:3]),
        ],
        ["Приоритетная тема", "Классификация", "Следующее действие"],
        [[g.title, g.classification, g.proposed_correction[:250]] for g in high],
    )
    formal_rows = [
        [
            "Z3",
            f"{len(v.result.conflicts)} достижимых конфликтных входов; общая область: {v.result.solver_status}",
            "Только модель; допущения не одобрены человеком",
        ]
        for v in report.formal
    ]
    sim_rows = [
        [
            s.result.scenario.label,
            f"{s.result.status}; событий {s.result.metrics.executed_events}; конфликтов {s.result.metrics.observed_conflicts}",
            "Тестовые входы из явно заданного сценария",
        ]
        for s in report.simulations
    ]
    missing = [
        r.original_identifier or "R" + str(i + 1)
        for i, r in enumerate(report.requirements)
        if r.assessment is None
    ]
    model_scope = {z.scope.component for v in report.formal for z in v.result.rules}
    two = section(
        "executive-2",
        "Резюме для принятия решения — проверка и ограничения",
        [
            "Приоритет: согласовать правила, для которых сохранены Z3-контрпримеры; затем уточнить контракт API и повторить согласованные тесты.",
            (
                "Покупка на границе месяцев требует единого правила отнесения расходов. Правило повторного уведомления может быть исключением из месячного лимита; приоритет автоматически не выбран."
                if {"month", "frequency"} <= model_scope
                else "Модельные результаты действуют только в указанных областях и при явно перечисленных предпосылках."
            ),
            "Не завершены оценки: "
            + (", ".join(missing) or "нет по сохранённому реестру")
            + ". Глобальная проверка: "
            + (
                "завершена в зарегистрированной области"
                if report.coverage.consistency_complete
                else "частичная"
            )
            + ". Валидная цитата не доказывает смысловую корректность.",
            "Рекомендуемый выпуск: частичный анализ с явными ограничениями. Исходный документ, принятые оценки, отклонения и предыдущие отчёты сохранены.",
        ],
        ["Проверка / сценарий", "Фактический результат", "Область применимости"],
        formal_rows + sim_rows,
    )
    return [one, two]
