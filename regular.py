"""Student course discovery and read-only review pages."""

import json
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from lxml import html
from lxml.etree import ParserError

from models import CourseUnavailableError, Question, SessionExpiredError, infer_heading_type

MOOC = 'https://mooc1.chaoxing.com'
COURSES = 'https://mooc2-ans.chaoxing.com/mooc2-ans'
STATS = 'https://stat2-ans.chaoxing.com'
COURSE_LIST = COURSES + '/visit/courses/list'
COURSE_LINK = MOOC + '/visit/stucoursemiddle'
COURSE_PAGE = COURSES + '/mycourse/stu'
WORK_LIST = MOOC + '/mooc2/work/list'
WORK_TASK = MOOC + '/mooc-ans/mooc2/work/task'
WORK_VIEW = MOOC + '/mooc-ans/mooc2/work/view'
EXAM_LIST = MOOC + '/exam-ans/mooc2/exam/exam-list'
EXAM_LOOK = MOOC + '/exam-ans/exam/test/look'
EXAM_TRANSFER = MOOC + '/exam-ans/mycourse/transfer'
EXAM_VIEW = MOOC + '/exam-ans/exam/test/reVersionPaperMarkContentNew'
NODE_PAGE = MOOC + '/phone/nodedetailcontroller/wxvisitnodedetail'
CARD = MOOC + '/mooc-ans/phone/wxcard'
QUIZ_LINK = MOOC + '/mooc-ans/android/mworkspecial'
QUIZ_TASK = MOOC + '/mooc-ans/work/phone/work'
QUIZ_VIEW = MOOC + '/mooc-ans/work/phone/selectWorkQuestionYiPiYue'


def _request(client, url, *route, params=None):
    # The session can include an explicit Cookie header. Check every hop before sending it.
    for endpoint in route:
        parts = urlsplit(url)
        if parts.hostname == 'passport2.chaoxing.com':
            raise SessionExpiredError('登录状态已失效，请重新登录')
        if parts._replace(query='', fragment='').geturl() != endpoint:
            raise CourseUnavailableError('页面未提供可用的回顾入口')
        try:
            response = client.get(url, params=params, allow_redirects=False)
            if response.status_code == 401:
                raise SessionExpiredError('登录状态已失效，请重新登录')
            response.raise_for_status()
        except requests.RequestException as error:
            raise CourseUnavailableError(f'请求失败（{type(error).__name__}）') from error
        if not response.is_redirect:
            if endpoint != route[-1]:
                raise CourseUnavailableError('未进入回顾页面')
            return response
        url = urljoin(url, response.headers['Location'])
        params = None
    raise CourseUnavailableError('页面跳转到了非回顾入口')


def _page(client, endpoint, *redirects, link=None, params=None):
    response = _request(client, link or endpoint, endpoint, *redirects, params=params)
    try:
        page = html.document_fromstring(response.content.decode('utf-8', errors='replace'))
    except ParserError as error:
        raise CourseUnavailableError('返回了空页面') from error
    if page.xpath('//input[@type="password"]'):
        raise SessionExpiredError('登录状态已失效，请重新登录')
    return page


def _nodes(root, name, tag='*'):
    return root.xpath(f'.//{tag}[contains(concat(" ", normalize-space(@class), " "), " {name} ")]')


def _text(node):
    return ' '.join(node.text_content().split())


def _content(root, name):
    return ' '.join(_text(node) for node in _nodes(root, name)).strip()


def _inputs(root):
    return {node.get('id'): node.get('value', '') for node in root.xpath('//input[@id]')}


def _remove_hidden(page):
    for node in page.xpath('//*'):
        style = re.sub(r'\s+', '', node.get('style', '').lower())
        if (node.tag in ('script', 'style', 'template') or 'hidden' in node.attrib
                or 'element-invisible-hidden' in node.classes or 'hidden' in node.classes
                or 'display:none' in style or 'visibility:hidden' in style):
            if node.getparent() is not None:
                node.drop_tree()


def _chapter_answers(block):
    answer = _content(block, 'rightAnswerContent')
    personal = _content(block, 'stuAnswerContent')
    for box in _nodes(block, 'answer'):
        for label in box.xpath('./em') or [box]:
            text = _text(label)
            if re.match(r'^(正确|参考)答案\s*[：:]', text):
                answer = text
            elif re.match(r'^我的答案\s*[：:]', text):
                personal = text
    for label in _nodes(block, 'myAnswer'):
        text = _text(label)
        if text in ('我的答案：', '我的答案:'):
            personal = _content(label.getparent().getparent(), 'answerDetail')
        elif text.startswith('我的答案'):
            personal = text
    return answer, personal


