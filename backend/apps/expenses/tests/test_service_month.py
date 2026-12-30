"""「○月分」（使用月・請求月）の読み取り。"""
from datetime import date

from django.test import SimpleTestCase

from apps.expenses import service_month
from apps.expenses.ocr.schema import RECEIPT_SCHEMA

PAID = date(2026, 12, 3)


class ServiceMonthTests(SimpleTestCase):
    def months(self, text, base=PAID):
        found = service_month.parse(text, base)
        return tuple(f"{m:%Y-%m}" for m in found) if found else None

    def test_one_month(self):
        for text in ("電気料金 8年11月分", "電気 令和8年11月分", "R8.11月分 ガス", "2026年11月分", "26年11月分", "電気 １１月分", "11月ご利用分", "11月使用分", "11月請求分 12月3日支払", "11月度 リース"):
            self.assertEqual(self.months(text), ("2026-11", "2026-11"), text)

    def test_year_is_the_nearest_one_when_not_written(self):
        self.assertEqual(self.months("電気 12月分", date(2027, 1, 5)), ("2026-12", "2026-12"))
        self.assertEqual(self.months("家賃 1月分"), ("2027-01", "2027-01"))

    def test_several_months(self):
        for text in ("水道 10〜11月分", "10月・11月分", "10月分と11月分", "１０～１１月分", "8年10月〜8年11月分"):
            self.assertEqual(self.months(text), ("2026-10", "2026-11"), text)
        self.assertEqual(self.months("12〜1月分"), ("2026-12", "2027-01"))

    def test_other_words_and_misreadings_are_ignored(self):
        for text in ("", "お酒", "12月3日 お酒", "6か月分", "3月分割払い", "13月分", "3年11月分", "2026年11月"):
            self.assertIsNone(self.months(text), text)

    def test_from_ai(self):
        def ai(a, b=""):
            found = service_month.from_ai({"service_month_from": a, "service_month_to": b}, PAID)
            return tuple(f"{m:%Y-%m}" for m in found) if found else None

        self.assertEqual((ai("2026-11"), ai("2026-10", "2026-11")), (("2026-11", "2026-11"), ("2026-10", "2026-11")))
        for a, b in (("", ""), ("2006-11", ""), ("2026-13", ""), ("11", ""), ("2026-11", "2026-10")):
            self.assertIsNone(ai(a, b), (a, b))
        self.assertIsNone(service_month.from_ai(None, PAID))
        self.assertEqual(set(RECEIPT_SCHEMA["required"]), set(RECEIPT_SCHEMA["properties"]))
