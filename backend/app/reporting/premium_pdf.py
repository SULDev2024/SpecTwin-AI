"""Vector enterprise PDF presentation of unchanged canonical reporting artifacts."""
# ruff: noqa: E501

from collections import Counter
from html import escape
from pathlib import Path

from app.reporting.localization import ru
from app.reporting.quality import expression_text
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate,
    Flowable,
    Frame,
    LongTable,
    PageBreak,
    PageTemplate,
    Paragraph,
    Spacer,
    TableStyle,
)
from reportlab.platypus.tableofcontents import TableOfContents

NAVY = colors.HexColor("#0B1830")
TEAL = colors.HexColor("#0D9488")
BLUE = colors.HexColor("#2563EB")
INK = colors.HexColor("#27374D")
MUTED = colors.HexColor("#617187")
LIGHT = colors.HexColor("#F2F5FA")
LINE = colors.HexColor("#DCE4EE")
SEVERITY = {"critical": "#DC2626", "high": "#EA580C", "medium": "#D69A11", "low": "#2563EB"}
WIDTH, HEIGHT = A4
CONTENT = WIDTH - 96


def fonts():
    for name, filename in (("ST", "NotoSans-Regular.ttf"), ("STB", "NotoSans-Bold.ttf")):
        if name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(name, str(Path(__file__).parent / "fonts" / filename)))


def styles():
    return {
        "body": ParagraphStyle(
            "st-body",
            fontName="ST",
            fontSize=9,
            leading=13.6,
            textColor=INK,
            spaceAfter=8,
            splitLongWords=True,
        ),
        "small": ParagraphStyle(
            "st-small",
            fontName="ST",
            fontSize=7.6,
            leading=10.8,
            textColor=MUTED,
            spaceAfter=6,
            splitLongWords=True,
        ),
        "heading": ParagraphStyle(
            "st-heading",
            fontName="STB",
            fontSize=18,
            leading=23,
            textColor=NAVY,
            spaceBefore=13,
            spaceAfter=13,
            keepWithNext=True,
        ),
        "sub": ParagraphStyle(
            "st-sub",
            fontName="STB",
            fontSize=11,
            leading=15,
            textColor=TEAL,
            spaceBefore=10,
            spaceAfter=8,
            keepWithNext=True,
        ),
        "cell": ParagraphStyle(
            "st-cell", fontName="ST", fontSize=8, leading=11.5, textColor=INK, splitLongWords=True
        ),
        "th": ParagraphStyle(
            "st-th",
            fontName="STB",
            fontSize=8,
            leading=11,
            textColor=colors.white,
            splitLongWords=True,
        ),
    }


def para(text, style):
    return Paragraph(escape(str(text)).replace("\n", "<br/>"), style)


class Heading(Paragraph):
    def __init__(self, title, style, key, in_contents=True):
        super().__init__(escape(title), style)
        self.nav_title, self.nav_key, self.in_contents = title, key, in_contents


class FlowDiagram(Flowable):
    def __init__(self, labels, color=TEAL):
        super().__init__()
        self.width, self.height, self.labels, self.color = CONTENT, 75, labels, color

    def draw(self):
        c = self.canv
        gap, count = 18, len(self.labels)
        width = (self.width - gap * (count - 1)) / count
        for i, label in enumerate(self.labels):
            x = i * (width + gap)
            c.setFillColor(LIGHT)
            c.setStrokeColor(LINE)
            c.roundRect(x, 10, width, 54, 8, fill=1, stroke=1)
            p = para(
                label,
                ParagraphStyle(
                    "flow",
                    fontName="STB",
                    fontSize=8,
                    leading=11,
                    textColor=self.color,
                    alignment=1,
                ),
            )
            _, h = p.wrap(width - 16, 48)
            p.drawOn(c, x + 8, 37 - h / 2)
            if i + 1 < count:
                c.setStrokeColor(self.color)
                c.setLineWidth(1.2)
                c.line(x + width + 4, 37, x + width + gap - 4, 37)
                c.line(x + width + gap - 8, 41, x + width + gap - 4, 37)
                c.line(x + width + gap - 8, 33, x + width + gap - 4, 37)


