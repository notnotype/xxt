import argparse
import datetime
import getpass
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from functools import wraps
from json import dumps, loads
from pathlib import Path
from typing import Dict
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from loguru import logger
from lxml.etree import HTML
from requests import Session
from requests.cookies import cookiejar_from_dict
from Crypto.Cipher import DES
from Crypto.Util.Padding import pad

from models import (
    CourseUnavailableError, ExportError, LoginError, Question, SessionExpiredError,
    XXTError, clean_raw_answer, infer_heading_type,
)
from regular import CourseReviews, RegularCourses

RED = '\033[31m'
BLUE = '\033[34m'
GREEN = '\033[32m'
RESET = '\033[0m'

QBANK_SCHEMA_URL = 'https://raw.githubusercontent.com/Junpgle/HFUT-QuestionBank/main/docs/schemas/question-bank.schema.json'
DEFAULT_SESSION_FILE = '.xxt_session.json'
SUPPORTED_FORMATS = ('docx', 'qbank', 'json', 'txt', 'xlsx')
DEFAULT_FORMATS = ('docx',)
EXAM_URL_REQUIRED_PARAMS = ('courseId', 'classId', 'tId', 'id', 'enc', 'cpi')
NEW_SELFTEST_HINT = (
    '若该课程在学习通课程页有「自测」入口（新版课程自测），请在浏览器中点「去练习」进入刷题自测、'
    '把题目答完，然后复制作答页地址栏链接，使用 --exam-url 导出（交互菜单中输入 u）。'
)

_JUDGMENT_TRUE = {'对', '正确', '√', 'true', '1', 'yes', 't'}
_JUDGMENT_FALSE = {'错', '错误', '×', 'false', '0', 'no', 'f'}


@dataclass
class ParseReport:
    """Extraction result, including data that could not be parsed safely."""

    questions: list[Question]
    diagnostics: list[str] = field(default_factory=list)

    @property
    def source_question_count(self) -> int:
        return len(self.questions)

    @property
    def parsed_question_count(self) -> int:
        return sum(question.status == 'parsed' for question in self.questions)


@dataclass
class CrawlReport:
    """The observable outcome of one course export."""

    course_id: str
    course_name: str
    questions: list[Question]
    diagnostics: list[str] = field(default_factory=list)
    output_files: list[Path] = field(default_factory=list)
    source_counts: dict[str, int] = field(default_factory=dict)
    word_count: int | None = None

    @property
    def total_questions(self) -> int:
        return len(self.questions)

    @property
    def complete_questions(self) -> int:
        return sum(question.status == 'parsed' for question in self.questions)

    @property
    def incomplete_questions(self) -> int:
        return self.total_questions - self.complete_questions


class QuestionParser:
    """Parse a result page without silently discarding unmatched questions."""

    QUESTION_XPATH = ('//div[contains(concat(" ", normalize-space(@class), " "), " zm_box ") '
                      'and contains(concat(" ", normalize-space(@class), " "), " bgColor ")]')
    ANSWER_XPATH = ('//div[contains(concat(" ", normalize-space(@class), " "), " zr_bg ") '
                    'or contains(concat(" ", normalize-space(@class), " "), " zr_bg1 ")]')

    @staticmethod
    def _text(element) -> str:
        return ''.join(text.strip() for text in element.xpath('.//text()') if text.strip())

    @staticmethod
    def _split_options(text: str) -> tuple[str, dict[str, str]]:
        matches = list(re.finditer(r'(?<![A-Za-z])([A-H])\s*[.、:：]\s*', text))
        if not matches:
            return text, {}
        options = {}
        for index, match in enumerate(matches):
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            options[match.group(1)] = text[match.end():end].strip()
        return text[:matches[0].start()].strip(), options

    def _extract_question_parts(self, element) -> tuple[str, dict[str, str]]:
        key_lists = element.xpath('.//ul[contains(concat(" ", normalize-space(@class), " "), " zm_key ")]')
        if not key_lists:
            return self._split_options(self._text(element))

        stem_parts = element.xpath(
            './/text()[not(ancestor::ul['
            'contains(concat(" ", normalize-space(@class), " "), " zm_key ") '
            'or contains(concat(" ", normalize-space(@class), " "), " zr_icon ")'
            '])]'
        )
        stem = ''.join(part.strip() for part in stem_parts if part.strip())
        options: dict[str, str] = {}
        for item in key_lists[0].xpath('./li'):
            letter_nodes = item.xpath('.//*[contains(concat(" ", normalize-space(@class), " "), " zletter ")]')
            if letter_nodes:
                letter = self._text(letter_nodes[0]).strip().rstrip('.、:：').upper()
                value_parts = item.xpath(
                    './/text()[not(ancestor::*[contains(concat(" ", normalize-space(@class), " "), " zletter ")])]'
                )
                value = ''.join(part.strip() for part in value_parts if part.strip())
                if re.fullmatch(r'[A-H]', letter):
                    options[letter] = value
                    continue
            _, fallback_options = self._split_options(self._text(item))
            options.update(fallback_options)

        if not options:
            return self._split_options(stem)
        return stem, options

    def parse(self, page: str) -> ParseReport:
        html = HTML(page)
        question_nodes = html.xpath(self.QUESTION_XPATH)
        answer_nodes = html.xpath(self.ANSWER_XPATH)
        questions: list[Question] = []
        diagnostics: list[str] = []
        answer_mapping_is_reliable = len(question_nodes) == len(answer_nodes)

        if question_nodes and not answer_mapping_is_reliable:
            diagnostics.append(
                f'题目节点数为 {len(question_nodes)}，答案节点数为 {len(answer_nodes)}；答案对应关系不可靠'
            )

        for index, question_node in enumerate(question_nodes, start=1):
            heading_nodes = question_node.xpath(
                'preceding-sibling::h1[contains(concat(" ", normalize-space(@class), " "), " zm_title ")][1]'
            )
            question_type = infer_heading_type(self._text(heading_nodes[0])) if heading_nodes else ''
            stem, options = self._extract_question_parts(question_node)
            if answer_mapping_is_reliable:
                answer = self._text(answer_nodes[index - 1])
                status = 'parsed' if answer else 'missing_answer'
                if not answer:
                    diagnostics.append(f'第 {index} 题的答案节点为空')
            else:
                answer = self._text(answer_nodes[index - 1]) if index <= len(answer_nodes) else ''
                status = 'ambiguous_answer_mapping'
            questions.append(Question(index, stem, answer, status, options, question_type=question_type))

        if len(answer_nodes) > len(question_nodes):
            diagnostics.append(
                f'检测到 {len(answer_nodes) - len(question_nodes)} 个无法匹配题目的答案节点'
            )
        if not question_nodes:
            diagnostics.append('未识别到题目节点；页面结构可能已变更或该课程没有可查看的题目')
        return ParseReport(questions, diagnostics)


