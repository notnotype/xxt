import unittest
from unittest.mock import Mock, patch

from main import CrawlReport, build_argument_parser, main, parse_course_selection, run_interactive_session


class CommandLineTests(unittest.TestCase):
    def test_accepts_manual_recovery_parameters_and_export_formats(self):
        args = build_argument_parser().parse_args(
            [
                "--course-id", "course-1",
                "--class-id", "class-1",
                "--cpi", "cpi-1",
                "--format", "json", "xlsx",
                "--output-dir", "exports",
            ]
        )

        self.assertEqual("course-1", args.course_id)
        self.assertEqual(["json", "xlsx"], args.formats)
        self.assertEqual("exports", args.output_dir)

    def test_defaults_to_docx_format(self):
        for argv in ([], ['--regular']):
            args = build_argument_parser().parse_args(argv)
            self.assertEqual(("docx",), args.formats)

    def test_manual_recovery_mode_skips_course_listing(self):
        client = Mock()
        client.crawl_course.return_value = CrawlReport("course-1", "unknown_course", [])

        with patch("main.XXT", return_value=client), patch("main.getpass.getpass", return_value="password"):
            exit_code = main([
                "--username", "user",
                "--course-id", "course-1",
                "--class-id", "class-1",
                "--cpi", "cpi-1",
                "--format", "json",
            ])

        self.assertEqual(0, exit_code)
        client.get_schools.assert_not_called()

    def test_parse_course_selection_supports_indices_ranges_all_and_ids(self):
        courses = [("10001", "课程一"), ("10002", "课程二"), ("10003", "课程三")]

        self.assertEqual([("10001", "课程一"), ("10003", "课程三")], parse_course_selection("1,3", courses))
        self.assertEqual(courses[:2], parse_course_selection("1-2", courses))
        self.assertEqual(courses, parse_course_selection("a", courses))
        self.assertEqual([("10002", "课程二")], parse_course_selection("10002", courses))
        with self.assertRaises(ValueError):
            parse_course_selection("99", courses)

    def test_interactive_session_exports_multiple_courses_without_relogin(self):
        client = Mock()
        client.list_unique_courses.return_value = [("10001", "课程一"), ("10002", "课程二")]
        client.crawl_course.side_effect = [
            CrawlReport("10001", "课程一", []),
            CrawlReport("10002", "课程二", []),
        ]
        answers = iter(["f", "qbank,xlsx", "1,2", "q"])

        exit_code = run_interactive_session(
            client,
            formats=("qbank",),
            output_dir="out",
            input_fn=lambda _prompt: next(answers),
        )

        self.assertEqual(0, exit_code)
        client.login.assert_not_called()
        self.assertEqual(2, client.crawl_course.call_count)
        self.assertEqual(("qbank", "xlsx"), client.crawl_course.call_args_list[0].kwargs["formats"])
        self.assertEqual("10001", client.crawl_course.call_args_list[0].args[0])
        self.assertEqual("10002", client.crawl_course.call_args_list[1].args[0])


if __name__ == "__main__":
    unittest.main()
