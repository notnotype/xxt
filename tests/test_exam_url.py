import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from main import (
    CourseUnavailableError,
    CrawlReport,
    ExamPageParser,
    ExportError,
    SessionExpiredError,
    XXT,
    build_qbank_payload,
    main,
    run_interactive_session,
)

EXAM_URL = (
    'https://mooc1.chaoxing.com/exam-ans/exam/test/reVersionTestStartNew'
    '?courseId=c1&classId=k1&tId=t1&id=a1&p=1&start=0&enc=e1&cpi=p1&openc=o1&newMooc=true'
)

ANSWER_CARD = (
    '<h2 class="h2_subject">26秋期末复习</h2>'
    '<ul class="topicNumber_list clearfix">'
    '<li class=" current ">1</li><li class=" active ">2</li><li>3</li><li class="active">4</li>'
    '</ul>'
)


def _page(question_html: str) -> str:
    return f'<html><body>{ANSWER_CARD}{question_html}</body></html>'


def _eye(answer: str, data: str = '', explanation: str = '') -> str:
    data_attr = f' data="{data}"' if data else ''
    return (
        '<div class="eye_over"><div class="eye_answer">'
        '<div class="same status0"><span class="myvacancy">我的答案:</span><span class="myanswer">A</span></div>'
        f'<div class="same status1"><span class="myvacancy">正确答案:</span>'
        f'<span class="yoursanswer"{data_attr}>{answer}</span></div>'
        '<div class="same status2"><span class="analysis_answer">答案解析:</span>'
        f'<span class="status3">{explanation}</span></div>'
        '</div></div>'
    )


def _option(letter: str, text: str, data: str = '', multiple: bool = False) -> str:
    # 真实页面：多选题选项是 num_option_dx，单选/判断是 num_option
    span_class = 'addMultipleChoice num_option_dx fl' if multiple else 'addChoice num_option fl'
    return (
        '<div class="clearfix answerBg">'
        f'<span data="{data or letter}" class="{span_class}">{letter}</span>'
        f'<div class="fl answer_p"><p>{text}</p></div></div>'
    )


def _question(number: int, type_name: str, stem: str, body: str, eye: str = '') -> str:
    return (
        '<div class="whiteDiv questionLi singleQuesId">'
        f'<h2 class="type_tit">一、 {type_name} （共 1 题）</h2>'
        f'<h3 class="mark_name colorDeep">{number}.<span class="colorShallow">({type_name})</span>'
        f'<div style="overflow:hidden;"><p>{stem}</p></div></h3>'
        f'<form><input type="hidden" id="typeName9{number}" value="{type_name}"/>{body}</form>'
        f'{eye}</div>'
    )


SINGLE_PAGE = _page(_question(
    1, '单选题', 'For his achievements, the Mayor _____ him a medal.',
    '<div class="stem_answer">' + _option('A', 'award') + _option('B', 'awarded') + '</div>',
    _eye('B', explanation='过去时'),
))

MULTIPLE_PAGE = _page(_question(
    2, '多选题', '以下哪些是颜色？',
    '<div class="stem_answer">'
    + _option('A', '红', multiple=True) + _option('B', '桌子', multiple=True) + _option('C', '蓝', multiple=True)
    + '</div>',
    _eye('AC'),
))

JUDGMENT_PAGE = _page(_question(
    3, '判断题', 'Fun at work has nothing to do with bonus schemes.',
    '<div class="stem_answer">' + _option('A', '对', 'true') + _option('B', '错', 'false') + '</div>',
    _eye('错', data='false'),
))

UNANSWERED_PAGE = _page(_question(
    4, '单选题', 'He began ____ in the fifties.',
    '<div class="stem_answer">' + _option('A', 'to perform') + _option('B', 'performing') + '</div>',
))

READING_PAGE = _page(
    '<div class="whiteDiv questionLi singleQuesId">'
    '<h3 class="mark_name colorDeep">62.<span class="colorShallow">(阅读理解)</span>'
    '<div><p>Peking University was founded in 1898.</p><p>It is in Beijing.</p></div></h3>'
    '<form><input type="hidden" id="typeName962" value="阅读理解"/>'
    '<div class="reading_answer"><div class="reader_answer_tit">(1)<span class="read_type">(单选题)</span>'
    ' <p>When was it founded?</p></div><div class="stem_answer">'
    + _option('A', 'In 1912') + _option('B', 'In 1898') + '</div></div>'
    + _eye('B') +
    '<div class="reading_answer"><div class="reader_answer_tit">(2)<span class="read_type">(单选题)</span>'
    ' <p>Where is it?</p></div><div class="stem_answer">'
    + _option('A', 'Beijing') + _option('B', 'Shanghai') + '</div></div>'
    + _eye('A') +
    '</form></div>'
)