def _class_xpath(name: str) -> str:
    return f'contains(concat(" ", normalize-space(@class), " "), " {name} ")'


_BLOCK_TAGS = {'p', 'div', 'br', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'table', 'ul', 'ol'}
_EXAM_TYPE_NAMES = {
    '单选题': 'single',
    '多选题': 'multiple',
    '判断题': 'judgment',
    '填空题': 'fill',
}


def _rich_text(element, skip_classes: frozenset[str] = frozenset()) -> str:
    """Readable text of an element: block tags become line breaks, spaces inside lines are kept."""
    parts: list[str] = []

    def walk(node):
        tag = node.tag if isinstance(node.tag, str) else ''
        classes = set((node.get('class') or '').split()) if tag else set()
        skipped = not tag or tag in ('script', 'style') or bool(classes & skip_classes)
        if not skipped:
            if tag in _BLOCK_TAGS:
                parts.append('\n')
            if node.text:
                parts.append(node.text)
            for child in node:
                walk(child)
            if tag in _BLOCK_TAGS:
                parts.append('\n')
        if node.tail:
            parts.append(node.tail)

    if element.text:
        parts.append(element.text)
    for child in element:
        walk(child)
    lines = (re.sub(r'\s+', ' ', line).strip() for line in ''.join(parts).split('\n'))
    return '\n'.join(line for line in lines if line)


class ExamPageParser:
    """Parse one question page of the new-style course self-test (mooc1 exam-ans, 刷题自测).

    The page only shows the correct answer (``span.yoursanswer``) after the
    question was answered in the browser; unanswered questions are reported as
    ``missing_answer`` instead of being guessed.
    """

    QUESTION_XPATH = f'//div[{_class_xpath("questionLi")}]'
    SUB_QUESTION_XPATH = f'.//div[{_class_xpath("reading_answer")} or {_class_xpath("filling_answer")}]'

    @staticmethod
    def exam_title(html) -> str:
        titles = html.xpath(f'//h2[{_class_xpath("h2_subject")}]')
        return _rich_text(titles[0]).replace('\n', ' ') if titles else ''

    @staticmethod
    def question_count(html, page: str) -> int:
        cards = html.xpath(f'//ul[{_class_xpath("topicNumber_list")}]/li')
        if cards:
            return len(cards)
        match = re.search(r'题量\s*[:：]\s*(\d+)', page)
        return int(match.group(1)) if match else 0

    @staticmethod
    def _options(container) -> dict[str, str]:
        options: dict[str, str] = {}
        # 单选题选项标记为 num_option，多选题为 num_option_dx
        for span in container.xpath(f'.//span[{_class_xpath("num_option")} or {_class_xpath("num_option_dx")}]'):
            letter = ''.join(span.itertext()).strip().upper()
            if not re.fullmatch(r'[A-H]', letter):
                continue
            values = span.getparent().xpath(f'.//div[{_class_xpath("answer_p")}]')
            options[letter] = _rich_text(values[0]) if values else ''
        return options

    @staticmethod
    def _answer(span) -> str:
        data = (span.get('data') or '').strip().lower()
        if data == 'true':
            return '对'
        if data == 'false':
            return '错'
        return _rich_text(span).replace('\n', ' ')

    @staticmethod
    def _explanation(scope) -> str:
        nodes = scope.xpath(
            f'.//div[{_class_xpath("status2")}][span[{_class_xpath("analysis_answer")} and contains(., "答案解析")]]'
            f'/span[{_class_xpath("status3")}]'
        )
        return _rich_text(nodes[0]) if nodes else ''

    @staticmethod
    def _type_from_name(name: str) -> str:
        for key, value in _EXAM_TYPE_NAMES.items():
            if key in name:
                return value
        return infer_heading_type(name)

    def parse(self, page: str, category: str = '') -> ParseReport:
        html = HTML(page)
        nodes = html.xpath(self.QUESTION_XPATH)
        if not nodes:
            return ParseReport([], ['作答页中未识别到题目节点；链接可能已失效或页面结构已变更'])
        node = nodes[0]
        diagnostics: list[str] = []

        headings = node.xpath(f'.//h3[{_class_xpath("mark_name")}]')
        raw_stem = _rich_text(headings[0], frozenset({'colorShallow'})) if headings else ''
        number_match = re.match(r'\s*(\d+)\s*[.、．]\s*', raw_stem)
        number = int(number_match.group(1)) if number_match else 0
        stem = raw_stem[number_match.end():].strip() if number_match else raw_stem.strip()

        type_names = node.xpath('.//input[starts-with(@id, "typeName")]/@value')
        type_name = type_names[0].strip() if type_names else ''
        if not type_name and headings:
            type_name = ''.join(headings[0].xpath(f'.//span[{_class_xpath("colorShallow")}]//text()'))
        answers = [self._answer(span) for span in node.xpath(f'.//span[{_class_xpath("yoursanswer")}]')]

        sub_nodes = node.xpath(self.SUB_QUESTION_XPATH)
        if not sub_nodes:
            answer = answers[0] if answers else ''
            status = 'parsed' if answer else 'missing_answer'
            if not answer:
                diagnostics.append(f'第 {number} 题尚未作答，页面不显示正确答案')
            answer_areas = node.xpath(f'.//div[{_class_xpath("stem_answer")}]')
            options = self._options(answer_areas[0]) if answer_areas else {}
            question_type = self._type_from_name(type_name)
            if question_type == 'judgment':
                options = {}
            return ParseReport([Question(
                number, stem, answer, status, options,
                question_type=question_type,
                category=category,
                explanation=self._explanation(node),
            )], diagnostics)

        # Composite question (完形填空 / 阅读理解): one Question per blank or sub-question.
        mapping_is_reliable = len(answers) == len(sub_nodes)
        if answers and not mapping_is_reliable:
            diagnostics.append(
                f'第 {number} 题有 {len(sub_nodes)} 个小题但只有 {len(answers)} 个答案；答案对应关系不可靠'
            )
        elif not answers:
            diagnostics.append(f'第 {number} 题尚未作答，页面不显示正确答案')
        questions: list[Question] = []
        for index, sub_node in enumerate(sub_nodes, start=1):
            titles = sub_node.xpath(f'.//div[{_class_xpath("reader_answer_tit")}]')
            if titles:
                label = _rich_text(titles[0], frozenset({'read_type'})).replace('\n', ' ')
                sub_type_name = ''.join(titles[0].xpath(f'.//span[{_class_xpath("read_type")}]//text()'))
            else:
                blank_numbers = sub_node.xpath(f'.//span[{_class_xpath("filling_num")}]//text()')
                label = f'第{"".join(blank_numbers).strip() or f"({index})"}空'
                sub_type_name = ''
            sub_type = self._type_from_name(sub_type_name) if sub_type_name else 'single'
            if mapping_is_reliable:
                answer, status = answers[index - 1], 'parsed'
            elif answers:
                answer = answers[index - 1] if index <= len(answers) else ''
                status = 'ambiguous_answer_mapping'
            else:
                answer, status = '', 'missing_answer'
            questions.append(Question(
                number,
                f'{stem}\n{label}' if stem else label,
                answer,
                status,
                self._options(sub_node),
                question_type=sub_type if sub_type in ('single', 'multiple') else 'single',
                category=category,
            ))
        return ParseReport(questions, diagnostics)


