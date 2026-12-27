"""Printable, answer-bearing course reviews."""
import re
from io import BytesIO
from itertools import groupby
from urllib.parse import urljoin, urlsplit

import requests
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from PIL import Image

from models import clean_raw_answer
from regular import MOOC

TYPES = {'single': '单选题', 'multiple': '多选题', 'judgment': '判断题', 'fill': '填空题', 'big': '主观题'}
IMAGE_HOSTS = {'p.cldisk.com', 'p.ananas.chaoxing.com', 'p.chaoxing.com'}
IMAGE_LIMIT = 8 * 1024 * 1024


def _picture(session, url):
    """Read only images referenced by the review, without the course session."""
    try:
        for _ in range(4):
            parts = urlsplit(url)
            if parts.scheme != 'https' or parts.netloc not in IMAGE_HOSTS:
                return None
            with session.get(url, timeout=10, allow_redirects=False, stream=True) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers['Location'])
                    continue
                response.raise_for_status()
                data = bytearray()
                for chunk in response.iter_content(65536):
                    data.extend(chunk)
                    if len(data) > IMAGE_LIMIT:
                        return None
                with Image.open(BytesIO(data)) as image:
                    width, height = image.size
                    if width * height > 16000000:
                        return None
                    stream = BytesIO()
                    image.convert('RGBA').save(stream, format='PNG')
                    scale = min(0.75, 390 / width, 220 / height)
                    return stream, Pt(scale * width), Pt(scale * height)
    except (requests.RequestException, OSError, ValueError, Image.DecompressionBombError):
        return None
    return None


def _configure(doc):
    section = doc.sections[0]
    section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.left_margin = section.right_margin = Inches(1)
    section.top_margin = section.bottom_margin = Inches(1)
    styles = doc.styles

    def style(name, size, before=0, after=3, bold=False, color='000000', indent=0, keep=False):
        if name not in styles:
            styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH).base_style = styles['Normal']
        current = styles[name]
        current.font.name = 'Times New Roman'
        fonts = current.element.rPr.rFonts
        for attr in list(fonts.attrib):
            if attr.lower().endswith('theme'):
                del fonts.attrib[attr]
        fonts.set(qn('w:eastAsia'), 'Hiragino Sans GB')
        current.font.size = Pt(size)
        current.font.bold = bold
        current.font.color.rgb = RGBColor.from_string(color)
        fmt = current.paragraph_format
        fmt.space_before, fmt.space_after = Pt(before), Pt(after)
        fmt.left_indent = Pt(indent)
        fmt.keep_with_next = keep
        fmt.keep_together = True
        fmt.line_spacing = 1.1
        return current

    style('Normal', 12, after=6)
    title = style('Title', 18, after=6, bold=True, keep=True)
    for border in title.element.xpath('./w:pPr/w:pBdr'):
        border.getparent().remove(border)
    style('Heading 1', 15, before=12, after=6, bold=True, keep=True)
    style('Heading 2', 13, before=8, after=4, bold=True, keep=True)
    style('题干', 12, before=6, after=4, keep=True)
    option = style('选项', 12, after=2, indent=24, keep=True)
    option.paragraph_format.tab_stops.add_tab_stop(Inches(3.45))
    style('正确答案', 11, before=2, after=5, indent=24, bold=True, color='006052')
    style('答案解析', 11, after=6, indent=24, color='38485A')
    style('摘要', 11, color='455569', keep=True)
    style('Footer', 10, color='455569')
    footer = section.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    field = OxmlElement('w:fldSimple')
    field.set(qn('w:instr'), 'PAGE')
    footer._p.append(field)


def _insert(paragraph, text, pictures):
    parts = text.split('[图片]')
    paragraph.add_run(parts[0])
    for part, picture in zip(parts[1:], pictures, strict=True):
        stream, width, height = picture
        paragraph.add_run().add_picture(stream, width=width, height=height)
        paragraph.add_run(part)


def _write_question(doc, question, answer, pictures, regular):
    stem = doc.add_paragraph(style='题干')
    stem.add_run(f'{question.number}.  ').bold = True
    text = question.stem
    if not regular:
        text = re.sub(r'^\d+[、.．](?!\d)\s*', '', text)
    _insert(stem, text, pictures.get('stem', []))
    compact = all(len(value) <= 11 and '[图片]' not in value for value in question.options.values())
    for index, (letter, value) in enumerate(question.options.items()):
        if compact and index % 2:
            option.add_run('\t')
        else:
            option = doc.add_paragraph(style='选项')
        option.add_run(f'{letter}.  ')
        _insert(option, value, pictures.get(letter, []))
    line = doc.add_paragraph(style='正确答案')
    line.add_run('正确答案　')
    _insert(line, answer, pictures.get('answer', []))
    if question.explanation:
        line.paragraph_format.keep_with_next = True
        analysis = doc.add_paragraph(style='答案解析')
        analysis.add_run('解析　').bold = True
        _insert(analysis, question.explanation, pictures.get('explanation', []))


def build_docx(report):
    doc = Document()
    _configure(doc)
    title = f'{report.course_name} 复习题库'
    doc.core_properties.title = title
    doc.add_paragraph(title, style='Title').alignment = WD_ALIGN_PARAGRAPH.CENTER
    summary = doc.add_paragraph(style='摘要')
    summary.alignment = WD_ALIGN_PARAGRAPH.CENTER
    cache = {}
    entries = []
    missing_images = []
    with requests.Session() as session:
        session.headers['Referer'] = MOOC + '/'
        for question in report.questions:
            answer = clean_raw_answer(question.answer)
            if not answer or question.status not in ('parsed', 'incomplete_content'):
                continue
            if question.status == 'incomplete_content' and (
                not question.image_urls
                or not question.stem
                or any(not value for value in question.options.values())
            ):
                continue
            fields = dict(question.options, stem=question.stem, answer=answer, explanation=question.explanation)
            pictures = {}
            for key, text in fields.items():
                urls = question.image_urls.get(key, [])
                if text.count('[图片]') != len(urls):
                    break
                for url in urls:
                    if url not in cache:
                        cache[url] = _picture(session, url)
                    pictures.setdefault(key, []).append(cache[url])
                if None in pictures.get(key, []):
                    break
            else:
                entries.append((question, answer, pictures))
                continue
            missing_images.append(str(question.number))
    if missing_images:
        report.diagnostics.append('Word 缺少配图，已跳过题号 ' + '、'.join(missing_images))
    skipped = len(report.questions) - len(entries) - len(missing_images)
    if skipped:
        report.diagnostics.append(f'Word 已跳过 {skipped} 道缺少可确认答案或内容不完整的题，可用 --format json 查看记录')
    if not entries:
        return None, 0
    summary.add_run(f'共 {len(entries)} 题，含正确答案')
    for category, group in groupby(entries, key=lambda item: item[0].category):
        items = list(group)
        doc.add_heading(f'{category or "自测"}（{len(items)} 题）', level=1)
        for kind, section in groupby(items, key=lambda item: item[0].question_type):
            rows = list(section)
            if kind in TYPES:
                doc.add_heading(f'{TYPES[kind]}（{len(rows)} 题）', level=2)
            for question, answer, pictures in rows:
                _write_question(doc, question, answer, pictures, bool(report.source_counts))
    stream = BytesIO()
    doc.save(stream)
    return stream.getvalue(), len(entries)
