import unittest

from main import CourseUnavailableError, XXT


class FakeResponse:
    def __init__(self, text, headers=None):
        self.text = text
        self.headers = headers or {}

    def raise_for_status(self):
        return None


class CourseParameterTests(unittest.TestCase):
    def test_uses_exam_answer_id_returned_by_the_start_page(self):
        client = XXT()
        client.get = lambda _: FakeResponse('redirect?examId=exam-1&examAnswerId=answer-9&')

        exam_id = client.get_exam_id("course", "class", "cpi", "directory")

        self.assertEqual("exam-1", exam_id)
        self.assertIn("examAnswerId=answer-9", client.get_answer_url("course", "class", "cpi", exam_id))

    def test_falls_back_to_default_exam_answer_id_when_start_page_returns_zero(self):
        client = XXT()
        client.get = lambda _: FakeResponse('redirect?examId=exam-1&examAnswerId=0&')

        exam_id = client.get_exam_id("course", "class", "cpi", "directory")

        self.assertEqual("exam-1", exam_id)
        self.assertIn("examAnswerId=301964", client.get_answer_url("course", "class", "cpi", exam_id))

    def test_triggers_start_test_action_when_exam_id_is_zero(self):
        client = XXT()
        start_html = (
            '<li><span>题库目录 ：</span><span>第二讲</span></li>'
            'var url = "/selftest/start-test-action?courseId=c&classId=cl&examId=0&examAnswerId=0&dirid=d";'
        )
        redirect_headers = {
            "Location": "https://exm-mayuan-ans.chaoxing.com/exam/test/reVersionTestStartNew?tId=900001&id=0"
        }

        def fake_get(url, **_kwargs):
            if "start-test-action" in url:
                return FakeResponse("", headers=redirect_headers)
            return FakeResponse(start_html)

        client.get = fake_get

        exam_id = client.get_exam_id("c", "cl", "cpi", "d")

        self.assertEqual("900001", exam_id)
        self.assertEqual("第二讲", client._exam_categories["900001"])
        self.assertIn("examAnswerId=301964", client.get_answer_url("c", "cl", "cpi", exam_id))

    def test_uses_manual_class_id_and_cpi_without_requesting_course_page(self):
        client = XXT()
        client.get = lambda _: self.fail("manual parameters should not request the course page")

        parameters = client.resolve_course_parameters("course-1", "class-1", "cpi-1")

        self.assertEqual(("class-1", "cpi-1"), parameters)

    def test_explains_when_course_has_no_self_test_parameters(self):
        client = XXT()
        client.get = lambda _: FakeResponse("<html><body>当前课程不允许自测</body></html>")

        with self.assertRaisesRegex(CourseUnavailableError, "未提供自测参数"):
            client.resolve_course_parameters("course-1")

    def test_get_test_ids_captures_chapter_titles_as_fallback_categories(self):
        client = XXT()
        client.get = lambda _: FakeResponse(
            '<div class="topicList"><ul class="con">'
            '<li id="dir-1"><a href="javascript:void(0)"><span>导论</span></a></li>'
            '<li id="dir-2"><a href="javascript:void(0)"><span>第一章</span></a></li>'
            '</ul></div>'
        )

        dir_ids = client.get_test_ids("course-1", "class-1", "cpi-1")

        self.assertEqual(["dir-1", "dir-2"], dir_ids)
        self.assertEqual({"dir-1": "导论", "dir-2": "第一章"}, client._dir_categories)


if __name__ == "__main__":
    unittest.main()
