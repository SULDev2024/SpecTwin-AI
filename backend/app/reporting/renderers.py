"""Searchable PDF, editable OOXML and escaped offline HTML from identical report sections."""

import base64
import io
from html import escape
from pathlib import Path

from app.document_processing.pdf_support import render_page
from app.reporting.localization import ru
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from PIL import Image as PillowImage
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    Image,
    LongTable,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    TableStyle,
)

FONTS = Path(__file__).parent / "fonts"
INK = "#16324b"
ACCENT = "#006b75"


def font_setup():
    for name, filename in (("Noto", "NotoSans-Regular.ttf"), ("NotoBold", "NotoSans-Bold.ttf")):
        path = FONTS / filename
        if not path.is_file():
            raise ValueError("Bundled Cyrillic font unavailable; PDF generation blocked")
        if name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(name, str(path)))


def chart_png(report, limit=3):
    c = report.coverage
    if not c.total_source_blocks:
        return None
    font_setup()
    output = io.BytesIO()
    events = (
        report.simulations[0].result.timeline.entries[:12]
        if report.simulations and limit > 1
        else []
    )
    canvas = Canvas(output, pagesize=(560, 340 if events else 180), bottomup=0)
    canvas.setFont("Noto", 14)
    canvas.setFillColor(colors.HexColor(INK))
    canvas.drawString(20, 28, "Исходные блоки в контексте анализа")
    canvas.setFillColor(colors.HexColor("#e0e8ed"))
    canvas.rect(20, 55, 520, 35, fill=1, stroke=0)
    canvas.setFillColor(colors.HexColor(ACCENT))
    canvas.rect(
        20, 55, 520 * c.supplied_source_blocks / c.total_source_blocks, 35, fill=1, stroke=0
    )
    canvas.setFillColor(colors.HexColor(INK))
    canvas.setFont("Noto", 11)
    canvas.drawString(
        20,
        120,
        (
            f"В контексте: {c.supplied_source_blocks} / {c.total_source_blocks}; "
            f"вне: {c.unassessed_source_blocks}."
        ),
    )
    canvas.setFont("Noto", 10)
    canvas.drawString(20, 148, "Контекст не доказывает полноту проверки.")
    if events:
        canvas.drawString(20, 192, "Синтетическая хронология модели")
        canvas.line(24, 265, 536, 265)
        low, high = min(e.virtual_time for e in events), max(e.virtual_time for e in events)
        for event in events:
            x = 24 + 512 * (event.virtual_time - low) / (high - low or 1)
            canvas.setFillColor(colors.red if event.conflicts else colors.HexColor(ACCENT))
            canvas.circle(x, 265, 4, fill=1, stroke=0)
    canvas.showPage()
    canvas.save()
    return render_page(output.getvalue(), scale=1.5)


def html(report, chart=None):
    banner = (
        "СИНТЕТИЧЕСКАЯ ДЕМОНСТРАЦИЯ"
        if report.metadata.synthetic
        else "ОТЧЕТ ПО ДОСТУПНЫМ АРТЕФАКТАМ"
    )
    navigation = "".join(
        f'<a href="#{escape(s.section_id, quote=True)}">{i + 1}. {escape(s.title)}</a>'
        for i, s in enumerate(report.sections)
    )
    sections = []
    for i, s in enumerate(report.sections):
        content = "".join("<p>" + escape(p).replace("\n", "<br>") + "</p>" for p in s.paragraphs)
        if s.headers:
            content += (
                "<div class=scroll><table><thead><tr>"
                + "".join("<th>" + escape(x) + "</th>" for x in s.headers)
                + "</tr></thead><tbody>"
            )
            content += "".join(
                "<tr>"
                + "".join("<td>" + escape(str(c)).replace("\n", "<br>") + "</td>" for c in row)
                + "</tr>"
                for row in s.rows
            )
            content += "</tbody></table></div>"
        sections.append(
            f'<section id="{escape(s.section_id, quote=True)}">'
            f"<h2>{i + 1}. {escape(s.title)}</h2>{content}</section>"
        )
    image = (
        '<img alt="Охват исходных блоков" src="data:image/png;base64,'
        + base64.b64encode(chart).decode()
        + '">'
        if chart
        else ""
    )
    return (
        (
            '<!doctype html><html lang="ru"><meta charset="utf-8"><m'
            'eta name="viewport" content="width=device-width,initial'
            '-scale=1">\n<meta http-equiv="Content-Security-Policy" c'
            "ontent=\"default-src 'none'; style-src 'unsafe-inline'; "
            'img-src data:">\n<title>Отчет о проверке требований</tit'
            "le><style>\n*{box-sizing:border-box}body{margin:0;color:"
            "#16324b;background:#edf2f5;font:15px/1.55 system-ui,Ari"
            "al,sans-serif}\nheader,main{max-width:1080px;margin:auto"
            ";padding:36px;background:white}header{border-top:8px so"
            "lid #006b75}\nh1{font-size:34px;line-height:1.15}h2{font"
            "-size:23px;margin-top:32px}p,td{overflow-wrap:anywhere;"
            "white-space:normal}\n.badge{font-weight:700;color:#006b7"
            "5}nav{display:grid;gap:6px;margin:22px 0}nav a{color:#0"
            "0535d}table{border-collapse:collapse;width:100%;font-si"
            "ze:13px}\nth,td{padding:10px;text-align:left;border:1px "
            "solid #d2dce3;vertical-align:top}th{background:#16324b;"
            "color:white}tr:nth-child(even){background:#f2f6f8}\n.scr"
            "oll{overflow-x:auto}img{width:100%;max-width:700px}sect"
            "ion{border-top:1px solid #d2dce3;padding-top:12px}\n@med"
            "ia(max-width:600px){header,main{padding:20px}h1{font-si"
            "ze:27px}}\n@media print{body{background:white}nav{displa"
            "y:none}header,main{padding:0}thead{display:table-header"
            "-group}h2{break-after:avoid}tr{break-inside:avoid}}\n</s"
            "tyle>"
        )
        + f"<header><div class=badge>{banner}</div><h1>Отчет о проверке требований</h1>"
        + f"<p>{escape(report.document.filename)}</p><p>{escape(report.metadata.report_id)}</p>"
        + f"<p>{escape(report.summary.readiness)}</p>{image}<nav>{navigation}</nav></header><main>"
        + "".join(sections)
        + "</main></html>"
    )


