"""Concise source-derived report profile; no new analysis or inferred approval."""
# ruff: noqa: E501

import re

from app.reporting.localization import ru
from app.reporting.quality import executive, expression_text
from app.schemas.reports import ReportSection


def build(report):
    def section(id, title, paragraphs=(), headers=(), rows=()):
        return ReportSection(
            section_id=id,
            title=title,
            paragraphs=list(paragraphs),
            headers=list(headers),
            rows=list(rows),
        )

    def excerpt(text, size):
        text = re.sub(r"\{[^{}]*\}", "[структурированные значения опущены; см. технический отчёт]", text)
        return (
            text
            if len(text) <= size
            else text[:size].rstrip() + "… [сокращено; полный текст в техническом отчёте]"
        )

    result = executive(report)
    contents = section("contents", "Содержание", headers=["Раздел", "Тема"])
    result.insert(0, contents)
    c = report.coverage
    result.append(
        section(
            "analysis-results",
            "Результаты анализа и достоверность",
            [
                "Покрытие индивидуальных оценок — доля требований с завершённой оценкой, а не точность AI и не доля доказанных дефектов.",
                "Группы объединяют связанные наблюдения разных критериев. Полные записи, источники и отклонения сохранены в техническом отчёте.",
            ],
            ["Показатель", "Результат"],
            [
                ["Извлечённые требования", str(c.semantic_requirements)],
                ["Завершённые оценки", str(c.individually_assessed)],
                [
                    "Покрытие оценок",
                    f"{100 * c.individually_assessed / max(1, c.semantic_requirements):.2f}%",
                ],
                ["Консолидированные темы", str(len(report.issue_groups))],
                ["Паспорта доказательств", str(c.passport_count)],
                ["Полностью поддержанные замечания", str(report.summary.supported_findings)],
                [
                    "Ошибочные cURL-наблюдения исключены из тем",
                    str(len(report.quality_review.get("false_positive_ids", []))),
                ],
            ],
        )
    )
    findings = {f.finding.finding_id: f.finding for f in report.findings}
    weight = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    groups = sorted(
        report.issue_groups,
        key=lambda g: (
            not g.classification.startswith("Конфликт"),
            min(weight[findings[i].severity] for i in g.finding_ids),
        ),
    )
    for start in range(0, len(groups), 9):
        result.append(
            section(
                f"themes-{start}",
                "Карта проблем и приоритетов",
                ["Приоритет — предложение для ревью, не подтверждение семантической корректности."],
                ["Тема", "Классификация", "Важность"],
                [
                    [
                        f"{start + i + 1}. {g.title}",
                        g.classification,
                        ru(
                            min(
                                (findings[x].severity for x in g.finding_ids),
                                key=lambda x: weight[x],
                            )
                        ),
                    ]
                    for i, g in enumerate(groups[start : start + 9])
                ],
            )
        )
    for i, g in enumerate(groups[:8]):
        citations = [
            f"Цитата из источника: {excerpt(s.quote, 240)}\nИсточник: {report.document.filename}, строки {s.location.line_start}–{s.location.line_end}; символы {s.start}–{min(s.end, s.start + 240)}."
            for s in g.sources[:3]
        ]
        result.append(
            section(
                f"key-{i}",
                f"Ключевая проблема {i + 1}: {g.title}",
                [g.classification, "Критерии: " + ", ".join(ru(x) for x in g.criteria), *citations],
                ["Элемент", "Вывод для согласования"],
                [
                    ["Исходное требование", excerpt(g.original, 350)],
                    ["Проблема", excerpt(g.problem, 450)],
                    ["Потенциальное последствие", excerpt(g.consequence, 250)],
                    ["Предлагаемое исправление", excerpt(g.proposed_correction, 400)],
                    ["Приёмочный тест", excerpt(g.acceptance_test, 300)],
                ],
            )
        )
    for v in report.formal:
        for i, w in enumerate(v.result.conflicts):
            rules = [r for r in v.result.rules if r.rule_id in w.rule_ids]
            result.append(
                section(
                    f"witness-{i}",
                    f"Z3: условный конфликт {i + 1}",
                    [
                        "Вход достижим (SAT); последствия активных правил несовместимы (UNSAT). Это условный результат данной модели, не безусловное доказательство ошибки документа.",
                        "Исходные правила: "
                        + "\n".join(excerpt(r.original_statement, 400) for r in rules),
                        "Условия модели: "
                        + "; ".join(expression_text(r.condition.expression) for r in rules),
                        "Математические последствия: "
                        + "; ".join(expression_text(r.consequence.expression) for r in rules),
                        "Контрпример: "
                        + "; ".join(
                            f"{a.name.replace('_', ' ')} = {a.value}"
                            for a in w.triggering_state.values.values()
                        ),
                        "Допущения: "
                        + "\n".join(dict.fromkeys(a for r in rules for a in r.assumptions)),
                        "Бизнес-смысл: согласовать единственный результат на этом входе. Для уведомлений исключение или приоритет должен определить владелец требований; модель его не выбирает.",
                    ],
                )
            )
    for i, s in enumerate(report.simulations):
        v = s.result
        result.append(
            section(
                f"scenario-{i}",
                f"Digital Twin — сценарий {i + 1}",
                [
                    v.scenario.label,
                    "Источник поведения: "
                    + "\n".join(
                        excerpt(r.original_statement, 250) for r in v.scenario.rule_request.rules
                    ),
                    "Тестовые входы: "
                    + "; ".join(
                        f"{a.definition.name.replace('_', ' ')} = {a.value}"
                        for a in v.scenario.initial_state.variables.values()
                    ),
                    "Ожидается по правилам модели: "
                    + "; ".join(
                        expression_text(r.consequence.expression)
                        for r in v.scenario.rule_request.rules
                    ),
                    "Фактический итог: "
                    + "; ".join(
                        f"{a.definition.name.replace('_', ' ')} = {a.value}"
                        for a in v.final_state.variables.values()
                    ),
                    "Выполнение: "
                    + ru(v.status)
                    + f"; событий {v.metrics.executed_events}; конфликтов {v.metrics.observed_conflicts}.",
                    "Допущения: " + "\n".join(a.text for a in v.scenario.assumptions),
                    "Бизнес-смысл: "
                    + (
                        "Система модели остановила конфликтующий переход без выбора бизнес-политики."
                        if v.metrics.observed_conflicts
                        else "Заданный пример выполнен; это не доказательство всех граничных условий и не наблюдение production-системы."
                    ),
                ],
            )
        )
    result.append(
        section(
            "correction-plan",
            "Рекомендуемые исправления и порядок приёмки",
            [
                "1. Подтвердить трактовки, на которых построены модельные конфликты. 2. Согласовать правила и исключения. 3. Обновить требования отдельной ревизией. 4. Повторить согласованные тесты.",
                "Предложения ниже не одобрены и не применены автоматически.",
            ],
            ["Область", "Действие"],
            [[g.title, excerpt(g.proposed_correction, 240)] for g in groups[:5]],
        )
    )
    missing = [
        r.original_identifier or f"R{i + 1}"
        for i, r in enumerate(report.requirements)
        if r.assessment is None
    ]
    result.append(
        section(
            "conclusion",
            "Заключение и ограничения",
            [
                "Итог: частичный, трассируемый анализ с воспроизводимыми результатами локальных движков; готовность полного документа не подтверждена.",
                "Незавершённые индивидуальные оценки: "
                + (", ".join(missing) or "не зарегистрированы"),
                "Глобальная согласованность: "
                + ("завершена в указанной области" if c.consistency_complete else "частичная"),
                "Показатели покрытия не являются метриками точности. Измеренной accuracy/precision/recall нет.",
                "Источники и цитаты проверяются отдельно от смысла. Семантическое ревью моделей и бизнес-одобрение отсутствуют. Предложения требуют согласования.",
                "Полный технический отчёт содержит все индивидуальные критерии, оригинальные наблюдения, паспорта и точные идентификаторы. Этот профиль сокращает представление, не исходные артефакты.",
                "Генерация выполнена без новых запросов к Gemini. Исторические отчёты и исходный документ сохранены.",
            ],
        )
    )
    contents.rows = [
        [str(i + 1), s.title] for i, s in enumerate(result) if s.section_id != "contents"
    ]
    return result