def _strip_question_number(stem: str) -> str:
    stripped = re.sub(r'^\s*\d+\s*[、.．]\s*', '', stem).strip()
    return stripped or stem.strip()


def _extract_option_letters(text: str) -> list[str]:
    letters: list[str] = []
    for char in text.upper():
        if 'A' <= char <= 'H' and char not in letters:
            letters.append(char)
    return letters


def _format_fill_answer(cleaned_answer: str) -> str:
    pattern = re.compile(
        r'第[一二三四五六七八九十\d]+空\s*[：:]\s*(.*?)(?=第[一二三四五六七八九十\d]+空\s*[：:]|$)',
        flags=re.S,
    )
    blanks = [match.group(1).strip(' \t\r\n；;') for match in pattern.finditer(cleaned_answer)]
    blanks = [blank for blank in blanks if blank]
    if not blanks:
        return cleaned_answer
    if len(blanks) == 1:
        return blanks[0]
    return '；'.join(f'填空{idx}：{value}' for idx, value in enumerate(blanks, start=1))


def to_qbank_question(question: Question) -> dict | None:
    """Convert a parsed Question into the strict HFUT-QuestionBank JSON schema."""
    if question.status != 'parsed':
        return None
    stem = _strip_question_number(question.stem)
    cleaned_answer = clean_raw_answer(question.answer)
    if not stem or not cleaned_answer:
        return None

    option_keys = [
        key for key in sorted(question.options)
        if key in 'ABCDEFGH' and question.options[key].strip()
    ]
    options_list = [question.options[key].strip() for key in option_keys]

    qtype = question.question_type
    if not qtype:
        if len(options_list) >= 2:
            letters = _extract_option_letters(cleaned_answer)
            qtype = 'multiple' if len(letters) >= 2 else 'single'
        elif cleaned_answer.lower() in _JUDGMENT_TRUE or cleaned_answer.lower() in _JUDGMENT_FALSE:
            qtype = 'judgment'
        elif re.search(r'第[一二三四五六七八九十\d]+空\s*[：:]', cleaned_answer) or re.search(
            r'(\(\s*\)|（\s*）|_{3,}|\[填空\d*\])', stem
        ):
            qtype = 'fill'
        else:
            qtype = 'big'

    item: dict = {'type': qtype, 'question': stem}
    if qtype in ('single', 'multiple'):
        if not (2 <= len(options_list) <= 8):
            return None
        letters = _extract_option_letters(cleaned_answer)
        if not letters or any(letter not in option_keys for letter in letters):
            return None
        key_remap = {key: 'ABCDEFGH'[idx] for idx, key in enumerate(option_keys)}
        mapped_letters = [key_remap[letter] for letter in letters]
        if len(mapped_letters) == 1:
            item['type'] = 'single'
            item['options'] = options_list
            item['answer'] = mapped_letters[0]
        elif 2 <= len(mapped_letters) <= len(options_list):
            item['type'] = 'multiple'
            item['options'] = options_list
            item['answer'] = ''.join(sorted(mapped_letters))
        else:
            return None
    elif qtype == 'judgment':
        lowered = cleaned_answer.lower()
        if lowered in _JUDGMENT_TRUE:
            item['answer'] = True
        elif lowered in _JUDGMENT_FALSE:
            item['answer'] = False
        else:
            return None
    elif qtype == 'fill':
        fill_answer = _format_fill_answer(cleaned_answer)
        if not fill_answer:
            return None
        item['answer'] = fill_answer
    elif qtype == 'big':
        item['answer'] = cleaned_answer
    else:
        return None

    if question.explanation.strip():
        item['explanation'] = question.explanation.strip()
    if question.category.strip():
        item['category'] = question.category.strip()
    return item


def build_qbank_payload(questions: list[Question]) -> tuple[dict, int]:
    """Build a Qbank JSON payload and return (payload, skipped_count)."""
    converted: list[dict] = []
    skipped = 0
    for question in questions:
        qbank_item = to_qbank_question(question)
        if qbank_item is None:
            skipped += 1
        else:
            converted.append(qbank_item)
    return {'$schema': QBANK_SCHEMA_URL, 'questions': converted}, skipped


def get_time(length=10):
    return str(time.time()).replace('.', '')[:length]


def get_uuid():
    return str(uuid.uuid4()).replace('-', '')