class Dashboard(Flowable):
    def __init__(self, report):
        super().__init__()
        self.width, self.height, self.report = CONTENT, 552, report

    def draw(self):
        c, r, w = self.canv, self.report, self.width

        def text(x, y, value, size=9, color=INK, bold=False):
            c.setFont("STB" if bold else "ST", size)
            c.setFillColor(color)
            c.drawString(x, y, str(value))

        def wrapped(x, y, value, width, size=8, color=MUTED):
            p = para(
                value,
                ParagraphStyle(
                    "dashboard", fontName="ST", fontSize=size, leading=size * 1.45, textColor=color
                ),
            )
            _, h = p.wrap(width, 100)
            p.drawOn(c, x, y - h)

        metrics = [
            (r.coverage.semantic_requirements, "Требований"),
            (r.coverage.individually_assessed, "Оценок завершено"),
            (len(r.issue_groups), "Тем для решения"),
            (len(r.passports), "Паспортов доказательств"),
        ]
        cardw = (w - 30) / 4
        for i, (value, label) in enumerate(metrics):
            x = i * (cardw + 10)
            c.setFillColor(LIGHT)
            c.roundRect(x, 462, cardw, 83, 9, fill=1, stroke=0)
            c.setFillColor(TEAL)
            c.roundRect(x, 528, cardw, 3, 1, fill=1, stroke=0)
            text(x + 12, 493, value, 29, NAVY, True)
            wrapped(x + 12, 481, label, cardw - 20, 7.4)
        ratio = r.coverage.individually_assessed / max(1, r.coverage.semantic_requirements)
        text(0, 430, "ПОКРЫТИЕ ИНДИВИДУАЛЬНЫХ ОЦЕНОК", 9, NAVY, True)
        text(w - 92, 428, f"{ratio:.2%}", 21, TEAL, True)
        c.setFillColor(LINE)
        c.roundRect(0, 404, w, 11, 5, fill=1, stroke=0)
        c.setFillColor(TEAL)
        c.roundRect(0, 404, w * ratio, 11, 5, fill=1, stroke=0)
        text(0, 385, "Доля завершённых оценок. Не точность AI и не доля доказанных дефектов.", 7.5)
        severity = Counter()
        findings = {x.finding.finding_id: x.finding for x in r.findings}
        rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        for g in r.issue_groups:
            severity[min((findings[i].severity for i in g.finding_ids), key=lambda x: rank[x])] += 1
        text(0, 345, "ВАЖНОСТЬ КОНСОЛИДИРОВАННЫХ ТЕМ", 9, NAVY, True)
        for i, level in enumerate(rank):
            y = 318 - i * 28
            text(0, y, ru(level), 8)
            c.setFillColor(LIGHT)
            c.roundRect(95, y - 2, w - 132, 9, 4, fill=1, stroke=0)
            if severity[level]:
                c.setFillColor(colors.HexColor(SEVERITY[level]))
                c.roundRect(
                    95,
                    y - 2,
                    (w - 132) * severity[level] / max(1, len(r.issue_groups)),
                    9,
                    4,
                    fill=1,
                    stroke=0,
                )
            text(w - 25, y, severity[level], 9, NAVY, True)
        text(0, 184, "РЕШЕНИЯ ПАСПОРТОВ — НЕ СЕМАНТИЧЕСКАЯ ТОЧНОСТЬ", 9, NAVY, True)
        counts = Counter(p.passport.decision.status for p in r.passports)
        x, total = 0, max(1, sum(counts.values()))

        def status_color(status):
            if status.startswith(("rejected", "contradicted")):
                return colors.HexColor("#DC6470")
            if status in {"supported_finding", "partially_supported_finding"}:
                return TEAL
            return BLUE if status == "verification_incomplete" else colors.HexColor("#DAA11B")

        for i, (status, count) in enumerate(counts.items()):
            length = w * count / total
            c.setFillColor(status_color(status))
            c.rect(x, 154, length, 13, fill=1, stroke=0)
            x += length
            c.setFillColor(status_color(status))
            c.circle(4, 132 - i * 21, 3, fill=1, stroke=0)
            text(14, 129 - i * 21, f"{ru(status)}: {count}", 7.8)
        categories = Counter(
            "Модельные конфликты"
            if g.classification.startswith("Конфликт")
            else "Дизайн API"
            if "дизайну" in g.classification
            else "Контракт API"
            if "контракта" in g.classification
            else "Уточнения"
            for g in r.issue_groups
        )
        wrapped(
            0,
            64,
            "Категории тем: " + " • ".join(f"{k}: {v}" for k, v in categories.items()),
            w,
            7.4,
            INK,
        )
        text(
            0,
            37,
            "Только реальные сохранённые артефакты • Новых запросов к Gemini: 0",
            8,
            TEAL,
            True,
        )
        text(0, 17, "Наличие валидной цитаты не подтверждает смысловую корректность вывода.", 7.6)


