import unittest

from main import QBANK_SCHEMA_URL, Question, QuestionParser, XXT, build_qbank_payload, to_qbank_question


class QuestionParserTests(unittest.TestCase):
    def test_keeps_question_when_answer_node_is_missing(self):
        page = '''
        <div class="zm_box bgColor">第一题</div>
        <div class="zr_bg">正确答案：A</div>
        <div class="zm_box bgColor">第二题（填空）</div>
        '''

        report = QuestionParser().parse(page)

        self.assertEqual(2, report.source_question_count)
        self.assertEqual(0, report.parsed_question_count)
        self.assertEqual("第一题", report.questions[0].stem)
        self.assertEqual("正确答案：A", report.questions[0].answer)
        self.assertEqual("ambiguous_answer_mapping", report.questions[0].status)
        self.assertEqual("ambiguous_answer_mapping", report.questions[1].status)
        self.assertIn("答案对应关系不可靠", report.diagnostics[0])

    def test_legacy_question_answer_method_does_not_drop_missing_answer(self):
        class Response:
            text = '<div class="zm_box bgColor">第一题</div><div class="zr_bg">A</div><div class="zm_box bgColor">第二题</div>'

            def raise_for_status(self):
                return None

        client = XXT()
        client.get = lambda _: Response()

        self.assertEqual([("第一题", "A"), ("第二题", "")], client.get_question_answers("unused"))

    def test_extracts_multiple_choice_options_into_separate_fields(self):
        page = '<div class="zm_box bgColor">题干 A. 选项甲 B. 选项乙</div><div class="zr_bg">正确答案：B</div>'

        question = QuestionParser().parse(page).questions[0]

        self.assertEqual("题干", question.stem)
        self.assertEqual({"A": "选项甲", "B": "选项乙"}, question.options)

    def test_marks_empty_answer_element_as_missing_answer(self):
        page = '<div class="zm_box bgColor">填空题</div><div class="zr_bg"></div>'

        question = QuestionParser().parse(page).questions[0]

        self.assertEqual("missing_answer", question.status)

    def test_parses_fill_in_the_blank_zr_bg1_answer_without_shifting_following_questions(self):
        page = '''
        <div class="zm_box bgColor">1、填空题（）</div>
        <div class="zr_bg1">正确答案：<ul><li><p>第一空：科学</p></li></ul>我的答案：</div>
        <div class="zm_box bgColor">1、判断题</div>
        <div class="zr_bg">正确答案：对我的答案：</div>
        '''

        report = QuestionParser().parse(page)

        self.assertEqual(2, report.source_question_count)
        self.assertEqual(2, report.parsed_question_count)
        self.assertEqual([], report.diagnostics)
        self.assertEqual("parsed", report.questions[0].status)
        self.assertEqual("正确答案：第一空：科学我的答案：", report.questions[0].answer)
        self.assertEqual("parsed", report.questions[1].status)
        self.assertEqual("正确答案：对我的答案：", report.questions[1].answer)

    def test_extracts_zm_key_options_and_heading_question_types(self):
        page = '''
        <div class="zmain">
            <h1 class="zm_title zm_bg bgColor">一、单选题</h1>
            <div class="zm_box bgColor">
                <div class="zm_questions"><div class="zm_ask">
                    <span>1、</span>单选干
                    <ul class="zm_key">
                        <li><label><em class="zletter fl">A.</em><em class="fl"><cc>选项1</cc></em></label></li>
                        <li><label><em class="zletter fl">B.</em><em class="fl"><cc>选项2</cc></em></label></li>
                    </ul>
                </div></div>
            </div>
            <div class="zr_bg">正确答案：B我的答案：</div>
            <h1 class="zm_title zm_bg bgColor">二、多选题</h1>
            <div class="zm_box bgColor">
                <div class="zm_questions"><div class="zm_ask">
                    <span>1、</span>多选干
                    <ul class="zm_key">
                        <li><label><em class="zletter fl">A.</em><em class="fl"><cc>甲</cc></em></label></li>
                        <li><label><em class="zletter fl">B.</em><em class="fl"><cc>乙</cc></em></label></li>
                        <li><label><em class="zletter fl">C.</em><em class="fl"><cc>丙</cc></em></label></li>
                    </ul>
                </div></div>
            </div>
            <div class="zr_bg">正确答案：AC我的答案：</div>
            <h1 class="zm_title zm_bg bgColor">三、填空题</h1>
            <div class="zm_box bgColor">
                <div class="zm_questions"><div class="zm_ask"><span>1、</span>（）与（）</div></div>
            </div>
            <div class="zr_bg1">正确答案：<ul><li><p>第一空：科学</p></li><li><p>第二空：革命</p></li></ul>我的答案：</div>
            <h1 class="zm_title zm_bg bgColor">四、判断题</h1>
            <div class="zm_box bgColor"><span>1、</span>判断干</div>
            <div class="zr_bg">正确答案：<span>错</span>我的答案：</div>
            <h1 class="zm_title zm_bg bgColor">五、简答题</h1>
            <div class="zm_box bgColor"><span>1、</span>简答干</div>
            <div class="zr_bg">正确答案：参考答案内容我的答案：</div>
        </div>
        '''

        report = QuestionParser().parse(page)
        self.assertEqual(["single", "multiple", "fill", "judgment", "big"], [q.question_type for q in report.questions])
        self.assertEqual({"A": "选项1", "B": "选项2"}, report.questions[0].options)

        for q in report.questions:
            q.category = "第一章"
        payload, skipped = build_qbank_payload(report.questions)

        self.assertEqual(0, skipped)
        self.assertEqual(QBANK_SCHEMA_URL, payload["$schema"])
        self.assertEqual(
            [
                {
                    "type": "single",
                    "question": "单选干",
                    "options": ["选项1", "选项2"],
                    "answer": "B",
                    "category": "第一章",
                },
                {
                    "type": "multiple",
                    "question": "多选干",
                    "options": ["甲", "乙", "丙"],
                    "answer": "AC",
                    "category": "第一章",
                },
                {
                    "type": "fill",
                    "question": "（）与（）",
                    "answer": "填空1：科学；填空2：革命",
                    "category": "第一章",
                },
                {
                    "type": "judgment",
                    "question": "判断干",
                    "answer": False,
                    "category": "第一章",
                },
                {
                    "type": "big",
                    "question": "简答干",
                    "answer": "参考答案内容",
                    "category": "第一章",
                },
            ],
            payload["questions"],
        )

    def test_to_qbank_question_handles_single_fill_and_skips_invalid(self):
        single_fill = Question(1, "1、单一空（）", "正确答案：第一空：科学我的答案：", question_type="fill")
        self.assertEqual(
            {"type": "fill", "question": "单一空（）", "answer": "科学"},
            to_qbank_question(single_fill),
        )
        missing = Question(2, "2、缺答案", "", status="missing_answer")
        self.assertIsNone(to_qbank_question(missing))


if __name__ == "__main__":
    unittest.main()