class XXT:

    def __init__(self):
        self.default_headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.77 Safari/537.36'
        }
        self.client = Session()
        self.proxies = {}
        self.timeout = 15
        self.page_delay = 0.2
        self._exam_answer_ids = {}
        self._exam_categories = {}
        self._dir_categories = {}
        self._course_names = {}

    def set_proxies(self, proxies: Dict):
        self.proxies = proxies

    @wraps(requests.get)
    def get(self, url, **kwargs):
        temp_headers = self.default_headers.copy()
        temp_headers.update(kwargs['headers'] if 'headers' in kwargs else {})
        kwargs['headers'] = temp_headers
        kwargs.setdefault('proxies', self.proxies)
        kwargs.setdefault('timeout', self.timeout)
        return self.client.get(url, **kwargs)

    @wraps(requests.post)
    def post(self, url, **kwargs):
        temp_headers = self.default_headers.copy()
        temp_headers.update(kwargs['headers'] if 'headers' in kwargs else {})
        kwargs['headers'] = temp_headers
        kwargs.setdefault('proxies', self.proxies)
        kwargs.setdefault('timeout', self.timeout)
        return self.client.post(url, **kwargs)

    def set_cookie(self, cookies: str):
        cookies_dict = {}
        for cookie in cookies.strip().split(';'):
            if not cookie.strip() or '=' not in cookie:
                continue
            k, v = cookie.strip().split('=', 1)
            if not k:
                continue
            cookies_dict[k.strip()] = v.strip()
        self.default_headers['Cookie'] = cookies
        self.client.cookies = cookiejar_from_dict(cookies_dict, self.client.cookies, True)

    def get_exam_id(self, course_id, class_id, cpi, dir_id):
        url = 'https://exm-mayuan-ans.chaoxing.com/selftest/start-test' \
              f'?courseId={course_id}&classId={class_id}&cpi={cpi}&dirid={dir_id}&reset=true&protocol_v=1'
        resp = self.get(url)
        resp.raise_for_status()
        category_match = re.search(
            r'题库目录\s*[：:]\s*</span>\s*<span[^>]*>\s*([^<]+?)\s*</span>',
            resp.text,
            re.I,
        )
        category = category_match.group(1).strip() if category_match else ''

        result = re.search('examId=(.*?)&', resp.text, re.I)
        if not result:
            raise CourseUnavailableError(
                f'自测目录 {dir_id} 未返回 examId；题目可能不可用或页面结构已变更'
            )
        exam_id = result.group(1).strip()
        answer_source = resp.text

        if exam_id == '0':
            action_match = re.search(r'(/selftest/start-test-action\?[^"\'\s]+)', resp.text)
            action_path = (
                action_match.group(1)
                if action_match
                else f'/selftest/start-test-action?courseId={course_id}&classId={class_id}'
                     f'&examId=0&source=0&examAnswerId=0&cpi={cpi}&dirid={dir_id}&isphone=true'
            )
            action_resp = self.get(
                f'https://exm-mayuan-ans.chaoxing.com{action_path}',
                allow_redirects=False,
            )
            action_resp.raise_for_status()
            location = getattr(action_resp, 'headers', {}).get('Location', '')
            resolved = re.search(r'(?:tId|examId)=([^&#"\'\s]+)', f'{location}\n{action_resp.text}', re.I)
            if not resolved or resolved.group(1) in ('', '0'):
                raise CourseUnavailableError(
                    f'自测目录 {dir_id} 未生成有效 examId；该目录可能暂无题目或页面结构已变更'
                )
            exam_id = resolved.group(1).strip()
            answer_source = f'{location}\n{action_resp.text}\n{resp.text}'

        answer_result = re.search(r'examAnswerId=([^&"\'\s]+)', answer_source, re.I)
        if answer_result and answer_result.group(1) not in ('', '0'):
            self._exam_answer_ids[exam_id] = answer_result.group(1)
        if category:
            self._exam_categories[exam_id] = category
        return exam_id

    def get_answer_url(self, course_id, class_id, cpi, exam_id):
        answer_id = self._exam_answer_ids.get(exam_id)
        if not answer_id or answer_id == '0':
            answer_id = '301964'
        query = urlencode({
            'courseId': course_id,
            'classId': class_id,
            'examId': exam_id,
            'examAnswerId': answer_id,
            'protocol_v': 1,
        })
        return f'https://exm-mayuan-ans.chaoxing.com/exam/phone/look-detail?{query}'

    def get_question_report(self, answer_url):
        resp = self.get(answer_url)
        resp.raise_for_status()
        report = QuestionParser().parse(resp.text)
        for diagnostic in report.diagnostics:
            logger.warning(diagnostic)
        return report

    def get_question_answers(self, answer_url):
        """Backward-compatible tuple view of :meth:`get_question_report`."""
        report = self.get_question_report(answer_url)
        return [(question.stem, question.answer) for question in report.questions]

    def get_courses(self, fid=None):
        fid = fid or self.client.cookies.get('fid', None)
        if not fid:
            raise SessionExpiredError('登录状态已失效（Cookie 中缺少 fid），请重新登录')
        url = f'https://exm-mayuan-ans.chaoxing.com/selftest/courses?fid={fid}'
        resp = self.get(url)
        resp.raise_for_status()
        html = HTML(resp.text)
        course_list = html.xpath('//ul[@class="infoList"]/li/@id')
        course_title = html.xpath('//ul[@class="infoList"]/li/div/p/span/text()')
        return list(zip(course_list, course_title))

    def resolve_course_parameters(self, course_id, class_id=None, cpi=None):
        """Return the self-test parameters or explain why the course cannot run.

        Supplying both optional parameters is an explicit recovery path for a
        compatible page whose hidden fields are unavailable to the parser.
        """
        if bool(class_id) != bool(cpi):
            raise ValueError('classId 和 cpi 必须同时提供')
        if class_id and cpi:
            return str(class_id), str(cpi)

        api = f'https://exm-mayuan-ans.chaoxing.com/selftest/mode?courseId={course_id}'
        resp = self.get(api)
        resp.raise_for_status()
        html = HTML(resp.text)
        class_ids = html.xpath('//input[@name="classId"]/@value')
        cpis = html.xpath('//input[@name="cpi"]/@value')
        if not class_ids or not cpis:
            page_text = ''.join(html.xpath('//text()')).strip()
            detail = f' 页面提示：{page_text[:120]}' if page_text else ''
            hint = f' {NEW_SELFTEST_HINT}' if '不允许自测' in page_text else ''
            raise CourseUnavailableError(
                f'课程 {course_id} 未提供自测参数（classId/cpi）。'
                f'该课程可能未开通自测或页面结构已变更。{detail}{hint}'
            )
        return class_ids[0], cpis[0]

    def get_test_ids(self, course_id, class_id, cpi):
        url = f'https://exm-mayuan-ans.chaoxing.com/selftest/chapter-test' \
              f'?courseId={course_id}&classId={class_id}&cpi={cpi}'
        resp = self.get(url)
        resp.raise_for_status()
        html = HTML(resp.text)
        test_list = []
        for item in html.xpath('//div[@class="topicList"]/ul[@class="con"]/li'):
            dir_id = item.get('id')
            if not dir_id:
                continue
            test_list.append(dir_id)
            title = ''.join(text.strip() for text in item.xpath('.//text()') if text.strip())
            if title:
                self._dir_categories[dir_id] = title
        return test_list
    
    def login(self, username, password):
        def encrypt(text):
            key = b'u2oh6Vu^'
            pad_pkcs7 = pad(text.encode(), DES.block_size, style='pkcs7')
            des = DES.new(key, DES.MODE_ECB)
            return des.encrypt(pad_pkcs7).hex()
        api = 'https://passport2.chaoxing.com/fanyalogin'
        data = {
            'fid': '-1',
            'uname': username,
            'password': encrypt(password),
            'refer': 'https%3A%2F%2Fi.chaoxing.com',
            't': 'true',
            'forbidotherlogin': '0',
            'validate': None,
        }
        resp = self.post(api, data=data)
        resp.raise_for_status()
        try:
            result = resp.json()
        except ValueError as error:
            raise LoginError('登录接口未返回有效数据，请稍后重试或更新登录地址') from error
        if not isinstance(result, dict):
            raise LoginError('登录接口返回了未知数据格式，请稍后重试或更新程序')
        logger.debug('登录接口返回 status={}', bool(result.get('status')))
        if not result.get('status'):
            raise LoginError(result.get('msg2') or result.get('mes') or '登录失败')
        cookies = ''
        for k, v in self.client.cookies.get_dict().items():
            cookies += f'{k}={v}; '
        return cookies

    def get_schools(self):
        api = 'https://i.chaoxing.com/base/cacheUserOrg'
        resp = self.get(api)
        resp.raise_for_status()
        try:
            payload = resp.json()
        except ValueError as error:
            raise SessionExpiredError('登录状态已失效或学校列表接口返回了非 JSON 数据，请重新登录') from error
        if not isinstance(payload.get('site'), list):
            raise SessionExpiredError('登录状态已失效，无法获取学校列表，请重新登录后重试')
        result = []
        for each in payload['site']:
            if not isinstance(each, dict) or not each.get('fid') or not each.get('schoolname'):
                continue
            result.append((each['fid'], each['schoolname']))
        return result

    def list_unique_courses(self) -> list[tuple[str, str]]:
        seen: set[str] = set()
        courses: list[tuple[str, str]] = []
        for school_id, _school_name in self.get_schools():
            for course_id, course_name in self.get_courses(school_id):
                cid = str(course_id)
                if cid in seen:
                    continue
                seen.add(cid)
                self._course_names[cid] = course_name
                courses.append((cid, course_name))
        return courses

    def save_session(self, path=DEFAULT_SESSION_FILE):
        cookies = self.client.cookies.get_dict()
        if not cookies:
            return
        session_path = Path(path)
        session_path.parent.mkdir(parents=True, exist_ok=True)
        session_path.write_text(dumps(cookies, indent=2, ensure_ascii=False), encoding='utf8')
        try:
            os.chmod(session_path, 0o600)
        except OSError:
            pass

    def load_session(self, path=DEFAULT_SESSION_FILE) -> bool:
        session_path = Path(path)
        if not session_path.is_file():
            return False
        try:
            data = loads(session_path.read_text(encoding='utf8'))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict) or not data:
            return False
        cookies_dict = {str(k): str(v) for k, v in data.items() if k}
        if not cookies_dict:
            return False
        self.client.cookies = cookiejar_from_dict(cookies_dict, self.client.cookies, True)
        self.default_headers['Cookie'] = '; '.join(f'{k}={v}' for k, v in cookies_dict.items())
        return True

    @staticmethod
    def _safe_filename(value: str) -> str:
        return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', value).strip() or 'unknown_course'

    def _write_exports(self, report: CrawlReport, output_dir, formats):
        regular = bool(report.source_counts)
        supported_formats = set(SUPPORTED_FORMATS)
        formats = {item.lower() for item in formats}
        unsupported = formats - supported_formats
        if unsupported:
            raise ExportError(f'不支持的导出格式：{", ".join(sorted(unsupported))}')
        if not formats:
            raise ExportError('至少需要一种导出格式')

        directory = Path(output_dir)
        directory.mkdir(parents=True, exist_ok=True)
        name = self._safe_filename(report.course_name)[:80]
        prefix = f'{name}({self._safe_filename(report.course_id)})'
        timestamp = datetime.datetime.now().strftime('%Y-%m-%d_%H-%M')
        records = [
            {
                'number': question.number,
                'question': question.stem,
                'options': question.options,
                'answer': question.answer,
                'status': question.status,
            }
            for question in report.questions
        ]
        if regular:
            for record, question in zip(records, report.questions):
                record.update(category=question.category, question_type=question.question_type,
                              my_answer=question.my_answer, explanation=question.explanation)

        if 'docx' in formats:
            try:
                from word_export import build_docx
            except ImportError as error:
                raise ExportError('导出 Word 需要安装依赖，请执行 python -m pip install -r requirements.txt') from error
            document, report.word_count = build_docx(report)
            if document:
                for suffix in (f'{prefix}-{timestamp}.docx', f'{prefix}-latest.docx'):
                    path = directory / suffix
                    path.write_bytes(document)
                    report.output_files.append(path)
            else:
                report.diagnostics.append('没有可写入 Word 的带答案题目，本次未生成 Word 文件')

        if 'qbank' in formats:
            payload, skipped = build_qbank_payload(report.questions)
            if skipped:
                report.diagnostics.append(f'Qbank 导出已跳过 {skipped} 道缺少有效答案或无法映射题型的题目')
            if regular and not payload['questions']:
                report.diagnostics.append('没有可写入 Qbank 的题目，可用 --format json 查看原始记录')
            else:
                for suffix in (f'{prefix}-{timestamp}.qbank.json', f'{prefix}-latest.qbank.json'):
                    path = directory / suffix
                    path.write_text(dumps(payload, indent=2, ensure_ascii=False), encoding='utf8')
                    report.output_files.append(path)

        if 'json' in formats:
            for suffix in (f'{prefix}-{timestamp}.json', f'{prefix}-latest.json'):
                path = directory / suffix
                path.write_text(dumps(records, indent=4, ensure_ascii=False), encoding='utf8')
                report.output_files.append(path)

        if 'txt' in formats:
            text = ''
            for question in report.questions:
                if regular:
                    lines = [question.category, f'{question.number}. {question.stem}']
                    lines.extend(f'{key}. {value}' for key, value in question.options.items())
                    lines.extend([f'参考答案：{question.answer}', f'我的答案：{question.my_answer}',
                                  f'解析：{question.explanation}', f'解析状态：{question.status}'])
                    text += '\n'.join(lines) + '\n\n'
                    continue
                if question.options:
                    stem = '\n'.join(
                        [question.stem.strip()]
                        + [f'{key}: {value}' for key, value in sorted(question.options.items())]
                    )
                else:
                    stem = re.sub(r'([a-zA-Z])\.', r'\n\1: ', question.stem)
                    stem = re.sub(r'[0-9]*、', '', stem)
                answer = question.answer.replace('正确答案：', '正确答案: ').replace('我的答案：', '')
                if answer and '正确答案' not in answer:
                    answer = f'正确答案: {answer}'
                if question.status != 'parsed':
                    answer = f'[解析状态: {question.status}] {answer}'.strip()
                text += f'{stem}\n{answer}\n\n'
            for suffix in (f'{prefix}-{timestamp}.txt', f'{prefix}-latest.txt'):
                path = directory / suffix
                path.write_text(text, encoding='utf8')
                report.output_files.append(path)

        if 'xlsx' in formats:
            try:
                from openpyxl import Workbook
            except ImportError as error:
                raise ExportError('导出 XLSX 需要安装 openpyxl，请执行 pip install -r requirements.txt') from error
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = '题库'
            options = list('ABCDEF')
            extra = []
            if regular:
                options = sorted(set(options).union(*(q.options for q in report.questions)))
                extra = ['来源', '题型', '我的答案', '解析']
            sheet.append(['题号', '题目', *options, '答案', '解析状态', *extra])
            for row in records:
                values = [row['number'], row['question'], *(row['options'].get(option) for option in options),
                          row['answer'], row['status']]
                if regular:
                    values.extend([row['category'], row['question_type'], row['my_answer'], row['explanation']])
                sheet.append(values)
            if regular:
                for cells in sheet.iter_rows(min_row=2):
                    for cell in cells:
                        if cell.data_type == 'f':
                            cell.data_type = 's'
            widths = {'题号': 8, '题目': 45, '答案': 35, '解析状态': 18, '来源': 35, '解析': 45}
            for cell in sheet[1]:
                sheet.column_dimensions[cell.column_letter].width = widths.get(cell.value, 25)
            for suffix in (f'{prefix}-{timestamp}.xlsx', f'{prefix}-latest.xlsx'):
                path = directory / suffix
                workbook.save(path)
                report.output_files.append(path)

    def crawl_course(self, course_id, class_id=None, cpi=None, output_dir='out', formats=DEFAULT_FORMATS, course_name=None):
        cid = str(course_id)
        resolved_name = course_name or self._course_names.get(cid) or 'unknown_course'
        if resolved_name == 'unknown_course' and not (class_id and cpi):
            for school_id, _school_name in self.get_schools():
                for _course_id, _course_name in self.get_courses(school_id):
                    self._course_names[str(_course_id)] = _course_name
                    if str(_course_id) == cid:
                        resolved_name = _course_name

        class_id, cpi = self.resolve_course_parameters(course_id, class_id, cpi)

        _dir_ids = self.get_test_ids(course_id, class_id, cpi, )

        questions = []
        diagnostics = []
        for _dir_id in _dir_ids:
            _exam_id = self.get_exam_id(course_id, class_id, cpi, _dir_id)
            logger.info("course_id: [{}], class_id: [{}], test_id: [{}]", course_id, class_id, _exam_id)
            _answer_url = self.get_answer_url(course_id, class_id, cpi, _exam_id)
            parsed = self.get_question_report(_answer_url)
            diagnostics.extend(parsed.diagnostics)
            category = self._exam_categories.get(_exam_id) or self._dir_categories.get(str(_dir_id), '')
            for question in parsed.questions:
                questions.append(Question(
                    len(questions) + 1,
                    question.stem,
                    question.answer,
                    question.status,
                    question.options,
                    question_type=question.question_type,
                    category=question.category or category,
                    explanation=question.explanation,
                ))
            logger.info('共 {} 个题目，其中 {} 个待人工检查', len(questions), sum(not item.answer for item in questions))

        if not _dir_ids:
            diagnostics.append('课程未返回任何自测目录；该课程可能未开通自测或页面结构已变更')
        report = CrawlReport(cid, resolved_name, questions, diagnostics)
        if report.incomplete_questions:
            report.diagnostics.append(f'有 {report.incomplete_questions} 题缺少答案节点，请检查页面结构或题型支持情况')
        self._write_exports(report, output_dir, formats)
        return report

    @staticmethod
    def parse_exam_url(exam_url: str) -> tuple[str, dict[str, str]]:
        """Split a browser self-test answer page link into (endpoint, query parameters)."""
        parts = urlsplit((exam_url or '').strip())
        host = (parts.hostname or '').lower()
        if parts.scheme not in ('http', 'https') or parts.username or parts.password \
                or not (host == 'chaoxing.com' or host.endswith('.chaoxing.com')) \
                or not parts.path.endswith('/reVersionTestStartNew'):
            raise ExportError(
                '链接不是新版自测作答页；请在浏览器进入自测并打开任意一题后，'
                '复制地址栏中包含 reVersionTestStartNew 的完整链接'
            )
        params = dict(parse_qsl(parts.query, keep_blank_values=True))
        missing = [key for key in EXAM_URL_REQUIRED_PARAMS if not params.get(key)]
        if missing:
            raise ExportError(f'自测作答页链接缺少参数：{", ".join(missing)}；请复制完整的地址栏链接')
        return urlunsplit(('https', parts.netloc, parts.path, '', '')), params

    def crawl_exam_url(self, exam_url, output_dir='out', formats=DEFAULT_FORMATS, course_name=None):
        """Export a new-style course self-test (刷题自测) from a browser answer page link.

        Only GET requests are made: nothing is answered or submitted. The page
        reveals a question's correct answer only after it was answered in the
        browser, so unanswered questions are reported as ``missing_answer``.
        """
        endpoint, params = self.parse_exam_url(exam_url)
        parser = ExamPageParser()

        def fetch(start: int) -> str:
            resp = self.get(endpoint, params={**params, 'start': str(start)})
            resp.raise_for_status()
            return resp.text

        first_page = fetch(0)
        first_html = HTML(first_page)
        if not first_html.xpath(ExamPageParser.QUESTION_XPATH):
            page_text = re.sub(r'\s+', ' ', ''.join(first_html.xpath('//body//text()[not(ancestor::script)]'))).strip()
            detail = f'（页面提示：{page_text[:60]}）' if page_text else ''
            raise SessionExpiredError(
                f'无法打开自测作答页{detail}。链接可能已失效或登录状态与浏览器账号不一致：'
                '请在浏览器重新进入该自测，复制新的地址栏链接后重试'
            )

        title = parser.exam_title(first_html)
        total = parser.question_count(first_html, first_page)
        if total <= 0:
            raise CourseUnavailableError('无法从作答页识别题量；页面结构可能已变更')
        cid = str(params['courseId'])
        resolved_name = course_name or self._course_names.get(cid) or title or 'unknown_course'
        if course_name and title and title not in course_name:
            resolved_name = f'{course_name}-{title}'

        questions: list[Question] = []
        diagnostics: list[str] = []
        unanswered = 0
        for start in range(total):
            if start:
                if self.page_delay:
                    time.sleep(self.page_delay)
                try:
                    page = fetch(start)
                except requests.RequestException as error:
                    diagnostics.append(f'第 {start + 1} 题页面请求失败：{error}')
                    questions.append(Question(len(questions) + 1, '', '', 'unreadable_page', category=title))
                    continue
            else:
                page = first_page
            parsed = parser.parse(page, category=title)
            if not parsed.questions:
                diagnostics.append(f'第 {start + 1} 题页面无法解析')
                questions.append(Question(len(questions) + 1, '', '', 'unreadable_page', category=title))
                continue
            for message in parsed.diagnostics:
                if '尚未作答' in message:
                    unanswered += 1
                else:
                    diagnostics.append(message)
            for question in parsed.questions:
                question.number = len(questions) + 1
                questions.append(question)
            logger.info('已读取第 {}/{} 题', start + 1, total)

        if unanswered:
            diagnostics.append(
                f'有 {unanswered} 道题尚未在浏览器中作答，页面不显示正确答案；'
                '请在刷题自测中答完这些题后重新导出'
            )
        report = CrawlReport(cid, resolved_name, questions, diagnostics)
        self._write_exports(report, output_dir, formats)
        return report


