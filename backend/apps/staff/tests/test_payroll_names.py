"""
「給与・支払い」の画面は、開いた時点では名前だけ（?view=names）を読み、名前を押した 1 人の分だけ（?employee=ID）を読む。
名前だけの一覧に、金額・時給・バック・勤務時間が入っていないこと、1 人分の読み出しに別の店舗の ID を渡すと拒否される（空になる）ことを確かめる。
"""
from __future__ import annotations

import json
from decimal import Decimal

from apps.core.testing import add_employee, make_store

from .test_daily_payout import PayoutBase


class PayrollNamesTests(PayoutBase):
    def setUp(self):
        super().setUp()
        self.cast2 = add_employee(self.fx, "names2")
        self.work(self.cast1)            # 5 時間 → 7,500
        self.back(self.cast1, 4100)      # お渡し 11,600
        self.work(self.cast2, clocked_out=False)

    def assert_no_money(self, payload):
        """応答のどこにも、金額・時給・勤務時間の項目がない。"""
        text = json.dumps(payload, ensure_ascii=False)
        for word in ("amount", "wage", "back", "gross", "remaining", "minutes", "shifts", "payments", "tax", "month", "totals", "7500", "4100", "11600"):
            self.assertNotIn(word, text, f"名前だけの一覧に {word} が入っている: {text}")

    # --- 本日のお渡し ---
    def test_daily_names_have_status_but_no_amounts(self):
        res = self.manager.get("/api/staff/daily-payouts?view=names")
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual(set(data), {"work_date", "rows", "daily_pay_custom", "counts", "has_payments"})
        by_id = {r["employee_id"]: r for r in data["rows"]}
        self.assertEqual(set(by_id[self.cast1.id]), {"employee_id", "employee_name", "status", "working", "on_break", "paid_today"})
        self.assertEqual((by_id[self.cast1.id]["status"], by_id[self.cast1.id]["paid_today"]), ("ready", False))
        self.assertEqual((by_id[self.cast2.id]["status"], by_id[self.cast2.id]["working"]), ("working", True))
        self.assertEqual((data["counts"]["unpaid_count"], data["counts"]["working_count"]), (1, 1))
        self.assertFalse(data["has_payments"])
        self.assertEqual(set(data["counts"]), {"unpaid_count", "working_count", "tax_review_count", "previous_count"})   # 人数だけ
        self.assert_no_money(data["rows"])
        # 渡したあとも、額は出さずに「渡した」ことだけがわかる
        self.assertEqual(self.pay(expected_amount="11600").status_code, 201)
        data = self.manager.get("/api/staff/daily-payouts?view=names").json()
        row = [r for r in data["rows"] if r["employee_id"] == self.cast1.id][0]
        self.assertEqual((row["status"], row["paid_today"], data["has_payments"], data["counts"]["unpaid_count"]), ("paid", True, True, 0))
        self.assert_no_money(data["rows"])

    def test_daily_one_employee_returns_only_that_person(self):
        res = self.manager.get(f"/api/staff/daily-payouts?employee={self.cast1.id}")
        self.assertEqual(res.status_code, 200, res.content)
        rows = res.json()["rows"]
        self.assertEqual([r["employee_id"] for r in rows], [self.cast1.id])
        self.assertEqual(Decimal(rows[0]["daily_due_amount"]), Decimal(11600))
        # 合計も、その 1 人の分だけ（ほかの人の額が混ざらない）
        self.assertEqual(Decimal(res.json()["totals"]["gross"]), Decimal(11600))

    def test_daily_one_employee_rejects_other_store_and_company_ids(self):
        sister = make_store("s2", company=self.fx.company)      # 同じ会社の別の店舗だけに配属の人
        sister_emp = add_employee(sister, "sis")
        foreign = add_employee(make_store("s3", company_code="c2"), "foreign")   # 別の会社の人
        for client in (self.manager, self.owner):
            for emp in (sister_emp, foreign):
                res = client.get(f"/api/staff/daily-payouts?employee={emp.id}")
                self.assertEqual(res.status_code, 404, res.content)
            self.assertEqual(client.get("/api/staff/daily-payouts?employee=abc").status_code, 404)
        # 名前だけの一覧にも、別の店舗の人は出ない
        ids = [r["employee_id"] for r in self.manager.get("/api/staff/daily-payouts?view=names").json()["rows"]]
        self.assertNotIn(sister_emp.id, ids)
        self.assertNotIn(foreign.id, ids)

    def test_names_need_the_same_permission_as_the_full_list(self):
        for c in (self.staff, self.cast_client):
            self.assertEqual(c.get("/api/staff/daily-payouts?view=names").status_code, 403)
            self.assertEqual(c.get(f"/api/staff/daily-payouts?employee={self.cast1.id}").status_code, 403)
            self.assertEqual(c.get(f"/api/staff/statements?view=names&from={self.bd}&to={self.bd}").status_code, 403)
            self.assertEqual(c.get(f"/api/staff/backs?view=names&from={self.bd}&to={self.bd}").status_code, 403)

    # --- 支払集計 ---
    def test_statement_names_have_balance_flag_but_no_amounts(self):
        res = self.owner.get(f"/api/staff/statements?view=names&from={self.bd}&to={self.bd}")
        self.assertEqual(res.status_code, 200, res.content)
        rows = res.json()
        by_id = {r["employee_id"]: r for r in rows}
        self.assertEqual(set(by_id[self.cast1.id]), {"employee_id", "employee_name", "has_balance"})
        self.assertTrue(by_id[self.cast1.id]["has_balance"])
        self.assert_no_money([{k: v for k, v in r.items() if k != "has_balance"} for r in rows])
        self.assertEqual(self.pay(expected_amount="11600").status_code, 201)
        after = {r["employee_id"]: r for r in self.owner.get(f"/api/staff/statements?view=names&from={self.bd}&to={self.bd}").json()}
        self.assertFalse(after[self.cast1.id]["has_balance"])

    def test_statement_of_other_store_employee_is_empty(self):
        sister = make_store("s2", company=self.fx.company)
        sister_emp = add_employee(sister, "sis")
        foreign = add_employee(make_store("s3", company_code="c2"), "foreign")
        one = self.owner.get(f"/api/staff/statements?from={self.bd}&to={self.bd}&employee={self.cast1.id}").json()
        self.assertEqual([s["employee_id"] for s in one], [self.cast1.id])
        for emp in (sister_emp, foreign):
            self.assertEqual(self.owner.get(f"/api/staff/statements?from={self.bd}&to={self.bd}&employee={emp.id}").json(), [])
            self.assertEqual(self.owner.get(f"/api/staff/statements?view=names&from={self.bd}&to={self.bd}&employee={emp.id}").json(), [])

    # --- バック集計 ---
    def test_back_names_have_no_amounts_and_one_employee_filter(self):
        self.back(self.cast2, 999, status="pending")
        res = self.owner.get(f"/api/staff/backs?view=names&from={self.bd}&to={self.bd}")
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual(set(data), {"from", "to", "people"})
        self.assertEqual({p["employee_id"] for p in data["people"]}, {self.cast1.id, self.cast2.id})
        self.assertEqual(set(data["people"][0]), {"employee_id", "employee_name"})
        self.assert_no_money(data["people"])
        one = self.owner.get(f"/api/staff/backs?from={self.bd}&to={self.bd}&employee={self.cast1.id}").json()
        self.assertEqual([s["employee_id"] for s in one["summary"]], [self.cast1.id])
        self.assertEqual({e["employee_name"] for e in one["entries"]}, {self.cast1.display_name})

    def test_backs_of_other_store_employee_are_empty(self):
        sister = make_store("s2", company=self.fx.company)
        sister_emp = add_employee(sister, "sis")
        from apps.staff.models import BackEntry

        BackEntry.objects.create(store=sister.store, employee=sister_emp, kind="product", business_date=self.bd, amount=Decimal(5000), status="confirmed")
        data = self.owner.get(f"/api/staff/backs?from={self.bd}&to={self.bd}&employee={sister_emp.id}").json()
        self.assertEqual((data["summary"], data["entries"]), ([], []))
        people = self.owner.get(f"/api/staff/backs?view=names&from={self.bd}&to={self.bd}").json()["people"]
        self.assertNotIn(sister_emp.id, [p["employee_id"] for p in people])