CLOZE_PAGE = _page(
    '<div class="whiteDiv questionLi singleQuesId">'
    '<h3 class="mark_name colorDeep">61.<span class="colorShallow">(完型填空)</span>'
    '<div><p>Bill wants a meaningful 1 and a positive 2 .</p></div></h3>'
    '<form><input type="hidden" id="typeName961" value="完型填空"/>'
    '<div class="filling_answer"><div class="clearfix"><span class="fl filling_num">(1)</span>'
    '<div class="stem_answer fl">' + _option('A', 'career') + _option('B', 'game') + '</div></div></div>'
    + _eye('A') +
    '<div class="filling_answer"><div class="clearfix"><span class="fl filling_num">(2)</span>'
    '<div class="stem_answer fl">' + _option('A', 'noise') + _option('B', 'difference') + '</div></div></div>'
    + _eye('B') +
    '</form></div>'
)


class FakeResponse:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


class ExamPageParserTests(unittest.TestCase):
    def test_single_choice_keeps_english_spacing_options_answer_and_explanation(self):
        report = ExamPageParser().parse(SINGLE_PAGE, category='26秋期末复习')

        self.assertEqual([], report.diagnostics)
        question = report.questions[0]
        self.assertEqual(1, question.number)
        self.assertEqual('For his achievements, the Mayor _____ him a medal.', question.stem)
        self.assertEqual({'A': 'award', 'B': 'awarded'}, question.options)
        self.assertEqual('B', question.answer)
        self.assertEqual('single', question.question_type)
        self.assertEqual('parsed', question.status)
        self.assertEqual('过去时', question.explanation)
        self.assertEqual('26秋期末复习', question.category)

    def test_multiple_choice_and_judgment_convert_to_qbank(self):
        multiple = ExamPageParser().parse(MULTIPLE_PAGE).questions[0]
        judgment = ExamPageParser().parse(JUDGMENT_PAGE).questions[0]

        payload, skipped = build_qbank_payload([multiple, judgment])

        self.assertEqual(0, skipped)
        self.assertEqual({'type': 'multiple', 'question': '以下哪些是颜色？',
                          'options': ['红', '桌子', '蓝'], 'answer': 'AC'}, payload['questions'][0])
        self.assertEqual('judgment', payload['questions'][1]['type'])
        self.assertIs(False, payload['questions'][1]['answer'])
        self.assertEqual({}, judgment.options)

    def test_unanswered_question_is_reported_not_guessed(self):
        report = ExamPageParser().parse(UNANSWERED_PAGE)

        self.assertEqual('missing_answer', report.questions[0].status)
        self.assertEqual('', report.questions[0].answer)
        self.assertIn('尚未作答', report.diagnostics[0])

    def test_reading_comprehension_is_split_into_sub_questions_with_passage(self):
        report = ExamPageParser().parse(READING_PAGE)

        self.assertEqual(2, len(report.questions))
        first, second = report.questions
        self.assertEqual(
            'Peking University was founded in 1898.\nIt is in Beijing.\n(1) When was it founded?', first.stem
        )
        self.assertEqual(('B', 'A'), (first.answer, second.answer))
        self.assertEqual({'A': 'Beijing', 'B': 'Shanghai'}, second.options)
        self.assertTrue(all(q.status == 'parsed' and q.question_type == 'single' for q in report.questions))

    def test_cloze_blanks_are_labelled(self):
        report = ExamPageParser().parse(CLOZE_PAGE)

        self.assertEqual(['A', 'B'], [q.answer for q in report.questions])
        self.assertTrue(report.questions[1].stem.endswith('\n第(2)空'))

    def test_title_and_question_count_come_from_answer_card(self):
        from lxml.etree import HTML

        html = HTML(SINGLE_PAGE)
        self.assertEqual('26秋期末复习', ExamPageParser.exam_title(html))
        self.assertEqual(4, ExamPageParser.question_count(html, SINGLE_PAGE))

    def test_subjective_type_falls_back_to_shared_heading_inference(self):
        self.assertEqual('big', ExamPageParser._type_from_name('简答题'))