def _prepare_content(block):
    """Preserve formulas in text and remember the image order within each field."""
    for node in block.xpath('.//sup | .//sub'):
        glyphs = '⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾' if node.tag == 'sup' else '₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎'
        text = _text(node).replace('−', '-')
        if re.fullmatch(r'[0-9+=()-]+', text):
            node.text = text.translate(str.maketrans('0123456789+-=()', glyphs))
            for child in list(node):
                node.remove(child)
    images = {}
    fields = {'qtContent': 'stem', 'Py-m1-title': 'stem', 'qtAnalysis': 'explanation',
              'rightAnswerContent': 'answer'}
    for image in block.xpath('.//img[not(@aria-hidden="true")]'):
        key = None
        for parent in image.iterancestors():
            if parent is block:
                break
            if parent.tag == 'li':
                match = re.match(r'^([A-Z])\s*[.．、:：]', _text(parent))
                if match:
                    key = match[1]
                    break
            key = next((fields[name] for name in parent.classes if name in fields), None)
            if key:
                break
        if key:
            images.setdefault(key, []).append(image.get('src', ''))
        image.tail = '[图片]' + (image.tail or '')
        image.drop_tree()
    return images


def parse_review(page, category: str) -> list[Question]:
    """Keep the published answer and the student's own response distinct."""
    _remove_hidden(page)
    for br in page.xpath('//br'):
        br.tail = ' ' + (br.tail or '')
    questions = []
    blocks = page.xpath('//*[contains(concat(" ", normalize-space(@class), " "), " questionLi ") '
                        'or contains(concat(" ", normalize-space(@class), " "), " Py-mian1 ")]')
    for block in blocks:
        images = _prepare_content(block)
        titles = _nodes(block, 'Py-m1-title')
        if titles:
            stem = _content(titles[0], 'workTextWrap')
            heading = _content(titles[0], 'quesType')
            answer, personal = _chapter_answers(block)
        else:
            stem = _content(block, 'qtContent')
            heading = _content(block, 'colorShallow')
            answer = _content(block, 'rightAnswerContent')
            personal = _content(block, 'stuAnswerContent')
        if not stem and not titles and not _nodes(block, 'mark_name'):
            continue

        options = {}
        for group in _nodes(block, 'mark_letter') or _nodes(block, 'answerList'):
            for li in group.xpath('./li'):
                match = re.match(r'^([A-Z])\s*[.．、:：]\s*(.*)$', _text(li))
                if match:
                    options[match[1]] = match[2]
        answer = re.sub(r'^(正确|参考)答案\s*[：:]\s*', '', answer)
        personal = re.sub(r'^我的答案\s*[：:]\s*', '', personal)
        if answer in ('暂无', '暂无答案', '未公布', '未公开', '--', '略'):
            answer = ''
        qtype = infer_heading_type(heading)
        status = 'parsed' if answer else 'missing_answer'
        if not stem or any(not value for value in options.values()):
            status = 'incomplete_content'
        elif qtype in ('single', 'multiple') or (not qtype and options):
            if not 2 <= len(options) <= 8 or not set(options).issubset('ABCDEFGH'):
                status = 'incomplete_content'
            elif answer:
                letters = re.sub(r'[,，、;\s]', '', answer.upper())
                if not letters or not set(letters).issubset(options) or (qtype == 'single' and len(letters) != 1):
                    status = 'invalid_answer'
        if status == 'parsed' and any('[图片]' in s for s in (stem, answer, *options.values())):
            status = 'incomplete_content'
        questions.append(Question(
            len(questions) + 1, stem, answer, status, options, qtype, category,
            _content(block, 'qtAnalysis'), personal, images,
        ))
    return questions


@dataclass
class Course:
    name: str
    link: str
    course_id: str
    class_id: str
    cpi: str
    class_name: str = ''

    @property
    def label(self):
        return f'{self.name}（{self.class_name}）' if self.class_name else self.name

    @property
    def key(self):
        return f'{self.course_id}:{self.class_id}'


class RegularCourses:
    def __init__(self, client):
        self.client = client
        self.courses = {}

    def list_courses(self):
        page = _page(self.client, COURSE_LIST)
        courses = {}
        for row in _nodes(page, 'learnCourse', 'li'):
            links = row.xpath('.//a[contains(@href,"stucoursemiddle")]/@href')
            if not links:
                continue
            link = urljoin(COURSE_LIST, links[0])
            query = parse_qs(urlsplit(link).query)
            if not all(query.get(k) for k in ('courseid', 'clazzid', 'cpi')):
                continue
            names = _nodes(row, 'course-name')
            name = (names[0].get('title') or _text(names[0])) if names else ''
            class_name = re.sub(r'^班级\s*[：:]\s*', '', _content(row, 'overHidden1'))
            course = Course(name or '普通课程', link, query['courseid'][0], query['clazzid'][0],
                            query['cpi'][0], class_name)
            courses[course.key] = course
        self.courses = courses
        return [(course.key, course.label) for course in courses.values()]

    def resolve(self, key):
        key = re.sub(r'\s*[:：]\s*', ':', key.strip())
        if not self.courses:
            self.list_courses()
        matches = [c for c in self.courses.values() if key in (c.key, c.course_id)]
        if len(matches) > 1:
            choices = '、'.join(f'{c.label} {c.key}' for c in matches)
            raise CourseUnavailableError(f'该课程有多个班级，请指定完整课程码，可选 {choices}')
        if not matches:
            raise CourseUnavailableError('请从 --regular --list-courses 中选择当前账号的普通课程')
        return matches[0]