class RegularXXT(XXT):
    def __init__(self):
        super().__init__()
        self.catalog = RegularCourses(self)

    def list_unique_courses(self):
        return self.catalog.list_courses()

    def crawl_course(self, course_id, class_id=None, cpi=None, output_dir='out',
                     formats=DEFAULT_FORMATS, course_name=None):
        course = self.catalog.resolve(str(course_id))
        reviews = CourseReviews(self, course)
        questions = reviews.collect()
        report = CrawlReport(course.key, course.label, questions, reviews.diagnostics, source_counts=reviews.counts)
        if not questions:
            report.diagnostics.append('未找到可导出的回顾题目，本次未生成文件')
            for other in self.catalog.courses.values():
                if other.name == course.name and other.key != course.key:
                    report.diagnostics.append(f'另有同名课程 {other.label}，请核对班级，可输入 {other.key}')
            return report
        self._write_exports(report, output_dir, formats)
        return report


def build_argument_parser():
    parser = argparse.ArgumentParser(
        description='导出学习通自测题库，或用 --regular 导出普通课程的回顾题目。'
    )
    parser.add_argument('--regular', action='store_true', help='普通课程模式，读取章节测验、已完成作业和已结束考试')
    parser.add_argument('--course-id', help='课程 ID，普通课程支持 课程ID:班级ID，省略时进入选课菜单')
    parser.add_argument('--class-id', help='页面无法自动解析时使用的 classId，必须与 --cpi 同时提供')
    parser.add_argument('--cpi', help='页面无法自动解析时使用的 cpi，必须与 --class-id 同时提供')
    parser.add_argument('--exam-url', help='新版课程自测（刷题自测）作答页的浏览器地址栏链接；只读取已作答题目的正确答案')
    parser.add_argument('--course-name', help='配合 --exam-url 使用的课程名称，用于输出文件名')
    parser.add_argument('--format', dest='formats', nargs='+', choices=SUPPORTED_FORMATS,
                        default=DEFAULT_FORMATS, help='默认导出带正确答案的 Word 题库（docx）')
    parser.add_argument('--output-dir', default='out', help='导出目录，默认 out')
    parser.add_argument('--list-courses', action='store_true', help='登录后仅列出当前模式的课程')
    parser.add_argument('--username', help='登录手机号；省略时优先复用本地登录态或交互输入')
    parser.add_argument('-i', '--interactive', action='store_true', help='登录后进入交互式选课菜单，可连续导出多门课程')
    parser.add_argument('--relogin', action='store_true', help='忽略本地缓存的登录状态，强制重新登录')
    parser.add_argument('--no-session', action='store_true', help='不读取也不保存本地登录状态')
    parser.add_argument('--session-file', default=DEFAULT_SESSION_FILE, help=f'本地登录态缓存路径，默认 {DEFAULT_SESSION_FILE}')
    return parser


