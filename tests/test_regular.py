import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from lxml import html
from requests import Response
from docx import Document

import regular as pages
from main import RegularXXT, main, parse_course_selection, to_qbank_question
from models import CourseUnavailableError

CATALOG = f"""
<li class="learnCourse"><a href="{pages.COURSE_LINK}?courseid=10101&clazzid=12&cpi=3">
<span class="course-name" title="数学">数学</span></a></li>
"""
MENU = f"""
<a title="学习记录" data-url="/study-data/index"></a>
<a title="作业" data-url="{pages.WORK_LIST}"></a>
<a title="考试" data-url="{pages.EXAM_LIST}"></a>
"""
PC_REVIEW = """
<div class="questionLi">
  <h3 class="mark_name"><span class="colorShallow">(单选题, 2分)</span>
  <span class="qtContent">Which number?<span class="element-invisible-hidden">重复</span></span></h3>
  <ul class="mark_letter"><li>A. <p>one</p></li><li>B. <p>two</p></li></ul>
  <span class="stuAnswerContent">B</span><span class="rightAnswerContent">A</span>
  <span class="qtAnalysis">解析文本</span>
</div>
"""
QUIZ_REVIEW = """
<input id="workId" value="13"><input id="workAnswerId" value="14">
<div class="Py-mian1"><div class="Py-m1-title">
<span class="quesType">[判断题]</span><div class="workTextWrap">判断正误</div></div>
<div class="answer"><em>我的答案：<i>对</i></em><em>得分：2分</em>
<em style="display: none">正确答案：错</em></div></div>
"""
QUIZ = dict(identif=0, status=4, chapterStatus='open', chapterName='第一章', chapterId=21,
            workId=13, workAnswerId=14, phoneView=pages.NODE_PAGE, title='小测')
EXAM = dict(wrId=42, examRelationAnswerId=43, allow=1, endTimeLong=1600000000000)


def exam_row(exam_id, answer_id, status='已完成'):
    return f"""<li><p class="overHidden2">期末</p><p class="status">{status}</p>
    <div onclick="viewExamAnswer('{exam_id}','{answer_id}')"></div></li>"""


class RegularTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        settings = {
            'defaults': {'userid': '1', 'ktoken': 'k'},
            'attachments': [
                {'type': 'workid', 'property': {'title': '其他', 'workid': '99'}},
                {'type': 'workid', 'enc': 'abc', 'property': {
                    'workid': '22', 'jobid': '23', '_jobid': '24', 'title': '小测',
                }},
            ],
        }
        index = '<input id="pEnc" value="a">'
        self.responses = {
            pages.COURSE_LIST: CATALOG,
            pages.COURSE_LINK: pages.COURSE_PAGE,
            pages.COURSE_PAGE: MENU,
            pages.STATS + '/chapter-exam/s/index': index,
            pages.STATS + '/stat2/chapter-exam/s/tests/data': lambda params: {
                'data': {'pageInfo': {'totalPage': 2}, 'results': (
                    [dict(QUIZ, status=1), dict(QUIZ, chapterStatus='closed'), dict(QUIZ, redoUnSubmit=True)]
                    if params['page'] == 1 else [QUIZ, QUIZ]
                )}},
            pages.NODE_PAGE: '<a cardid="31">章节习题</a>',
            pages.CARD: """<iframe module="work" data='{"workid":"22"}'></iframe>"""
                        f'<script>window.AttachmentSetting = {json.dumps(settings)};</script>',
            pages.QUIZ_LINK: pages.QUIZ_TASK,
            pages.QUIZ_TASK: pages.QUIZ_VIEW,
            pages.QUIZ_VIEW: QUIZ_REVIEW,
            pages.WORK_LIST: f"""
                <div class="bottomList"><ul>
                <li data="{pages.WORK_TASK}?answerId=31"><p class="status fl">未完成</p></li>
                <li data="{pages.WORK_TASK}?answerId=32"><p class="status fl">已完成</p>
                <p class="overHidden2">练习</p></li></ul></div>""",
            pages.WORK_TASK: pages.WORK_VIEW,
            pages.WORK_VIEW: PC_REVIEW,
            pages.EXAM_LIST: '<div class="bottomList">' + exam_row(42, 43) + exam_row(44, 45)
                             + exam_row(46, 47, '待完成') + exam_row(48, 49) + exam_row(50, 51) + '</div>',
            pages.STATS + '/exam-stastics/stu-index': index,
            pages.STATS + '/stat2/exam-stastics/stu-exams': {'totalPage': 1, 'data': [
                EXAM, dict(EXAM, wrId=44, examRelationAnswerId=45, endTimeLong=4102444800000),
                dict(EXAM, wrId=46, examRelationAnswerId=47),
                dict(EXAM, wrId=48, examRelationAnswerId=49, allow=0),
                dict(EXAM, wrId=50, examRelationAnswerId=51, endTimeLong=None),
            ]},
            pages.EXAM_LOOK: '<a href="/exam-ans/mycourse/transfer">查看试卷详情</a>',
            pages.EXAM_TRANSFER: pages.EXAM_VIEW,
            pages.EXAM_VIEW: PC_REVIEW,
        }
        self.client = RegularXXT()
        self.client.get = self.get

    def get(self, url, *, params, allow_redirects):
        self.assertFalse(allow_redirects)
        endpoint = urlsplit(url)._replace(query='').geturl()
        self.calls.append((endpoint, url, params))
        value = self.responses[endpoint]
        if callable(value):
            value = value(params)
        response = Response()
        if isinstance(value, str) and value.startswith('https://'):
            response.status_code = 302
            response.headers['Location'] = value
        else:
            response.status_code = 200
            response._content = (value if isinstance(value, str) else json.dumps(value)).encode()
        return response

    def test_cli_combines_only_viewable_reviews_and_keeps_personal_answers_separate(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(RegularXXT, 'get', self.get), \
                patch.object(RegularXXT, 'load_session', return_value=True), patch('builtins.print'):
            code = main(['--regular', '--course-id', '10101:12', '--output-dir', tmp, '--format', 'json', 'qbank'])
            self.assertEqual(2, code)
            rows = json.loads((Path(tmp) / '数学(10101_12)-latest.json').read_text(encoding='utf8'))
            bank = json.loads((Path(tmp) / '数学(10101_12)-latest.qbank.json').read_text(encoding='utf8'))
        self.assertEqual(['章节测验 / 第一章 / 小测', '作业 / 练习', '考试 / 期末'], [q['category'] for q in rows])
        self.assertEqual([1, 2, 3], [q['number'] for q in rows])
        self.assertEqual(('对', '', 'missing_answer'), (rows[0]['my_answer'], rows[0]['answer'], rows[0]['status']))
        self.assertEqual('Which number?', rows[1]['question'])
        self.assertEqual(['A', 'A'], [q['answer'] for q in bank['questions']])
        self.assertEqual(['one', 'two'], bank['questions'][0]['options'])
        self.assertEqual(['42'], [p['examId'] for endpoint, _, p in self.calls if endpoint == pages.EXAM_LOOK])
        self.assertEqual(['22'], [p['workid'] for endpoint, _, p in self.calls if endpoint == pages.QUIZ_LINK])
        self.assertEqual([pages.WORK_TASK + '?answerId=32'], [u for e, u, _ in self.calls if e == pages.WORK_TASK])

    def test_duplicate_course_ids_require_class_selection(self):
        self.responses[pages.COURSE_LIST] = CATALOG * 2 + CATALOG.replace('clazzid=12', 'clazzid=13')
        self.assertEqual([('10101:12', '数学'), ('10101:13', '数学')], self.client.list_unique_courses())
        with self.assertRaises(CourseUnavailableError):
            self.client.catalog.resolve('10101')

    def test_empty_course_suggests_other_class_with_same_name(self):
        first = CATALOG.replace('</li>', '<p class="overHidden1">班级：一班</p></li>')
        second = first.replace('一班', '二班').replace('10101', '10102').replace('clazzid=12', 'clazzid=13')
        self.responses[pages.COURSE_LIST] = first + second
        courses = self.client.list_unique_courses()
        self.assertEqual([('10101:12', '数学（一班）')], parse_course_selection('10101 ： 12', courses))
        with patch.object(pages.CourseReviews, 'collect', return_value=[]):
            report = self.client.crawl_course('10101：12')
        self.assertFalse(report.output_files)
        self.assertIn('数学（二班）', report.diagnostics[-1])
        self.assertIn('10102:13', report.diagnostics[-1])

    def test_default_word_export_includes_only_questions_with_published_answers(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = self.client.crawl_course('10101:12', output_dir=tmp)
            self.assertEqual(2, report.word_count)
            self.assertEqual({'.docx'}, {path.suffix for path in report.output_files})
            doc = Document(Path(tmp) / '数学(10101_12)-latest.docx')
        answers = [p.text.split()[-1] for p in doc.paragraphs if p.style.name == '正确答案']
        self.assertEqual(['A', 'A'], answers)
        self.assertFalse(any('判断正误' in p.text or '我的答案' in p.text for p in doc.paragraphs))
        self.assertEqual(2, sum(p.style.name == '答案解析' for p in doc.paragraphs))

    def test_superscripts_and_image_positions(self):
        source = PC_REVIEW.replace('one', 'Fe<sup>3+</sup>').replace('two', 'O<sub>2</sub><img src="image">')
        question, = pages.parse_review(html.document_fromstring(source), '练习')
        self.assertEqual({'A': 'Fe³⁺', 'B': 'O₂[图片]'}, question.options)
        self.assertEqual({'B': ['image']}, question.image_urls)

    def test_wrong_quiz_hidden_exam_and_non_review_redirect_do_not_replace_latest(self):
        self.responses[pages.QUIZ_VIEW] = QUIZ_REVIEW.replace('value="14"', 'value="15"')
        self.responses[pages.EXAM_LOOK] = '<a hidden href="/exam-ans/mycourse/transfer">查看试卷详情</a>'
        self.responses[pages.WORK_TASK] = pages.MOOC + '/start'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '数学(10101_12)-latest.json'
            path.write_text('previous')
            report = self.client.crawl_course('10101', output_dir=tmp)
            self.assertEqual([], report.output_files)
            self.assertEqual('previous', path.read_text())
        self.assertNotIn(pages.EXAM_TRANSFER, [e for e, _, _ in self.calls])

    def test_image_and_visible_reference_answer(self):
        page = html.document_fromstring(QUIZ_REVIEW.replace('style="display: none"', '')
                                       + PC_REVIEW.replace('one', '<img src="example.png">'))
        quiz, image = pages.parse_review(page, '课后')
        self.assertFalse(to_qbank_question(quiz)['answer'])
        self.assertEqual('对', quiz.my_answer)
        self.assertEqual('incomplete_content', image.status)
        self.assertIsNone(to_qbank_question(image))


if __name__ == '__main__':
    unittest.main()