def markdown(report):
    def cell(text):
        return escape(str(text)).replace("|", "\\|").replace("\n", "<br>")

    lines = [
        "# Отчет о проверке требований",
        "",
        report.document.filename,
        "",
        report.metadata.report_id,
        "",
    ]
    if report.metadata.synthetic:
        lines += ["**СИНТЕТИЧЕСКАЯ ДЕМОНСТРАЦИЯ**", ""]
    for i, s in enumerate(report.sections):
        lines += [f"## {i + 1} {s.title}", "", *[escape(p) for p in s.paragraphs], ""]
        if s.headers:
            lines += [
                "| " + " | ".join(cell(x) for x in s.headers) + " |",
                "| " + " | ".join("---" for _ in s.headers) + " |",
            ]
            lines += ["| " + " | ".join(cell(x) for x in row) + " |" for row in s.rows]
            lines.append("")
    return "\n".join(lines)


def pdf(report, target, configuration, chart=None):
    from app.reporting.premium_pdf import render

    return render(report, target, configuration)


def legacy_pdf(report, target, configuration, chart=None):
    font_setup()
    styles = dict(
        body=ParagraphStyle(
            "body",
            fontName="Noto",
            fontSize=9,
            leading=13.2,
            textColor=colors.HexColor(INK),
            spaceAfter=7,
            splitLongWords=True,
            wordWrap="CJK",
        ),
        title=ParagraphStyle("title", fontName="NotoBold", fontSize=29, leading=36, spaceAfter=22),
        heading=ParagraphStyle(
            "heading",
            fontName="NotoBold",
            fontSize=15,
            leading=20,
            spaceBefore=14,
            spaceAfter=10,
            keepWithNext=True,
            textColor=colors.HexColor(ACCENT),
        ),
        cell=ParagraphStyle(
            "cell", fontName="Noto", fontSize=7.8, leading=11, wordWrap="CJK", splitLongWords=True
        ),
        th=ParagraphStyle(
            "th",
            fontName="NotoBold",
            fontSize=8,
            leading=11,
            textColor=colors.white,
            wordWrap="CJK",
        ),
    )

    def p(text, style="body"):
        return Paragraph(escape(str(text)).replace("\n", "<br/>"), styles[style])

    story = [
        Spacer(1, 70),
        p("Отчет о проверке требований", "title"),
        p(report.document.filename),
        p(
            "СИНТЕТИЧЕСКАЯ ДЕМОНСТРАЦИЯ"
            if report.metadata.synthetic
            else "Проверка по доступным артефактам",
            "heading",
        ),
        p("Статус анализа: " + ru(report.metadata.analysis_status)),
        p(report.summary.readiness),
        Spacer(1, 15),
        p("Идентификатор отчета: " + report.metadata.report_id),
        p("Отпечаток документа: " + report.metadata.document_fingerprint),
        p("Дата формирования: " + report.metadata.generated_at.strftime("%Y-%m-%d %H:%M UTC")),
        p("Текущая генерация: без запросов к Gemini."),
        PageBreak(),
    ]
    if chart:
        chart_width, chart_height = PillowImage.open(io.BytesIO(chart)).size
        story += [
            Image(io.BytesIO(chart), width=480, height=480 * chart_height / chart_width),
            Spacer(1, 14),
        ]
    for i, s in enumerate(report.sections):
        story.append(p(f"{i + 1}. {s.title}", "heading"))
        story.extend(p(x) for x in s.paragraphs)
        if s.headers:
            n = len(s.headers)
            widths = [180, 315] if n == 2 else [495 / n] * n
            data = [[p(x, "th") for x in s.headers]] + [
                [p(x, "cell") for x in row] for row in s.rows
            ]
            table = LongTable(
                data, colWidths=widths, repeatRows=1, splitByRow=1, splitInRow=1, hAlign="LEFT"
            )
            table.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(INK)),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#ccd8df")),
                        (
                            "ROWBACKGROUNDS",
                            (0, 1),
                            (-1, -1),
                            [colors.white, colors.HexColor("#f2f6f8")],
                        ),
                        ("LEFTPADDING", (0, 0), (-1, -1), 7),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
                        ("TOPPADDING", (0, 0), (-1, -1), 7),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                    ]
                )
            )
            story += [table, Spacer(1, 10)]

    def furniture(canvas, doc):
        if doc.page > configuration.max_pages:
            raise ValueError("PDF page limit exceeded")
        canvas.setFont("Noto", 8)
        canvas.setFillColor(colors.HexColor(INK))
        canvas.drawString(50, 810, "SpecTwin AI    Проверка требований")
        canvas.drawRightString(
            545, 810, "Синтетический пример" if report.metadata.synthetic else "Доступные артефакты"
        )
        canvas.drawString(50, 30, "Ограничения и охват являются частью выводов отчета")
        canvas.drawRightString(545, 30, f"Страница {doc.page}")

    document = SimpleDocTemplate(
        str(target),
        pagesize=A4,
        rightMargin=50,
        leftMargin=50,
        topMargin=54,
        bottomMargin=52,
        title="Отчет о проверке требований",
        author="SpecTwin AI",
    )
    document.build(story, onFirstPage=furniture, onLaterPages=furniture)