def _print_courses(client):
    print('以下仅为当前账号可访问、可用于本工具的“自测”课程；普通课程不在此列表不代表登录失败。')
    found = 0
    for school_id, school_name in client.get_schools():
        courses = client.get_courses(school_id)
        if not courses:
            continue
        print(f'{GREEN}{school_name} (school_id: {BLUE}{school_id}{GREEN}){RESET}')
        for course_id, course_name in courses:
            found += 1
            print(f'    {GREEN}{course_name} (course_id: {BLUE}{course_id}{GREEN}){RESET}')
    if not found:
        print('未找到可访问的自测课程。请确认课程已开通自测，或稍后重试。')


def _print_numbered_courses(courses: list[tuple[str, str]], regular=False):
    if regular:
        print('普通课程（课程ID:班级ID），可导出的题目取决于各课程开放的回顾内容。')
    else:
        print('当前为自测课程列表，导出普通课程请使用 --regular。')
    if not courses:
        print('未找到可访问的课程。')
        return
    for index, (course_id, course_name) in enumerate(courses, start=1):
        print(f'  [{BLUE}{index}{RESET}] {GREEN}{course_name}{RESET} (course_id: {BLUE}{course_id}{RESET})')


def parse_course_selection(selection: str, courses: list[tuple[str, str]]) -> list[tuple[str, str]]:
    text = re.sub(r'\s*[:：]\s*', ':', selection.strip())
    if not text:
        raise ValueError('请输入课程序号或课程 ID')
    if text.lower() in ('a', 'all'):
        if not courses:
            raise ValueError('当前没有可选的课程')
        return list(courses)

    by_id = {cid: cname for cid, cname in courses}
    selected: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(course_pair: tuple[str, str]):
        if course_pair[0] not in seen:
            seen.add(course_pair[0])
            selected.append(course_pair)

    for token in re.split(r'[,，\s]+', text):
        if not token:
            continue
        if re.fullmatch(r'\d+-\d+', token):
            start, end = (int(part) for part in token.split('-', 1))
            if start < 1 or end < 1 or start > end or end > len(courses):
                raise ValueError(f'序号范围无效：{token}')
            for idx in range(start, end + 1):
                _add(courses[idx - 1])
        elif token.isdigit():
            idx = int(token)
            if 1 <= idx <= len(courses):
                _add(courses[idx - 1])
            elif token in by_id:
                _add((token, by_id[token]))
            elif len(token) >= 5:
                _add((token, 'unknown_course'))
            else:
                raise ValueError(f'未找到序号或课程 ID：{token}')
        elif token in by_id:
            _add((token, by_id[token]))
        else:
            raise ValueError(f'无法识别的选择：{token}')

    if not selected:
        raise ValueError('未选择任何有效课程')
    return selected