class CrawlExamUrlTests(unittest.TestCase):
    def _client(self, pages):
        client = XXT()
        client.page_delay = 0
        client.requests = []

        def fake_get(url, params=None, **_kwargs):
            client.requests.append((url, dict(params or {})))
            return FakeResponse(pages[int(params['start'])])

        client.get = fake_get
        return client

    def test_reads_every_question_page_with_original_parameters_and_exports(self):
        client = self._client([SINGLE_PAGE, JUDGMENT_PAGE, READING_PAGE, UNANSWERED_PAGE])

        with tempfile.TemporaryDirectory() as directory:
            report = client.crawl_exam_url(EXAM_URL, output_dir=directory, formats=('json', 'qbank', 'txt'),
                                           course_name='大学英语2')

            self.assertEqual('大学英语2-26秋期末复习', report.course_name)
            self.assertEqual(5, report.total_questions)
            self.assertEqual(4, report.complete_questions)
            self.assertEqual([1, 2, 3, 4, 5], [q.number for q in report.questions])
            self.assertTrue(any('1 道题尚未在浏览器中作答' in d for d in report.diagnostics))
            records = json.loads((Path(directory) / '大学英语2-26秋期末复习(c1)-latest.json').read_text('utf8'))
            self.assertEqual('missing_answer', records[-1]['status'])
            qbank = json.loads((Path(directory) / '大学英语2-26秋期末复习(c1)-latest.qbank.json').read_text('utf8'))
            self.assertEqual(4, len(qbank['questions']))
            text = (Path(directory) / '大学英语2-26秋期末复习(c1)-latest.txt').read_text('utf8')
            self.assertIn('For his achievements, the Mayor _____ him a medal.\nA: award\nB: awarded\n正确答案: B', text)

        self.assertEqual(['0', '1', '2', '3'], [params['start'] for _url, params in client.requests])
        url, params = client.requests[0]
        self.assertEqual('https://mooc1.chaoxing.com/exam-ans/exam/test/reVersionTestStartNew', url)
        self.assertEqual(('c1', 'k1', 't1', 'a1', 'e1', 'p1', 'o1'),
                         tuple(params[k] for k in ('courseId', 'classId', 'tId', 'id', 'enc', 'cpi', 'openc')))

    def test_rejected_link_explains_how_to_refresh_it(self):
        client = self._client(['<html><body>无权限访问！</body></html>'])

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(SessionExpiredError, '无权限访问.*重新进入该自测'):
                client.crawl_exam_url(EXAM_URL, output_dir=directory, formats=('json',))

    def test_rejects_links_that_are_not_answer_pages(self):
        with self.assertRaisesRegex(ExportError, 'reVersionTestStartNew'):
            XXT.parse_exam_url('https://example.com/exam-ans/exam/test/reVersionTestStartNew?courseId=1')
        with self.assertRaisesRegex(ExportError, 'reVersionTestStartNew'):
            XXT.parse_exam_url('https://evil@mooc1.chaoxing.com/exam-ans/exam/test/reVersionTestStartNew?courseId=1')
        with self.assertRaisesRegex(ExportError, 'reVersionTestStartNew'):
            XXT.parse_exam_url('https://mooc1.chaoxing.com/exam-ans/exam/test/examcode/examnotes?examId=1')
        with self.assertRaisesRegex(ExportError, 'enc'):
            XXT.parse_exam_url(EXAM_URL.replace('&enc=e1', ''))

    def test_default_format_exports_docx_for_exam_url(self):
        client = self._client([SINGLE_PAGE, MULTIPLE_PAGE, JUDGMENT_PAGE, UNANSWERED_PAGE])
        with tempfile.TemporaryDirectory() as directory:
            report = client.crawl_exam_url(EXAM_URL, output_dir=directory, course_name='大学英语2')
            self.assertEqual(3, report.word_count)
            self.assertEqual({'.docx'}, {path.suffix for path in report.output_files})

    def test_not_allowed_course_points_to_exam_url_workflow(self):
        client = XXT()
        client.get = lambda _url: FakeResponse('<html><body>当前课程不允许自测</body></html>')

        with self.assertRaisesRegex(CourseUnavailableError, '未提供自测参数.*--exam-url'):
            client.resolve_course_parameters('266572852')


class ExamUrlCommandLineTests(unittest.TestCase):
    def test_exam_url_option_exports_without_course_menu(self):
        client = Mock()
        client.crawl_exam_url.return_value = CrawlReport('c1', '英语', [])

        with patch('main.XXT', return_value=client), patch('main.getpass.getpass', return_value='pw'):
            exit_code = main(['--username', 'u', '--exam-url', EXAM_URL, '--course-name', '英语', '--format', 'json'])

        self.assertEqual(0, exit_code)
        client.crawl_exam_url.assert_called_once_with(
            EXAM_URL, output_dir='out', formats=['json'], course_name='英语'
        )
        client.crawl_course.assert_not_called()

    def test_interactive_menu_accepts_exam_url(self):
        client = Mock()
        client.crawl_exam_url.return_value = CrawlReport('c1', '英语', [])
        answers = iter(['u', EXAM_URL, 'q'])

        exit_code = run_interactive_session(
            client, formats=('qbank',), output_dir='out',
            input_fn=lambda _prompt: next(answers), initial_courses=[],
        )

        self.assertEqual(0, exit_code)
        self.assertEqual(EXAM_URL, client.crawl_exam_url.call_args.args[0])
        client.crawl_course.assert_not_called()

    def test_regular_and_exam_url_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit) as ctx:
            main(['--regular', '--exam-url', EXAM_URL])
        self.assertEqual(2, ctx.exception.code)


if __name__ == '__main__':
    unittest.main()