def render(report, target, configuration):
    fonts()
    st = styles()
    is_exec = configuration.profile == "executive"
    profile = "Executive Report" if is_exec else "Full Technical Report"
    source_map, aliases = {}, {}
    for req in report.requirements:
        aliases[req.requirement_id] = "R" + str(
            len([v for v in aliases.values() if v.startswith("R")]) + 1
        )
        for ref in req.sources:
            source_map[ref.source_id] = ref
    for i, f in enumerate(report.findings, 1):
        aliases[f.finding.finding_id] = f"Наблюдение {i:02}"
        for e in f.evidence:
            source_map[e.reference.source_id] = e.reference
    for i, (identity, ref) in enumerate(source_map.items(), 1):
        aliases[identity] = f"ИСТ-{i:03}"
    for i, identity in enumerate(dict.fromkeys(r.block_id for r in source_map.values()), 1):
        aliases[identity] = f"БЛК-{i:03}"
    for i, value in enumerate(report.formal, 1):
        aliases[value.result.verification_id] = f"Z3-{i:02}"
    for i, value in enumerate(report.simulations, 1):
        aliases[value.result.simulation_id] = f"SIM-{i:02}"
    for i, value in enumerate(report.passports, 1):
        aliases[value.passport.passport_id] = f"ПАСП-{i:03}"

    def display(text):
        for original, alias in aliases.items():
            text = text.replace(original, alias)
        return text

    def table(headers, rows, widths=None, resolve_aliases=True):
        n = len(headers)
        if widths is None:
            widths = [CONTENT * 0.28, CONTENT * 0.72] if n == 2 else [CONTENT / n] * n
        data = [[para(h, st["th"]) for h in headers]] + [
            [para(display(str(v)) if resolve_aliases else str(v), st["cell"]) for v in row]
            for row in rows
        ]
        split_cells = any(
            len(str(value)) > widths[j] * 10 for row in rows for j, value in enumerate(row)
        )
        t = LongTable(
            data,
            colWidths=widths,
            repeatRows=1,
            splitByRow=1,
            splitInRow=int(split_cells),
            hAlign="LEFT",
        )
        t.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), NAVY),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, LIGHT]),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 9),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                    ("TOPPADDING", (0, 0), (-1, -1), 6 if is_exec else 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6 if is_exec else 8),
                    ("LINEBELOW", (0, 0), (-1, 0), 1, TEAL),
                    ("LINEBELOW", (0, 1), (-1, -1), 0.35, LINE),
                ]
            )
        )
        return t

    def note(text, quote=False):
        text = display(text)
        if quote and "\nИсточник:" in text:
            quote_text, ref = text.split("\nИсточник:", 1)
            text = quote_text + "\nИсточник:" + ref
        cell = LongTable(
            [[para(text, st["small"] if quote else st["body"])]], colWidths=[CONTENT], splitInRow=1
        )
        cell.setStyle(
            TableStyle(
                [
                    (
                        "BACKGROUND",
                        (0, 0),
                        (-1, -1),
                        colors.HexColor("#EDF7F5") if quote else LIGHT,
                    ),
                    ("LINEBEFORE", (0, 0), (0, -1), 2.5, TEAL),
                    ("LEFTPADDING", (0, 0), (-1, -1), 11),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 11),
                    ("TOPPADDING", (0, 0), (-1, -1), 9),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ]
            )
        )
        return cell

    def badge(text, color=TEAL):
        return para(
            text,
            ParagraphStyle(
                "badge", fontName="STB", fontSize=8, leading=12, textColor=color, spaceAfter=10
            ),
        )

    def cover(c, doc):
        c.saveState()
        c.setFillColor(NAVY)
        c.rect(0, 0, WIDTH, HEIGHT, fill=1, stroke=0)
        c.setFillColor(colors.HexColor("#122849"))
        c.roundRect(315, 100, 340, 535, 45, fill=1, stroke=0)
        c.setStrokeColor(colors.HexColor("#234565"))
        c.setLineWidth(0.7)
        for i in range(8):
            x = 355 + i * 28
            c.line(x, 118, x, 630)
            c.line(335, 150 + i * 57, WIDTH + 20, 150 + i * 57)
        for x, y in [(369, 321), (425, 435), (481, 264), (537, 549)]:
            c.setFillColor(TEAL)
            c.circle(x, y, 5, fill=1, stroke=0)
        c.setFillColor(TEAL)
        c.rect(48, 712, 42, 4, fill=1, stroke=0)
        c.setFillColor(colors.white)
        c.setFont("STB", 25)
        c.drawString(48, 754, "SpecTwin AI")
        c.setFont("ST", 9)
        c.setFillColor(colors.HexColor("#B9CBDC"))
        c.drawString(48, 733, "ИНТЕЛЛЕКТУАЛЬНАЯ ПРОВЕРКА ТРЕБОВАНИЙ")
        title = "Отчет для принятия решений" if is_exec else "Отчет о проверке требований"
        p = para(
            title,
            ParagraphStyle(
                "cover-title", fontName="STB", fontSize=34, leading=43, textColor=colors.white
            ),
        )
        _, h = p.wrap(455, 180)
        p.drawOn(c, 48, 636 - h)
        c.setFont("STB", 13)
        c.setFillColor(colors.HexColor("#65D5C7"))
        c.drawString(48, 430, profile)
        c.setFont("ST", 11)
        c.setFillColor(colors.white)
        c.drawString(48, 400, report.document.filename)
        c.setFillColor(colors.HexColor("#173349"))
        c.roundRect(48, 335, 260, 34, 7, fill=1, stroke=0)
        c.setFillColor(colors.HexColor("#F8C979"))
        c.setFont("STB", 9)
        c.drawString(61, 348, "СТАТУС: " + ru(report.metadata.analysis_status).upper())
        for i, (label, value) in enumerate(
            [
                ("ТРЕБОВАНИЯ", report.coverage.semantic_requirements),
                ("ОЦЕНКИ", report.coverage.individually_assessed),
                ("ТЕМЫ", len(report.issue_groups)),
            ]
        ):
            x = 48 + i * 143
            c.setFillColor(colors.white)
            c.setFont("STB", 28)
            c.drawString(x, 235, str(value))
            c.setFont("ST", 8)
            c.setFillColor(colors.HexColor("#AABDD2"))
            c.drawString(x, 215, label)
        c.setStrokeColor(colors.HexColor("#324761"))
        c.line(48, 159, WIDTH - 48, 159)
        c.setFillColor(colors.HexColor("#CFDBE8"))
        c.setFont("ST", 9)
        c.drawString(
            48, 130, "Сформирован " + report.metadata.generated_at.strftime("%d.%m.%Y • %H:%M UTC")
        )
        c.setFont("ST", 7.5)
        c.drawString(48, 74, "Для рассмотрения жюри • Не является заключением банка")
        c.drawString(48, 59, "Полные источники и оговорки сохранены в материалах анализа.")
        c.restoreState()

    def furniture(c, doc):
        if doc.page == 1:
            return cover(c, doc)
        c.saveState()
        c.setFillColor(NAVY)
        c.setFont("STB", 10)
        c.drawString(48, HEIGHT - 32, "SpecTwin AI")
        c.setFillColor(MUTED)
        c.setFont("ST", 7.5)
        c.drawRightString(WIDTH - 48, HEIGHT - 32, profile + " / " + report.document.filename)
        c.setStrokeColor(LINE)
        c.line(48, HEIGHT - 44, WIDTH - 48, HEIGHT - 44)
        c.line(48, 43, WIDTH - 48, 43)
        c.setFont("ST", 7)
        c.drawString(48, 29, "Материалы для жюри • Допущения и ограничения являются частью выводов")
        c.setFont("STB", 8)
        c.drawRightString(WIDTH - 48, 29, f"{doc.page:02}")
        c.restoreState()

    class Document(BaseDocTemplate):
        def afterFlowable(self, flowable):
            if isinstance(flowable, Heading):
                self.canv.bookmarkPage(flowable.nav_key)
                self.canv.addOutlineEntry(flowable.nav_title, flowable.nav_key, 0, False)
                if flowable.in_contents:
                    self.notify(
                        "TOCEntry", (0, escape(flowable.nav_title), self.page, flowable.nav_key)
                    )

    doc = Document(
        str(target),
        pagesize=A4,
        leftMargin=48,
        rightMargin=48,
        topMargin=64,
        bottomMargin=60,
        title="SpecTwin AI — " + profile,
        author="SpecTwin AI",
        pageCompression=1,
    )
    doc.addPageTemplates(
        PageTemplate(
            id="premium",
            frames=[
                Frame(
                    48,
                    60,
                    CONTENT,
                    HEIGHT - 124,
                    leftPadding=0,
                    rightPadding=0,
                    topPadding=0,
                    bottomPadding=0,
                )
            ],
            onPage=furniture,
        )
    )
    story = [Spacer(1, 500), PageBreak(), Heading("Содержание", st["heading"], "contents", False)]
    toc = TableOfContents()
    toc.levelStyles = [
        ParagraphStyle(
            "toc",
            fontName="ST",
            fontSize=9,
            leading=13,
            textColor=INK,
            spaceBefore=6,
            leftIndent=0,
            rightIndent=25,
        )
    ]
    toc.dotsMinLevel = 0
    story += [
        toc,
        PageBreak(),
        Heading("Аналитический обзор", st["heading"], "dashboard"),
        para(
            "Состояние сохранённого анализа. Показатели покрытия и статусы доказательств не являются оценкой точности AI.",
            st["body"],
        ),
        Dashboard(report),
        PageBreak(),
    ]

    def heading(title, key, major=True):
        return Heading(display(title), st["heading"], key, major)

    witness_list = [w for f in report.formal for w in f.result.conflicts]

    def formal_witness(w, index):
        rules = [z for f in report.formal for z in f.result.rules if z.rule_id in w.rule_ids]
        out = [
            badge("УСЛОВНЫЙ КОНФЛИКТ • МОДЕЛЬНЫЙ РЕЗУЛЬТАТ", BLUE),
            FlowDiagram(
                [
                    "Достижимый вход\nSAT",
                    "Активные правила\nсовместная трактовка",
                    "Последствия несовместимы\nUNSAT",
                ],
                BLUE,
            ),
        ]
        columns = []
        for rule in rules[:2]:
            req = next(
                (r for r in report.requirements if r.requirement_id == rule.requirement_id), None
            )
            columns.append(
                (
                    display(rule.requirement_id),
                    req.statement if req else rule.original_statement,
                    expression_text(rule.consequence.expression),
                )
            )
        if len(columns) == 2:
            out.append(
                table(
                    [columns[0][0] + " • Правило A", columns[1][0] + " • Правило B"],
                    [[columns[0][1], columns[1][1]], [columns[0][2], columns[1][2]]],
                    [CONTENT / 2] * 2,
                )
            )
        out += [
            Spacer(1, 10),
            note(
                "Контрпример: "
                + "; ".join(
                    f"{a.name.replace('_', ' ')} = {a.value}"
                    for a in w.triggering_state.values.values()
                )
            ),
            para(
                "При указанном входе правила требуют разных результатов. Общий SAT модели не исключает конфликтов на отдельных входах. Это не безусловное доказательство ошибки исходного документа.",
                st["body"],
            ),
            para("Допущения и ограничения", st["sub"]),
        ]
        out.extend(
            para(a, st["body"])
            for a in dict.fromkeys(a for rule in rules for a in rule.assumptions)
        )
        out.append(
            para(
                "Согласовать единый результат и явно определить исключения / приоритет. Бизнес-политика не выбрана автоматически.",
                st["body"],
            )
        )
        return out

    def scenario(v):
        conflict = v.metrics.observed_conflicts
        out = [
            badge(
                ("ОСТАНОВЛЕНО: КОНФЛИКТ ПРАВИЛ" if conflict else ru(v.status).upper()),
                colors.HexColor("#EA580C") if conflict else TEAL,
            ),
            para(v.scenario.label, st["sub"]),
        ]
        event_labels = [
            f"{e.virtual_time} с\n" + ("Конфликт правил" if e.conflicts else "Проверка выполнена")
            for e in v.timeline.entries[:3]
        ]
        if event_labels:
            out.append(
                FlowDiagram(
                    event_labels + ["Переход не применён" if conflict else "Состояние обновлено"],
                    colors.HexColor("#EA580C") if conflict else TEAL,
                )
            )
        names = {
            "before": "Расходы до",
            "after": "Расходы после",
            "purchase": "Сумма покупки",
            "send": "Модельный выход: уведомление",
            "already_sent": "Уведомление уже было",
            "new_threshold_crossed": "Достигнут новый порог",
            "late_january_purchase": "Покупка января проведена в феврале",
            "credit_february": "Отнесение расходов к февралю",
        }

        def value(x):
            return (
                "Не присвоено"
                if x is None
                else "Да"
                if x is True
                else "Нет"
                if x is False
                else str(x)
            )

        out += [
            table(
                ["Переменная", "До проверки", "После проверки"],
                [
                    [
                        names.get(x.definition.name, x.definition.name.replace("_", " ")),
                        value(x.value),
                        value(v.final_state.variables[k].value),
                    ]
                    for k, x in v.scenario.initial_state.variables.items()
                ],
            ),
            Spacer(1, 10),
            table(
                ["Ожидается по структурным правилам", "Фактический результат"],
                [
                    [
                        "; ".join(
                            expression_text(r.consequence.expression)
                            for r in v.scenario.rule_request.rules
                        ),
                        f"Событий выполнено: {v.metrics.executed_events}. Конфликтов: {v.metrics.observed_conflicts}. "
                        + (
                            "Конфликтующий переход остановлен без изменения результата."
                            if conflict
                            else "Переходы применены в сохранённом сценарии."
                        ),
                    ]
                ],
            ),
            Spacer(1, 10),
            para("Тестовые входы и предпосылки", st["sub"]),
        ]
        out.extend(para(a.text, st["body"]) for a in v.scenario.assumptions)
        out += [
            note(
                "Хронология показывает только реально записанные события модели. Модельный выход send не доказывает доставку push в банковской инфраструктуре."
            ),
            para(
                "Источник: "
                + ", ".join(display(r.requirement_id) for r in v.scenario.rule_request.rules)
                + ". Полные правила и записи выполнения доступны в технических артефактах.",
                st["small"],
            ),
        ]
        return out

    major_ids = {
        "summary",
        "document",
        "methods",
        "registry",
        "global",
        "formal",
        "simulation",
        "passports",
        "questions",
        "coverage",
        "diagnostics",
        "appendix",
        "analysis-results",
        "correction-plan",
        "conclusion",
        "executive-1",
        "executive-2",
    }
    for index, s in enumerate(report.sections):
        if s.section_id == "contents":
            continue
        key = s.section_id
        if is_exec and key not in {"executive-1"}:
            story.append(PageBreak())
        elif not is_exec and key in {
            "registry",
            "formal",
            "simulation",
            "passports",
            "coverage",
            "appendix",
        }:
            story.append(PageBreak())
        elif not is_exec and key.startswith("timeline-"):
            story.append(PageBreak())
        major = (is_exec and (not key.startswith("key-") or key == "key-0")) or key in major_ids
        story.append(heading(s.title, "sec-" + str(index), major))
        if key.startswith("witness-"):
            i = int(key.split("-")[-1])
            story.extend(formal_witness(witness_list[i], i))
            continue
        if key.startswith("formal-"):
            for i, w in enumerate(report.formal[int(key.split("-")[-1])].result.conflicts):
                if i:
                    story.append(PageBreak())
                story.extend(formal_witness(w, i))
                story.append(Spacer(1, 15))
            continue
        if key.startswith(("timeline-", "scenario-")):
            story.extend(scenario(report.simulations[int(key.split("-")[-1])].result))
            continue
        if key == "appendix":
            story += [
                para("Трассировка и происхождение", st["sub"]),
                para(
                    "Полные структурированные payload, версии запросов и метрики сохранены в JSON-отчёте. Ниже — читаемый индекс, без повторения JSON в основном тексте.",
                    st["body"],
                ),
                table(
                    ["Параметр", "Значение"],
                    [
                        ["Модель анализа", report.metadata.model or "Не использовалась"],
                        ["Версия агента", report.metadata.agent_version],
                        ["Отпечаток документа", report.metadata.document_fingerprint],
                        ["Отпечаток кода", report.metadata.agent_source_identity],
                        ["Новые запросы Gemini", "0"],
                    ],
                ),
                Spacer(1, 12),
                table(
                    ["Этап", "HTTP", "Завершение", "Токены"],
                    [
                        [
                            str(x.get("stage", "")),
                            str(x.get("http_status", "")),
                            ", ".join(x.get("finish_reasons", [])),
                            str(x.get("total_tokens", "Нет данных")),
                        ]
                        for x in report.metrics.historical_inference
                    ],
                ),
            ]
            continue
        if key == "passports":
            dimension_names = {
                "source_integrity": "Целостность источника",
                "semantic_support": "Смысловая поддержка",
                "formalization_quality": "Формализация",
                "mathematical_verification": "Математическая проверка",
                "behavioral_verification": "Поведенческая проверка",
                "human_approval": "Одобрение человеком",
            }
            value_names = {
                "validated": "Проверено",
                "failed": "Не прошло",
                "not_run": "Не выполнялось",
                "not_applicable": "Не применимо",
                "not_approved": "Не одобрено",
                "assumption_dependent": "Зависит от допущений",
                "unavailable": "Недоступно",
                "supported": "Поддержано в области модели",
                "incomplete": "Неполно",
            }
            story.append(
                table(
                    ["Наблюдение", "Решение", "Измерения проверки"],
                    [
                        [
                            display(p.passport.finding_id),
                            ru(p.passport.decision.status),
                            "\n".join(
                                f"{dimension_names.get(k, k)}: "
                                + "; ".join(value_names.get(v, ru(v)) for v in value.split(","))
                                for k, value in p.passport.decision.dimensions.items()
                            ),
                        ]
                        for p in report.passports
                    ],
                )
            )
            continue
        group = (
            next((g for g in report.issue_groups if g.title in s.title), None)
            if key.startswith(("key-", "issue-"))
            else None
        )
        if group:
            matching = [x for x in report.findings if x.finding.finding_id in group.finding_ids]
            rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
            severity = min((x.finding.severity for x in matching), key=lambda x: rank[x])
            status = (
                "Частично поддержано моделью"
                if any(x.passport_status == "partially_supported_finding" for x in matching)
                else "Потенциальная тема • Семантика не подтверждена"
            )
            story.append(
                badge(ru(severity).upper() + " • " + status, colors.HexColor(SEVERITY[severity]))
            )
        for text in s.paragraphs:
            if key.startswith("req-") and text.startswith("Исходная формулировка:"):
                requirement = report.requirements[int(key.split("-")[-1])]
                if not hasattr(doc, "printed_originals"):
                    doc.printed_originals = set()
                if requirement.original_text in doc.printed_originals:
                    text = (
                        "Семантическая формулировка: "
                        + requirement.statement
                        + "\nИсходный блок уже приведён выше; точная связь сохранена в индексах источников и JSON."
                    )
                else:
                    doc.printed_originals.add(requirement.original_text)
            if text.startswith(("Цитата:", "Цитата из источника:", "Исходный блок:")):
                # Quote text stays verbatim. A reused block is referenced, not reprinted repeatedly.
                quote = text.split("\nИсточник:", 1)[0]
                digest = hash(quote)
                if not hasattr(doc, "printed_quotes"):
                    doc.printed_quotes = set()
                if not is_exec and digest in doc.printed_quotes:
                    story.append(
                        para(
                            "Повторная цитата: см. ранее приведённый источник. "
                            + display(text.split("\nИсточник:")[-1]),
                            st["small"],
                        )
                    )
                else:
                    doc.printed_quotes.add(digest)
                    story.extend([note(text, True), Spacer(1, 8)])
            else:
                if report.formal and "no formal verification" in text.lower():
                    text = (
                        "Историческое ограничение AI-прогона до текущей локальной проверки: " + text
                    )
                story.append(para(display(text), st["body"]))
        if s.headers:
            rows = s.rows[:3] if is_exec and key == "executive-1" else s.rows
            if rows != s.rows:
                story.append(
                    para(
                        "Три приоритетные темы. Полный перечень — в карте проблем ниже.",
                        st["small"],
                    )
                )
            story.extend([table(s.headers, rows), Spacer(1, 12)])
    if not is_exec:
        story += [
            PageBreak(),
            heading("Индекс источников и идентификаторов", "source-index"),
            para(
                "Короткие метки в тексте соответствуют точным оригинальным идентификаторам. Цитаты и диапазоны сохранены в каноническом JSON.",
                st["body"],
            ),
            table(
                ["Метка", "Оригинальный идентификатор / расположение"],
                [[alias, original] for original, alias in aliases.items()],
                resolve_aliases=False,
            ),
            Spacer(1, 12),
            table(
                ["Источник", "Строки / символы"],
                [
                    [
                        aliases[k],
                        f"{v.location.line_start}–{v.location.line_end}; {v.start}–{v.end}",
                    ]
                    for k, v in source_map.items()
                ],
            ),
        ]
    doc.multiBuild(story, maxPasses=4)
    from app.document_processing.pdf_support import reader

    if len(reader(target).pages) > configuration.max_pages:
        raise ValueError("PDF page limit exceeded")