def _print_crawl_report(report: CrawlReport):
    if report.source_counts:
        print('，'.join(f'{name} {count} 题' for name, count in report.source_counts.items()))
    if report.word_count is not None:
        print(f'共读取 {report.total_questions} 题，Word 收录 {report.word_count} 道带答案的题。')
    elif report.total_questions:
        print(f'导出完成：共 {report.total_questions} 题，完整解析 {report.complete_questions} 题，'
              f'待人工检查 {report.incomplete_questions} 题。')
    for diagnostic in report.diagnostics:
        print(f'{RED}提示：{diagnostic}{RESET}')
    for path in report.output_files:
        print(f'输出文件：{path.resolve()}')


def _authenticate(client: XXT, args, input_fn=None, getpass_fn=None):
    input_fn = input_fn or input
    getpass_fn = getpass_fn or getpass.getpass
    use_session = not getattr(args, 'no_session', False)
    should_try_cached = use_session and not getattr(args, 'relogin', False) and not args.username
    session_file = getattr(args, 'session_file', DEFAULT_SESSION_FILE)

    if should_try_cached and client.load_session(session_file):
        if args.class_id and args.cpi:
            return None
        try:
            courses = client.list_unique_courses()
            print('已复用本地登录状态（如需切换账号请使用 --relogin）。')
            return courses
        except (SessionExpiredError, requests.RequestException):
            print('本地登录状态已失效，请重新登录。')
            client.client.cookies.clear()
            client.default_headers.pop('Cookie', None)

    username = args.username or input_fn('输入手机号: ')
    password = getpass_fn('输入密码: ')
    client.login(username, password)
    if use_session:
        client.save_session(session_file)
    return None