class CourseReviews:
    def __init__(self, client, course):
        self.client = client
        self.course = course
        self.params = dict(courseid=course.course_id, clazzid=course.class_id, cpi=course.cpi, ut='s')
        self.pc_params = dict(courseId=course.course_id, classId=course.class_id, cpi=course.cpi)
        page = _page(client, COURSE_LINK, COURSE_PAGE, link=course.link)
        self.inputs = _inputs(page)
        self.menus = {a.get('title'): urljoin(COURSES + '/', a.get('data-url'))
                      for a in page.xpath('//a[@title][@data-url]')}
        self.diagnostics = []
        self.counts = {}

    def collect(self):
        questions = []
        sources = [('章节测验', self.quizzes, self.quiz_page),
                   ('作业', self.homework, self.homework_page),
                   ('考试', self.exams, self.exam_page)]
        for source, entries, review in sources:
            start = len(questions)
            try:
                for title, entry in entries():
                    category = f'{source} / {title}'
                    try:
                        items = parse_review(review(entry), category)
                        if not items:
                            self.diagnostics.append(f'{category} 未找到可查看的题目')
                        for item in items:
                            item.number = len(questions) + 1
                            questions.append(item)
                    except (CourseUnavailableError, ValueError, KeyError, TypeError) as error:
                        reason = str(error) if isinstance(error, CourseUnavailableError) else '页面格式异常'
                        self.diagnostics.append(f'{category} 已跳过，{reason}')
            except (CourseUnavailableError, ValueError, KeyError, TypeError) as error:
                reason = str(error) if isinstance(error, CourseUnavailableError) else '列表格式异常'
                self.diagnostics.append(f'{source} 读取失败，{reason}')
            self.counts[source] = len(questions) - start
        return questions

    def history(self, index, data_path, chapter=False):
        if '学习记录' not in self.menus:
            raise CourseUnavailableError('课程未提供学习记录入口')
        page = _page(self.client, STATS + index, params=self.params)
        params = dict(self.params, pEnc=_inputs(page)['pEnc'], pageSize=16, page=1)
        if chapter:
            params['status'] = 0
        endpoint = STATS + '/stat2' + data_path
        while True:
            result = _request(self.client, endpoint, endpoint, params=params.copy()).json()
            if chapter:
                rows = result['data']['results']
                total = result['data']['pageInfo']['totalPage']
            else:
                rows = result['data']
                total = result['totalPage']
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise CourseUnavailableError('学习记录格式异常')
            if not rows:
                break
            yield from rows
            if params['page'] >= int(total):
                break
            params['page'] += 1

    def completed(self, menu, endpoint, params):
        if menu not in self.menus:
            raise CourseUnavailableError('课程未提供该入口')
        link = self.menus[menu]
        seen = set()
        while link and link not in seen:
            seen.add(link)
            query = parse_qs(urlsplit(link).query)
            remaining = {key: value for key, value in params.items() if key not in query}
            page = _page(self.client, endpoint, link=link, params=remaining)
            _remove_hidden(page)
            for group in _nodes(page, 'bottomList'):
                for row in group.xpath('.//li'):
                    if _content(row, 'status') == '已完成':
                        yield _content(row, 'overHidden2'), row
            next_links = page.xpath('//*[@id="page"]//a[@rel="next" or normalize-space(.)="下一页"]/@href')
            if not next_links:
                break
            link = urljoin(endpoint, next_links[0])

    def homework(self):
        params = dict(self.pc_params, enc=self.inputs.get('workEnc'))
        seen = set()
        for title, row in self.completed('作业', WORK_LIST, params):
            link = urljoin(WORK_LIST, row.get('data', ''))
            answer_id = parse_qs(urlsplit(link).query).get('answerId', [''])[0]
            if answer_id.isdigit() and int(answer_id) > 0 and answer_id not in seen:
                seen.add(answer_id)
                yield title, link

    def homework_page(self, link):
        return _page(self.client, WORK_TASK, WORK_VIEW, link=link)

    def exams(self):
        params = dict(self.params, enc=self.inputs.get('examEnc'), stuenc=self.inputs.get('enc'))
        for key in ('openc', 't', 'userId', 'enc2'):
            params[key] = self.inputs.get(key)
        completed = {}
        for title, row in self.completed('考试', EXAM_LIST, params):
            for action in row.xpath('descendant-or-self::*/@onclick'):
                match = re.fullmatch(r"""viewExamAnswer\(\s*['"](\d+)['"]\s*,\s*['"](\d+)['"]\s*\);?""", action.strip())
                if match:
                    completed[match.groups()] = title
        if not completed:
            return
        for item in self.history('/exam-stastics/stu-index', '/exam-stastics/stu-exams'):
            ids = (str(item.get('wrId')), str(item.get('examRelationAnswerId')))
            if ids not in completed:
                continue
            title = completed.pop(ids)
            end = str(item.get('endTimeLong'))
            if not re.fullmatch(r'[1-9]\d{12}', end) or int(end) > time.time() * 1000:
                self.diagnostics.append(f'考试 / {title} 未确认已截止，已跳过')
                continue
            if item.get('allow') == 1 and not item.get('redoUnSubmit'):
                yield title, ids
        if completed:
            self.diagnostics.append(f'{len(completed)} 场考试未匹配到截止记录，已跳过')

    def exam_page(self, ids):
        params = dict(self.pc_params, examId=ids[0], examAnswerId=ids[1])
        page = _page(self.client, EXAM_LOOK, params=params)
        _remove_hidden(page)
        links = page.xpath('//a[contains(.,"查看试卷详情")]/@href')
        if not links:
            raise CourseUnavailableError('未开放查看试卷详情')
        return _page(self.client, EXAM_TRANSFER, EXAM_VIEW, link=urljoin(EXAM_LOOK, links[0]))

    def quizzes(self):
        seen = set()
        for item in self.history('/chapter-exam/s/index', '/chapter-exam/s/tests/data', chapter=True):
            answer_id = str(item.get('workAnswerId'))
            if (item.get('identif') != 0 or item.get('status') != 4
                    or item.get('chapterStatus') != 'open' or item.get('redoUnSubmit')
                    or not item.get('phoneView') or not answer_id.isdigit()
                    or int(answer_id) <= 0 or answer_id in seen):
                continue
            seen.add(answer_id)
            yield f"{item.get('chapterName', '')} / {item['title']}", item

    def quiz_attachment(self, item):
        page = _page(self.client, NODE_PAGE, link=item['phoneView'])
        cards = page.xpath('//a[@cardid]')
        cards.sort(key=lambda a: not re.search('测验|作业|习题|练习|测试', _text(a)))
        for card in cards:
            params = dict(self.params, cardid=card.get('cardid'), knowledgeid=item['chapterId'],
                          isMicroCourse='false')
            content = _page(self.client, CARD, params=params)
            frames = content.xpath('//iframe[@module="work"]/@data')
            if not frames:
                continue
            script = '\n'.join(content.xpath('//script/text()'))
            match = re.search(r'window\.AttachmentSetting\s*=\s*', script)
            if not match:
                continue
            settings, _ = json.JSONDecoder().raw_decode(script[match.end():])
            # The settings can cover the entire chapter. Bind the record to an actual work frame.
            candidates = [a for a in settings['attachments'] if a.get('type') == 'workid'
                          and a['property'].get('title') == item['title']]
            if len(candidates) > 1:
                raise CourseUnavailableError('同一章有重名测验，无法唯一匹配')
            if not candidates:
                continue
            prop = candidates[0]['property']
            for frame in frames:
                data = json.loads(frame)
                if any(prop.get(k) and str(prop[k]) == str(data.get(k)) for k in ('mid', 'workid')):
                    return settings['defaults'], candidates[0]
        raise CourseUnavailableError('未匹配到章节中的测验')

    def quiz_page(self, item):
        defaults, attachment = self.quiz_attachment(item)
        prop = attachment['property']
        params = dict(workid=prop['workid'], jobid=prop['jobid'], originJobId=prop['_jobid'],
                      needRedirect='true', courseid=self.course.course_id, knowledgeid=item['chapterId'],
                      userid=defaults['userid'], ut='s', clazzId=self.course.class_id, cpi=self.course.cpi,
                      ktoken=defaults['ktoken'], enc=attachment['enc'])
        page = _page(self.client, QUIZ_LINK, QUIZ_TASK, QUIZ_VIEW, params=params)
        values = _inputs(page)
        if any(values.get(k) != str(item[k]) for k in ('workId', 'workAnswerId')):
            raise CourseUnavailableError('回顾页与已完成的测验记录不匹配')
        return page
