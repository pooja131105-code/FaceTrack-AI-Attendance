import unittest

from calendar_ocr import parse_calendar_ocr_lines


class CalendarOCRTests(unittest.TestCase):
    def test_numeric_date_event(self):
        rows = parse_calendar_ocr_lines(
            [{"text": "15/08/2026 Independence Day"}], "2026-2027"
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Independence Day")
        self.assertEqual(rows[0]["start_date"], "2026-08-15")
        self.assertEqual(rows[0]["end_date"], "2026-08-15")

    def test_date_range_and_category(self):
        rows = parse_calendar_ocr_lines(
            [{"text": "Diwali Vacation 10/11/2026 to 14/11/2026"}], "2026-2027"
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Diwali Vacation")
        self.assertEqual(rows[0]["start_date"], "2026-11-10")
        self.assertEqual(rows[0]["end_date"], "2026-11-14")
        self.assertEqual(rows[0]["holiday_type"], "Vacation")

    def test_month_name_without_year_uses_academic_year(self):
        rows = parse_calendar_ocr_lines(
            [{"text": "Christmas Day 25 Dec"}], "2026-2027"
        )
        self.assertEqual(rows[0]["start_date"], "2026-12-25")

    def test_no_year_means_no_guessed_rows(self):
        rows = parse_calendar_ocr_lines([{"text": "15/08 Independence Day"}], "")
        self.assertEqual(rows, [])

    def test_invalid_date_is_ignored(self):
        rows = parse_calendar_ocr_lines([{"text": "31/02/2026 Holiday"}], "2026-2027")
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