def run_interactive_session(
    client: XXT,
    formats,
    output_dir: str,
    input_fn=input,
    initial_courses: list[tuple[str, str]] | None = None,
) -> int:
    current_formats = list(formats)
    current_output_dir = str(output_dir)
    courses = initial_courses if initial_courses is not None else client.list_unique_courses()
    _print_numbered_courses(courses, isinstance(client, RegularXXT))

    while True:
        print(f'\n当前格式: {", ".join(current_formats)} | 输出目录: {current_output_dir}')
        try:
            choice = input_fn(
                '请输入课程序号(支持 1,3 或 1-3 或直接输入 course_id)，'
                '[a]全部 [u]新版自测链接 [f]改格式 [o]改目录 [l]刷新列表 [q]退出: '
            ).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

        if not choice:
            continue
        lowered = choice.lower()
        if lowered in ('q', 'quit', 'exit'):
            return 0
        if lowered == 'l':
            try:
                courses = client.list_unique_courses()
                _print_numbered_courses(courses, isinstance(client, RegularXXT))
            except (XXTError, requests.RequestException) as error:
                print(f'{RED}刷新课程列表失败：{error}{RESET}')
            continue
        if lowered == 'f':
            try:
                raw_formats = input_fn(
                    f'请输入导出格式 (可选 {", ".join(SUPPORTED_FORMATS)}，空格或逗号分隔): '
                ).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            parsed_formats: list[str] = []
            for token in re.split(r'[,，\s]+', raw_formats):
                fmt = token.strip().lower()
                if fmt and fmt not in parsed_formats:
                    parsed_formats.append(fmt)
            invalid = [fmt for fmt in parsed_formats if fmt not in SUPPORTED_FORMATS]
            if not parsed_formats or invalid:
                print(f'{RED}无效格式，可选值：{", ".join(SUPPORTED_FORMATS)}{RESET}')
            else:
                current_formats = parsed_formats
                print(f'{GREEN}导出格式已更新为：{", ".join(current_formats)}{RESET}')
            continue
        if lowered == 'o':
            try:
                raw_dir = input_fn('请输入输出目录: ').strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if raw_dir:
                current_output_dir = raw_dir
                print(f'{GREEN}输出目录已更新为：{current_output_dir}{RESET}')
            continue
        if lowered == 'u':
            try:
                exam_url = input_fn(
                    '请粘贴新版自测作答页链接（浏览器进入刷题自测并答完题后，复制地址栏）: '
                ).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if not exam_url:
                continue
            print('\n正在导出新版自测 ...')
            try:
                report = client.crawl_exam_url(
                    exam_url,
                    output_dir=current_output_dir,
                    formats=tuple(current_formats),
                )
            except XXTError as error:
                print(f'{RED}操作失败：{error}{RESET}')
                continue
            except requests.RequestException as error:
                print(f'{RED}网络请求失败：{error}{RESET}')
                continue
            _print_crawl_report(report)
            continue

        try:
            selected = parse_course_selection(choice, courses)
        except ValueError as error:
            print(f'{RED}{error}{RESET}')
            continue

        for course_id, course_name in selected:
            print(f'\n正在导出：{course_name} ({course_id}) ...')
            try:
                report = client.crawl_course(
                    course_id,
                    output_dir=current_output_dir,
                    formats=tuple(current_formats),
                    course_name=course_name,
                )
            except XXTError as error:
                print(f'{RED}操作失败：{error}{RESET}')
                continue
            except requests.RequestException as error:
                print(f'{RED}网络请求失败：{error}{RESET}')
                continue
            _print_crawl_report(report)


def main(argv=None):
    args = build_argument_parser().parse_args(argv)
    if bool(args.class_id) != bool(args.cpi):
        build_argument_parser().error('--class-id 和 --cpi 必须同时提供')

    if args.regular and args.class_id:
        build_argument_parser().error('普通课程请用 --course-id 课程ID:班级ID 选班，--class-id 和 --cpi 仅用于自测')
    if args.regular and args.exam_url:
        build_argument_parser().error('--regular 与 --exam-url 不能同时使用')
    client = RegularXXT() if args.regular else XXT()
    try:
        cached_courses = _authenticate(client, args)
        if args.list_courses:
            if args.regular:
                courses = cached_courses if cached_courses is not None else client.list_unique_courses()
                _print_numbered_courses(courses, regular=True)
            else:
                _print_courses(client)
            return 0
        if args.exam_url:
            report = client.crawl_exam_url(
                args.exam_url,
                output_dir=args.output_dir,
                formats=args.formats,
                course_name=args.course_name,
            )
        elif args.interactive or not args.course_id:
            return run_interactive_session(
                client,
                formats=args.formats,
                output_dir=args.output_dir,
                initial_courses=cached_courses,
            )
        else:
            report = client.crawl_course(
                args.course_id,
                class_id=args.class_id,
                cpi=args.cpi,
                output_dir=args.output_dir,
                formats=args.formats,
            )
    except XXTError as error:
        print(f'{RED}操作失败：{error}{RESET}')
        return 1
    except requests.RequestException as error:
        print(f'{RED}网络请求失败：{error}{RESET}')
        return 1

    _print_crawl_report(report)
    if report.word_count is not None and set(args.formats) == {'docx'}:
        return 0 if report.word_count and report.word_count == report.total_questions else 2
    return 2 if report.incomplete_questions or (args.regular and not report.output_files) else 0


if __name__ == '__main__':
    raise SystemExit(main())

    