def docx(report, target, chart=None):
    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.top_margin, section.bottom_margin = Cm(2), Cm(2)
    section.left_margin, section.right_margin = Cm(1.8), Cm(1.8)
    normal = document.styles["Normal"]
    normal.font.name = "Noto Sans"
    normal.font.size = Pt(10)
    normal.paragraph_format.space_after = Pt(7)
    for name in ("Title", "Heading 1", "Heading 2"):
        document.styles[name].font.name = "Noto Sans"
        document.styles[name].font.color.rgb = RGBColor.from_string("16324B")
    section.header.paragraphs[0].text = "SpecTwin AI    Проверка требований"
    footer = section.footer.paragraphs[0]
    footer.add_run("Страница ")
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)
    document.add_paragraph("Отчет о проверке требований", "Title")
    document.add_paragraph(report.document.filename)
    document.add_paragraph(
        "СИНТЕТИЧЕСКАЯ ДЕМОНСТРАЦИЯ"
        if report.metadata.synthetic
        else "Проверка по доступным артефактам"
    )
    document.add_paragraph(report.summary.readiness)
    document.add_paragraph(report.metadata.report_id)
    document.add_paragraph(report.metadata.generated_at.strftime("%Y-%m-%d %H:%M UTC"))
    document.add_page_break()
    if chart:
        document.add_picture(io.BytesIO(chart), width=Cm(16))
    for i, s in enumerate(report.sections):
        document.add_heading(f"{i + 1} {s.title}", level=1)
        for text in s.paragraphs:
            document.add_paragraph(text)
        if s.headers:
            table = document.add_table(rows=1, cols=len(s.headers))
            table.style = "Light Shading Accent 1"
            for cell, text in zip(table.rows[0].cells, s.headers):
                cell.text = text
            repeat = OxmlElement("w:tblHeader")
            table.rows[0]._tr.get_or_add_trPr().append(repeat)
            for row in s.rows:
                for cell, text in zip(table.add_row().cells, row):
                    cell.text = str(text)
            for row in table.rows:
                for cell in row.cells:
                    for paragraph in cell.paragraphs:
                        for run in paragraph.runs:
                            run.font.size = Pt(8)
        if s.section_id.startswith("executive-") or s.section_id == "contents":
            document.add_page_break()
    document.core_properties.author = "SpecTwin AI"
    document.core_properties.title = "Отчет о проверке требований"
    document.save(target)
