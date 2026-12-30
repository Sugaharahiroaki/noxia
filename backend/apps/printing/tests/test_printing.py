"""レシートプリンター: 会計の前の 3 種類（会計伝票・精算伝票・概算伝票）・会計のあとの精算伝票・領収書・レジ締め伝票・設定・別店舗の拒否・印刷データ。"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from rest_framework.test import APITestCase

from apps.catalog.models import CourseExtensionOption, Product
from apps.cash.models import BusinessDay
from apps.core.models import AuditLog
from apps.core.testing import client_for, make_store, standard_fixture
from apps.printing.models import PrinterConfig
from apps.printing.slip import Cell, Slip, pair_lines, plain_lines, to_epos_xml, width
from apps.sales.models import Checkout, ReceiptIssue
from apps.sales.services import per_person_amount


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


def texts(slip: dict) -> str:
    """伝票の文字（1 行ずつ。列の行はセルの文字を空白でつなぐ。絵の伝票は描く文字を 1 つずつ）。"""
    out = [op["text"] for op in (slip.get("canvas") or {}).get("ops", []) if op["op"] == "text"]
    for r in slip["rows"]:
        if r["kind"] == "cols":
            out.append(" ".join(c["text"] for c in r["cells"] if c["text"]))
        else:
            out.append(f"{r['left']} {r['right']}".strip())
    return "\n".join(out)


def to_slip(d: dict) -> Slip:
    """API が返した伝票（dict）を Slip に戻す（桁数の確認用）。"""
    from apps.printing.slip import Row

    rows = [Row(**{**r, "cells": [Cell(**c) for c in r["cells"]]}) for r in d["rows"]]
    return Slip(kind=d["kind"], title=d["title"], columns=d["columns"], rows=rows)


class PrintBase(APITestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.c = client_for(self.fx.users["manager"], self.store)
        CourseExtensionOption.objects.create(course=self.fx.hourly, minutes=30, price=Decimal(2000), sort_order=1)
        CourseExtensionOption.objects.create(course=self.fx.hourly, minutes=60, price=Decimal(3500), sort_order=2)

    def open_visit(self, guests=2, course=None, beers=1):
        course = course or self.fx.hourly
        r = self.c.post("/api/visits", {"table_id": self.fx.tables[0].id, "entries": [{"guest_count": guests, "course_id": course.id}]}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        v = r.json()
        if beers:
            r = self.c.post(f"/api/visits/{v['id']}/lines", {"kind": "product", "product_id": self.fx.products["beer"].id, "quantity": beers}, format="json", **key())
            self.assertEqual(r.status_code, 201, r.content)
        return v

    def checkout(self, visit_id, payments):
        r = self.c.post(f"/api/visits/{visit_id}/checkouts", {"payments": payments}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()


class EstimateTests(PrintBase):
    def test_tiers_now_and_each_extension_option(self):
        v = self.open_visit()  # セット 2,500×2 + ビール 800 = 5,800（内税・サービス料なし）
        r = self.c.get(f"/api/visits/{v['id']}/print/estimate")
        self.assertEqual(r.status_code, 200, r.content)
        tiers = r.json()["tiers"]
        self.assertEqual([t["minutes"] for t in tiers], [0, 30, 60])
        self.assertEqual([Decimal(t["total"]) for t in tiers], [Decimal(5800), Decimal(9800), Decimal(12800)])
        end0 = datetime.fromisoformat(tiers[0]["planned_end_at"])
        self.assertEqual(datetime.fromisoformat(tiers[1]["planned_end_at"]) - end0, timedelta(minutes=30))
        self.assertEqual(datetime.fromisoformat(tiers[2]["planned_end_at"]) - end0, timedelta(minutes=60))
        body = texts(r.json()["slip"])
        for s in ("概算伝票", "現在のお会計", "30分延長", "60分延長", "請求金額 ¥9,800", "入店時刻:", "終了時刻:", "人数: 2名"):
            self.assertIn(s, body)
        # お一人様 = 合計 ÷ 在席の人数（サーバーが計算して返す）
        self.assertEqual([Decimal(t["per_person"]) for t in tiers], [Decimal(2900), Decimal(4900), Decimal(6400)])
        self.assertIn("お一人様: ¥2,900", body)
        # 見積は何も記録しない
        self.assertEqual(Checkout.objects.count(), 0)

    def test_estimate_slip_shows_designations_and_tags(self):
        """伝票の下に、指名・同伴などを付けたキャストとタグを出す（[同伴] cast1）。"""
        from apps.sales.models import Tag

        v = self.open_visit()
        cast1, cast2 = self.fx.employees["cast1"], self.fx.employees["cast2"]
        for kind, emp in (("douhan", cast1), ("nomination", cast2)):
            r = self.c.post(f"/api/visits/{v['id']}/lines", {"kind": kind, "employee_id": emp.id}, format="json", **key())
            self.assertEqual(r.status_code, 201, r.content)
        tag = Tag.objects.create(store=self.store, name="ご新規")
        self.assertEqual(self.c.put(f"/api/visits/{v['id']}/tags", {"tag_ids": [tag.id]}, format="json").status_code, 200)
        body = texts(self.c.get(f"/api/visits/{v['id']}/print/estimate").json()["slip"])
        self.assertIn("[同伴] cast1", body)
        self.assertIn("[本指名] cast2", body)
        self.assertIn("[ご新規]", body)

    def test_extension_tier_equals_total_after_real_extension(self):
        """サービス料・税の計算は会計と同じ（延長したあとの見積と一致する）。"""
        st = self.fx.settings
        st.service_charge_enabled = True
        st.service_charge_rate = Decimal("20")
        st.save()
        v = self.open_visit(guests=3, beers=2)
        tiers = self.c.get(f"/api/visits/{v['id']}/print/estimate").json()["tiers"]
        entry_id = self.c.get(f"/api/visits/{v['id']}").json()["course_entries"][0]["id"]
        opt30 = CourseExtensionOption.objects.get(course=self.fx.hourly, minutes=30)
        r = self.c.post(f"/api/visits/{v['id']}/course-entries/{entry_id}/extend", {"option_id": opt30.id}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Decimal(r.json()["quote"]["total"]), Decimal(tiers[1]["total"]))

    def test_two_sets_extend_together_and_are_named(self):
        """途中から合流したお客様のセットも、同じ分数の候補があれば一緒に延長した金額。セットが 1 つのときは名前を出さない。"""
        v = self.open_visit(beers=0)  # セット 2,500×2 = 5,000
        one = self.c.get(f"/api/visits/{v['id']}/print/estimate").json()["tiers"]
        self.assertEqual(one[1]["extended_entries"], [])
        r = self.c.post(f"/api/visits/{v['id']}/course-entries", {"guest_count": 1, "course_id": self.fx.hourly.id}, format="json", **key())
        self.assertIn(r.status_code, (200, 201), r.content)
        tiers = self.c.get(f"/api/visits/{v['id']}/print/estimate").json()["tiers"]
        # いま 2,500×3 = 7,500。30 分延長: 2,000×2 + 2,000×1 を足す
        self.assertEqual([Decimal(t["total"]) for t in tiers[:2]], [Decimal(7500), Decimal(13500)])
        self.assertEqual(len(tiers[1]["extended_entries"]), 2)

    def test_payment_method_rates_show_cash_and_card(self):
        st = self.fx.settings
        st.service_charge_enabled = True
        st.service_charge_rate = Decimal("20")
        st.service_charge_rate_card = Decimal("25")
        st.save()
        v = self.open_visit()
        r = self.c.get(f"/api/visits/{v['id']}/print/estimate").json()
        bm = r["tiers"][0]["by_method"]
        self.assertGreater(Decimal(bm["card"]), Decimal(bm["cash"]))
        self.assertIn("カードでのお支払い", texts(r["slip"]))

    def test_unlimited_course_has_only_now(self):
        v = self.open_visit(course=self.fx.unlimited)
        tiers = self.c.get(f"/api/visits/{v['id']}/print/estimate").json()["tiers"]
        self.assertEqual([t["minutes"] for t in tiers], [0])

    def test_course_without_options_uses_saved_extension(self):
        CourseExtensionOption.objects.all().delete()
        v = self.open_visit()
        tiers = self.c.get(f"/api/visits/{v['id']}/print/estimate").json()["tiers"]
        self.assertEqual([(t["minutes"], Decimal(t["total"])) for t in tiers], [(0, Decimal(5800)), (60, Decimal(10800))])

    def test_printable_follows_printer_settings(self):
        v = self.open_visit()
        self.assertFalse(self.c.get(f"/api/visits/{v['id']}/print/estimate").json()["printable"])
        PrinterConfig.objects.update_or_create(store=self.store, defaults={"enabled": True, "print_estimate": True})
        r = self.c.get(f"/api/visits/{v['id']}/print/estimate").json()
        self.assertTrue(r["printable"])
        self.assertTrue(r["epos_xml"].startswith('<epos-print xmlns="http://www.epson-pos.com/schemas/2011/03/epos-print">'))
        self.assertIn('<text lang="ja"', r["epos_xml"])
        self.assertIn('<cut type="feed"/>', r["epos_xml"])
        PrinterConfig.objects.filter(store=self.store).update(print_estimate=False)
        self.assertFalse(self.c.get(f"/api/visits/{v['id']}/print/estimate").json()["printable"])

    def test_closed_visit_is_refused(self):
        v = self.open_visit()
        self.checkout(v["id"], [{"method": "cash", "amount": "5800", "tendered": "10000"}])
        self.assertEqual(self.c.get(f"/api/visits/{v['id']}/print/estimate").status_code, 409)


class BillTests(PrintBase):
    """会計伝票（会計の前。区切りごとの合計だけ）。"""

    def service(self, rate="20"):
        st = self.fx.settings
        st.service_charge_enabled = True
        st.service_charge_rate = Decimal(rate)
        st.save()

    def test_bill_shows_section_totals_and_per_person(self):
        self.service()
        PrinterConfig.objects.create(store=self.store, enabled=True, shop_name="NOXIA 本店", address1="大阪府テスト市 1-2-3")
        v = self.open_visit(guests=3, beers=2)  # セット 2,500×3 + ビール 800×2 = 9,100、サービス料 20% = 1,820、合計 10,920
        r = self.c.get(f"/api/visits/{v['id']}/print/bill")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertEqual((d["slip"]["kind"], d["slip"]["title"], d["printable"]), ("bill", "会計伝票", True))
        body = texts(d["slip"])
        for s in ("NOXIA 本店", "大阪府テスト市 1-2-3", "会計伝票", "印字 :", "テーブル : 1卓 人数: 3名", "来店 :",
                  "x  3 ¥7,500", "x  2 ¥1,600", "小計 ¥9,100", "サービス料（20%） ¥1,820", "合計 ¥10,920", "お一人様 ¥3,640"):
            self.assertIn(s, body)
        self.assertEqual([r_["left"] for r_ in d["slip"]["rows"] if r_["kind"] == "section"], ["セット", "注文"])
        # かんたんな伝票なので、明細の名前は出さない
        self.assertNotIn("ビール", body)
        # 合計は卓詳細・明細の画面（見積）と同じ金額。見るだけで何も記録しない
        self.assertEqual(Decimal(self.c.get(f"/api/visits/{v['id']}").json()["quote"]["total"]), Decimal(10920))
        self.assertEqual(Checkout.objects.count(), 0)
        self.assertIn("\\10,920", d["epos_xml"])

    def test_per_person_rounds_up_and_uses_present_guests(self):
        self.assertEqual(per_person_amount(Decimal(10000), 3), Decimal(3334))
        self.assertEqual(per_person_amount(Decimal(24600), 3), Decimal(8200))
        self.assertEqual(per_person_amount(Decimal(9000), 0), Decimal(9000))
        # 途中で 1 人帰った伝票: 在席の人数で割り、来店の人数も出す
        r = self.c.post("/api/visits", {"table_id": self.fx.tables[1].id, "entries": [{"guest_count": 3, "course_id": self.fx.hourly.id}],
                                        "guests": [{"entry_index": 0}, {"entry_index": 0}, {"entry_index": 0}]}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        v = r.json()
        self.assertEqual(self.c.post(f"/api/visits/{v['id']}/guests/{v['guests'][0]['id']}/leave", {}, format="json", **key()).status_code, 200)
        body = texts(self.c.get(f"/api/visits/{v['id']}/print/bill").json()["slip"])
        self.assertIn("人数: 2名（来店 3名）", body)
        self.assertIn("合計 ¥7,500", body)
        self.assertIn("お一人様 ¥3,750", body)

    def test_discount_tax_excluded_and_method_rates(self):
        """値引き・税抜の店の消費税・支払方法で金額が変わる店の現金／カードは、見積の値をそのまま並べる。"""
        st = self.fx.settings
        st.prices_include_tax = False
        st.service_charge_enabled = True
        st.service_charge_rate = Decimal("20")
        st.service_charge_rate_card = Decimal("25")
        st.card_fee_rate = Decimal("10")
        st.save()
        v = self.open_visit()
        self.c.post(f"/api/visits/{v['id']}/lines/batch", {"items": [{"kind": "discount", "amount": "800", "reason": "常連"}]}, format="json", **key())
        q = self.c.get(f"/api/visits/{v['id']}").json()["quote"]
        for kind in ("bill", "statement"):
            body = texts(self.c.get(f"/api/visits/{v['id']}/print/{kind}").json()["slip"])
            for s in (f"小計 ¥{int(Decimal(q['subtotal'])):,}", "値引き -¥800", f"サービス料（標準 20%） ¥{int(Decimal(q['service_charge'])):,}",
                      f"消費税 ¥{int(Decimal(q['tax_total'])):,}", f"合計 ¥{int(Decimal(q['total'])):,}",
                      f"現金でのお支払い ¥{int(Decimal(q['by_method']['cash']['total'])):,}",
                      f"カードでのお支払い ¥{int(Decimal(q['by_method']['card']['total'])):,}", "カード手数料 10% を含みます"):
                self.assertIn(s, body, kind)

    def test_partial_checkout_lines_are_left_out(self):
        v = self.open_visit(beers=2)
        beer = next(ln for ln in self.c.get(f"/api/visits/{v['id']}").json()["lines"] if ln["line_type"] == "product")
        r = self.c.post(f"/api/visits/{v['id']}/checkouts", {"line_ids": [beer["id"]], "payments": [{"method": "cash", "amount": "1600", "tendered": "2000"}]}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        body = texts(self.c.get(f"/api/visits/{v['id']}/print/bill").json()["slip"])
        self.assertIn("合計 ¥5,000", body)
        self.assertIn("会計済みの明細は含みません", body)

    def test_closed_visit_and_printer_flags(self):
        v = self.open_visit()
        PrinterConfig.objects.create(store=self.store, enabled=True, print_bill=False)
        self.assertFalse(self.c.get(f"/api/visits/{v['id']}/print/bill").json()["printable"])
        self.assertTrue(self.c.get(f"/api/visits/{v['id']}/print/statement").json()["printable"])
        PrinterConfig.objects.filter(store=self.store).update(print_bill=True, print_statement=False)
        self.assertTrue(self.c.get(f"/api/visits/{v['id']}/print/bill").json()["printable"])
        self.assertFalse(self.c.get(f"/api/visits/{v['id']}/print/statement").json()["printable"])
        # キャスト（ホールの操作の権限なし）には出さない
        cast = client_for(self.fx.users["cast"], self.store)
        self.assertEqual(cast.get(f"/api/visits/{v['id']}/print/bill").status_code, 403)
        self.assertEqual(cast.get(f"/api/visits/{v['id']}/print/statement").status_code, 403)
        self.checkout(v["id"], [{"method": "cash", "amount": "5800", "tendered": "10000"}])
        self.assertEqual(self.c.get(f"/api/visits/{v['id']}/print/bill").status_code, 409)
        self.assertEqual(self.c.get(f"/api/visits/{v['id']}/print/statement").status_code, 409)


class StatementTests(PrintBase):
    """精算伝票（会計の前。誰に何がいくつ付いたかまで出す）。"""

    def add(self, visit_id, **item):
        r = self.c.post(f"/api/visits/{visit_id}/lines", item, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)

    def test_statement_groups_lines_and_shows_casts(self):
        st = self.fx.settings
        st.service_charge_enabled = True
        st.service_charge_rate = Decimal("20")
        st.save()
        v = self.open_visit(guests=3, beers=0)  # セット 2,500×3 = 7,500
        cast1, cast2 = self.fx.employees["cast1"], self.fx.employees["cast2"]
        drink = self.fx.products["cast_drink"].id  # 1,500
        self.add(v["id"], kind="product", product_id=drink, quantity=2, back_targets=[{"employee_id": cast1.id}])
        self.add(v["id"], kind="product", product_id=drink, quantity=3, back_targets=[{"employee_id": cast1.id}])
        self.add(v["id"], kind="product", product_id=drink, quantity=5, back_targets=[{"employee_id": cast2.id}])
        self.add(v["id"], kind="product", product_id=drink, quantity=1,
                 back_targets=[{"employee_id": cast1.id, "share_value": 50}, {"employee_id": cast2.id, "share_value": 50}])
        self.add(v["id"], kind="product", product_id=self.fx.products["beer"].id, quantity=2)
        self.add(v["id"], kind="nomination", employee_id=cast1.id)
        r = self.c.get(f"/api/visits/{v['id']}/print/statement")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertEqual((d["slip"]["kind"], d["slip"]["title"]), ("statement", "精算伝票"))
        self.assertEqual([r_["left"] for r_ in d["slip"]["rows"] if r_["kind"] == "section"], ["セット", "指名・同伴", "注文"])
        body = texts(d["slip"])
        # 注文 16,500 + ビール 1,600 + セット 7,500 + 指名 1,000 = 26,600、サービス料 20% = 5,320
        for s in (
            f"店舗名 : {self.store.name}", "テーブル : 1卓 人数: 3名",
            "飲み放題・1時間 @2,500 x  3 ¥7,500",        # セットは 1 人 1 行の明細を 1 行にまとめる
            "指名料（cast1） @1,000 x  1 ¥1,000",
            "キャストドリンク @1,500", "cast1 x  5 ¥7,500", "cast2 x  5 ¥7,500", "cast1・cast2 x  1 ¥1,500",  # 誰にいくつ・いくら
            "ビール @800 x  2 ¥1,600",                   # キャストを付けていない商品は 1 行
            "x 13 ¥18,100",                              # 注文の合計
            "小計 ¥26,600", "サービス料（20%） ¥5,320", "合計 ¥31,920", "(10%対象 ¥31,920)", "(内消費税 ¥2,901)",
        ):
            self.assertIn(s, body)
        self.assertNotIn("お一人様", body)
        self.assertEqual(Decimal(self.c.get(f"/api/visits/{v['id']}").json()["quote"]["total"]), Decimal(31920))
        self.assertEqual(Checkout.objects.count(), 0)

    def test_discounted_product_is_its_own_row(self):
        v = self.open_visit(beers=1)
        r = self.c.post(f"/api/visits/{v['id']}/lines/batch", {"items": [
            {"kind": "product", "product_id": self.fx.products["beer"].id, "quantity": 2, "discount": 300, "discount_reason": "サービス"},
        ]}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        body = texts(self.c.get(f"/api/visits/{v['id']}/print/statement").json()["slip"])
        self.assertIn("ビール @800 x  1 ¥800", body)            # 値引きしていない分
        self.assertIn("ビール（値引き） @500 x  2 ¥1,000", body)  # 値引きした分は単価が値引き後

    def test_cast_and_no_cast_in_same_product(self):
        v = self.open_visit(beers=1)
        self.add(v["id"], kind="product", product_id=self.fx.products["beer"].id, quantity=2, back_targets=[{"employee_id": self.fx.employees["cast1"].id}])
        body = texts(self.c.get(f"/api/visits/{v['id']}/print/statement").json()["slip"])
        self.assertIn("ビール @800", body)
        self.assertIn("（指定なし） x  1 ¥800", body)
        self.assertIn("cast1 x  2 ¥1,600", body)

    def test_all_three_fit_both_paper_widths(self):
        """80mm（48 桁）・58mm（35 桁）のどちらでも、どの行も紙の幅からはみ出さない。"""
        v = self.open_visit(guests=3, beers=2)
        cast1 = self.fx.employees["cast1"]
        self.add(v["id"], kind="product", product_id=self.fx.products["champagne"].id, quantity=12, back_targets=[{"employee_id": cast1.id}])
        self.add(v["id"], kind="douhan", employee_id=cast1.id)
        for paper, columns in ((80, 48), (58, 35)):
            PrinterConfig.objects.update_or_create(store=self.store, defaults={"enabled": True, "paper_width": paper})
            for kind in ("bill", "statement", "estimate"):
                d = self.c.get(f"/api/visits/{v['id']}/print/{kind}").json()
                self.assertEqual(d["slip"]["columns"], columns)
                slip = to_slip(d["slip"])
                # 倍角の行（題・合計）は半分の桁で数える
                for row, lines in ((r_, plain_lines(Slip(kind="t", title="t", columns=columns, rows=[r_]))) for r_ in slip.rows):
                    limit = columns // (2 if row.size == 2 else 1)
                    self.assertTrue(all(width(ln) <= limit for ln in lines), (kind, paper, lines))
                for row in slip.rows:
                    if row.kind == "cols":
                        self.assertLessEqual(sum(c.width for c in row.cells), columns, (kind, paper, row))


class ReceiptTests(PrintBase):
    """会計のあとの精算伝票（これまでの「レシート」）。会計の前の精算伝票の形に、入金内訳が付く。"""

    def test_receipt_prints_confirmed_amounts(self):
        PrinterConfig.objects.create(store=self.store, enabled=True, shop_name="NOXIA 本店", address1="大阪府テスト市 1-2-3", phone="06-0000-0000",
                                     invoice_number="T1234567890123", receipt_message="またのお越しを")
        v = self.open_visit()
        co = self.checkout(v["id"], [{"method": "cash", "amount": "5800", "tendered": "10000"}])
        r = self.c.get(f"/api/checkouts/{co['id']}/print/receipt")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertEqual((d["slip"]["kind"], d["slip"]["title"], d["printable"]), ("receipt", "精算伝票", True))
        self.assertEqual([r_["left"] for r_ in d["slip"]["rows"] if r_["kind"] == "section"], ["セット", "注文", "入金内訳"])
        body = texts(d["slip"])
        for s in ("精算伝票", "店舗名 : NOXIA 本店", "テーブル : 1卓 人数: 2名", "来店 :", "会計 :",
                  "飲み放題・1時間 @2,500 x  2 ¥5,000", "ビール @800 x  1 ¥800", "小計 ¥5,800", "合計 ¥5,800", "(10%対象 ¥5,800)", "(内消費税 ¥527)",
                  "現金 ¥5,800", "お預かり ¥10,000", "お釣り ¥4,200", "大阪府テスト市 1-2-3", "TEL 06-0000-0000", "登録番号 T1234567890123", "またのお越しを"):
            self.assertIn(s, body)
        # 入金内訳は合計のあと。伝票 ID と会計 ID を最後に出す
        self.assertLess(body.index("合計 ¥5,800"), body.index("入金内訳"))
        pub = Checkout.objects.get(id=co["id"])
        self.assertIn(f"伝票 {pub.visit.public_id[:4]}-{pub.visit.public_id[4:]}  会計 {pub.public_id[:4]}-{pub.public_id[4:]}", body)

    def test_receipt_shows_casts_like_the_statement(self):
        """会計の前の精算伝票と同じく、商品は付けたキャストごとの数量・金額を出す。取消済みの会計にはその印が付く。"""
        v = self.open_visit(guests=3, beers=0)
        cast1, cast2 = self.fx.employees["cast1"], self.fx.employees["cast2"]
        drink = self.fx.products["cast_drink"].id
        for emp, qty in ((cast1, 5), (cast2, 3)):
            r = self.c.post(f"/api/visits/{v['id']}/lines", {"kind": "product", "product_id": drink, "quantity": qty, "back_targets": [{"employee_id": emp.id}]}, format="json", **key())
            self.assertEqual(r.status_code, 201, r.content)
        before = texts(self.c.get(f"/api/visits/{v['id']}/print/statement").json()["slip"])
        co = self.checkout(v["id"], [{"method": "card", "amount": "19500"}])
        body = texts(self.c.get(f"/api/checkouts/{co['id']}/print/receipt").json()["slip"])
        for s in ("飲み放題・1時間 @2,500 x  3 ¥7,500", "キャストドリンク @1,500", "cast1 x  5 ¥7,500", "cast2 x  3 ¥4,500", "x  8 ¥12,000", "合計 ¥19,500", "カード ¥19,500"):
            self.assertIn(s, body)
            if not s.startswith("カード"):
                self.assertIn(s, before)  # 会計の前の精算伝票と同じ行
        self.assertNotIn("取消済み", body)
        Checkout.objects.filter(id=co["id"]).update(status="voided")
        self.assertIn("＊＊ 取消済みの会計 ＊＊", texts(self.c.get(f"/api/checkouts/{co['id']}/print/receipt").json()["slip"]))

    def test_receipt_fits_both_paper_widths(self):
        v = self.open_visit(guests=3, beers=2)
        self.c.post(f"/api/visits/{v['id']}/lines", {"kind": "product", "product_id": self.fx.products["champagne"].id, "quantity": 12,
                                                      "back_targets": [{"employee_id": self.fx.employees["cast1"].id}]}, format="json", **key())
        q = self.c.get(f"/api/visits/{v['id']}").json()["quote"]
        co = self.checkout(v["id"], [{"method": "cash", "amount": q["total"], "tendered": q["total"]}])
        for paper, columns in ((80, 48), (58, 35)):
            PrinterConfig.objects.update_or_create(store=self.store, defaults={"enabled": True, "paper_width": paper})
            slip = to_slip(self.c.get(f"/api/checkouts/{co['id']}/print/receipt").json()["slip"])
            for row in slip.rows:
                limit = columns // (2 if row.size == 2 else 1)
                self.assertTrue(all(width(ln) <= limit for ln in plain_lines(Slip(kind="t", title="t", columns=columns, rows=[row]))), (paper, row))

    def test_receipt_shows_discount_service_and_card(self):
        st = self.fx.settings
        st.service_charge_enabled = True
        st.service_charge_rate = Decimal("10")
        st.save()
        v = self.open_visit()
        self.c.post(f"/api/visits/{v['id']}/lines/batch", {"items": [{"kind": "discount", "amount": "800", "reason": "常連"}]}, format="json", **key())
        q = self.c.post(f"/api/visits/{v['id']}/quote", {"method": "card"}, format="json").json()
        co = self.checkout(v["id"], [{"method": "card", "amount": q["total"]}])
        body = texts(self.c.get(f"/api/checkouts/{co['id']}/print/receipt").json()["slip"])
        self.assertIn("値引き -¥800", body)
        self.assertIn("サービス料（10%）", body)
        self.assertIn(f"カード ¥{int(Decimal(q['total'])):,}", body)


class RyoshushoTests(PrintBase):
    def test_issue_and_reissue(self):
        PrinterConfig.objects.create(store=self.store, enabled=True)
        v = self.open_visit()
        co = self.checkout(v["id"], [{"method": "cash", "amount": "5800", "tendered": "6000"}])
        r = self.c.post(f"/api/checkouts/{co['id']}/print/ryoshusho", {"addressee": "株式会社テスト"}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertFalse(d["issued_before"])
        # 横型の領収書は絵で持つ（文字の行は無い。プリンターへ渡す画像はブラウザが作るので、サーバーの XML は空）
        self.assertEqual((d["slip"]["rows"], d["epos_xml"]), ([], ""))
        canvas = d["slip"]["canvas"]
        self.assertEqual((canvas["width"], canvas["height"]), (1200, 576))
        body = texts(d["slip"]).split("\n")
        co_id = Checkout.objects.get(id=co["id"]).public_id
        for s in ("領収書", "株式会社テスト", "様", "No.", f"{co_id[:4]}-{co_id[4:]}", "¥ 5,800.-", "但", "お飲食代として", "上記正に領収いたしました",
                  "収 入", "印 紙", "10%対象", "¥5,800", "内消費税", "(¥527)", "現金", "カード", "¥0", self.store.name):
            self.assertTrue(any(s in t for t in body), (s, body))
        self.assertNotIn("（再発行）", body)
        # 収入印紙を貼る枠（破線の四角）と、二重線の枠がある。描く位置はすべて紙の中
        self.assertTrue(any(op["op"] == "rect" and op["dash"] and not op["fill"] for op in canvas["ops"]))
        self.assertEqual(sum(1 for op in canvas["ops"] if op["op"] == "rect" and not op["dash"] and not op["fill"]), 2)
        for op in canvas["ops"]:
            xs = [op.get("x"), op.get("x1"), op.get("x2")] + [p[0] for p in op.get("points", [])] + ([op["x"] + op["w"]] if op["op"] == "rect" else [])
            ys = [op.get("y"), op.get("y1"), op.get("y2")] + [p[1] for p in op.get("points", [])] + ([op["y"] + op["h"]] if op["op"] == "rect" else [])
            self.assertTrue(all(0 <= v <= 1200 for v in xs if v is not None), op)
            self.assertTrue(all(0 <= v <= 576 for v in ys if v is not None), op)
        self.assertEqual(AuditLog.objects.filter(action="print.ryoshusho", target_id=str(co["id"])).count(), 1)
        # 発行すると、売上・会計履歴の「発行済」と同じ記録（印刷）が付く
        issue = ReceiptIssue.objects.get(checkout_id=co["id"])
        self.assertEqual((issue.method, issue.amount, issue.addressee, issue.proviso, issue.reissue), ("printed", Decimal("5800"), "株式会社テスト", "お飲食代として", False))
        r2 = self.c.post(f"/api/checkouts/{co['id']}/print/ryoshusho", {"addressee": "株式会社テスト", "proviso": "ご宴会代として"}, format="json", **key())
        self.assertTrue(r2.json()["issued_before"])
        self.assertIn("（再発行）", texts(r2.json()["slip"]))
        self.assertIn("ご宴会代として", texts(r2.json()["slip"]))
        self.assertEqual(list(ReceiptIssue.objects.filter(checkout_id=co["id"]).values_list("reissue", flat=True)), [False, True])
        row = next(c for c in self.c.get("/api/sales/history").json()["checkouts"] if c["id"] == co["id"])
        self.assertEqual([(x["method_label"], x["reissue"]) for x in row["receipt_issues"]], [("印刷", False), ("印刷", True)])

    def test_preview_does_not_record_and_handwritten_counts(self):
        PrinterConfig.objects.create(store=self.store, enabled=True)
        v = self.open_visit()
        co = self.checkout(v["id"], [{"method": "cash", "amount": "5800", "tendered": "6000"}])
        # 下見（GET）では記録しない
        self.assertFalse(self.c.get(f"/api/checkouts/{co['id']}/print/ryoshusho").json()["issued_before"])
        self.assertFalse(ReceiptIssue.objects.exists())
        # 手書きで渡した記録があれば、印刷は「再発行」
        self.assertEqual(self.c.post(f"/api/checkouts/{co['id']}/receipt-issues", {}, format="json", **key()).status_code, 201)
        self.assertTrue(self.c.get(f"/api/checkouts/{co['id']}/print/ryoshusho").json()["issued_before"])
        r = self.c.post(f"/api/checkouts/{co['id']}/print/ryoshusho", {}, format="json", **key())
        self.assertIn("（再発行）", texts(r.json()["slip"]))
        # 打ち間違いとして取り消した記録は数えない
        for i in ReceiptIssue.objects.filter(checkout_id=co["id"]):
            self.assertEqual(self.c.post(f"/api/receipt-issues/{i.id}/cancel", {}, format="json", **key()).status_code, 200)
        self.assertFalse(self.c.get(f"/api/checkouts/{co['id']}/print/ryoshusho").json()["issued_before"])

    def test_receivable_is_excluded_and_stamp_box_is_always_there(self):
        """領収額に未収は入れない。収入印紙を貼る枠は、金額にかかわらずいつも出す（以前の「○円以上のとき」の設定は使わない）。"""
        PrinterConfig.objects.create(store=self.store, enabled=True, stamp_box_from=Decimal(50000), address1="大阪府テスト市 1-2-3", phone="06-0000-0000", invoice_number="T1234567890123")
        v = self.open_visit()
        co = self.checkout(v["id"], [{"method": "cash", "amount": "3800", "tendered": "3800"}, {"method": "receivable", "amount": "2000", "debtor_name": "山田"}])
        body = texts(self.c.get(f"/api/checkouts/{co['id']}/print/ryoshusho").json()["slip"])
        for s in ("¥ 3,800.-", "後日のお支払い（未収）¥2,000 は含みません", "収 入", "印 紙", "大阪府テスト市 1-2-3", "TEL 06-0000-0000", "登録番号 T1234567890123"):
            self.assertIn(s, body)

    def test_blank_addressee_and_card_split(self):
        """宛名が空なら手書き用に線だけ（「様」は出す）。現金＋カードはそれぞれの金額を出す。"""
        v = self.open_visit()
        co = self.checkout(v["id"], [{"method": "cash", "amount": "800", "tendered": "1000"}, {"method": "card", "amount": "5000"}])
        d = self.c.get(f"/api/checkouts/{co['id']}/print/ryoshusho").json()
        ops = [op for op in d["slip"]["canvas"]["ops"] if op["op"] == "text"]
        body = [op["text"] for op in ops]
        self.assertIn("様", body)
        self.assertIn("¥ 5,800.-", body)
        by_label = {ops[i]["text"]: ops[i + 1]["text"] for i in range(len(ops) - 1)}
        self.assertEqual((by_label["現金"], by_label["カード"]), ("¥800", "¥5,000"))
        # 宛名の文字は描かない（「領収書」の次が「様」）
        self.assertEqual(body[body.index("領収書") + 1], "様")

    def test_works_without_printer(self):
        """プリンターを使わない店（設定なし・既定）でも、会計のあとのレシートと領収書は画面で見られる（printable=false、何も記録しない）。"""
        self.assertFalse(PrinterConfig.objects.filter(store=self.store).exists())
        v = self.open_visit()
        co = self.checkout(v["id"], [{"method": "cash", "amount": "5800", "tendered": "6000"}])
        for path in ("receipt", "ryoshusho"):
            r = self.c.get(f"/api/checkouts/{co['id']}/print/{path}")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertFalse(r.json()["printable"], path)
        self.assertIn("¥ 5,800.-", texts(self.c.get(f"/api/checkouts/{co['id']}/print/ryoshusho").json()["slip"]))
        self.assertFalse(ReceiptIssue.objects.exists())

    def test_visit_checkouts_carry_receipt_amount(self):
        """卓詳細（会計済み）の会計にも領収額（現金＋カード。未収は含めない）が付く。0 の会計は画面で領収書を押せなくする。"""
        v = self.open_visit()
        r = self.c.post(f"/api/visits/{v['id']}/checkouts", {"line_ids": [self.c.get(f"/api/visits/{v['id']}").json()["lines"][-1]["id"]],
                        "payments": [{"method": "receivable", "amount": "800", "debtor_name": "山田"}]}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Decimal(r.json()["receipt_amount"]), Decimal(0))
        co = self.checkout(v["id"], [{"method": "cash", "amount": "1000", "tendered": "1000"}, {"method": "card", "amount": "4000"}])
        self.assertEqual(Decimal(co["receipt_amount"]), Decimal(5000))
        brief = {c["id"]: Decimal(c["receipt_amount"]) for c in self.c.get(f"/api/visits/{v['id']}").json()["checkouts"]}
        self.assertEqual(brief, {r.json()["id"]: Decimal(0), co["id"]: Decimal(5000)})

    def test_refused_for_voided_or_receivable_only(self):
        v = self.open_visit()
        co = self.checkout(v["id"], [{"method": "receivable", "amount": "5800", "debtor_name": "山田"}])
        self.assertEqual(self.c.post(f"/api/checkouts/{co['id']}/print/ryoshusho", {}, format="json", **key()).status_code, 400)
        Checkout.objects.filter(id=co["id"]).update(status="voided")
        self.assertEqual(self.c.get(f"/api/checkouts/{co['id']}/print/ryoshusho").status_code, 409)


class RyoshushoSplitTests(PrintBase):
    """領収書を日付なしで出す・人数などで割って何枚かに分ける。"""

    def url(self, co):
        return f"/api/checkouts/{co['id']}/print/ryoshusho"

    def labels(self, slip: dict) -> dict:
        """左下の「見出し: 金額」（見出しのすぐ後ろに描く文字が金額）。"""
        t = texts(slip).split("\n")
        return {t[i]: Decimal("".join(ch for ch in t[i + 1] if ch.isdigit()) or 0) for i in range(len(t) - 1)}

    def test_no_date_leaves_blank_and_is_recorded(self):
        v = self.open_visit()
        co = self.checkout(v["id"], [{"method": "cash", "amount": "5800", "tendered": "6000"}])
        day = Checkout.objects.get(id=co["id"]).business_date
        printed = f"{day.year}年{day.month}月{day.day}日"
        # 何も指定しなければ、これまでどおり日付あり
        self.assertIn(printed, texts(self.c.get(self.url(co)).json()["slip"]))
        d = self.c.get(self.url(co) + "?no_date=1").json()
        body = texts(d["slip"])
        self.assertTrue(d["no_date"])
        self.assertNotIn(printed, body)
        self.assertNotIn(str(day.year), body)
        self.assertRegex(body, r"　年　+月　+日　上記正に領収いたしました")
        self.assertFalse(ReceiptIssue.objects.exists())
        r = self.c.post(self.url(co), {"no_date": True}, format="json", **key())
        self.assertNotIn(printed, texts(r.json()["slip"]))
        issue = ReceiptIssue.objects.get(checkout_id=co["id"])
        self.assertEqual((issue.date_blank, issue.split_count, issue.amount), (True, 1, Decimal(5800)))
        self.assertEqual(AuditLog.objects.get(action="print.ryoshusho").changes["date_blank"], True)

    def test_split_by_people(self):
        v = self.open_visit(guests=4, beers=1)  # 2,500 × 4 + 800 = 10,800
        co = self.checkout(v["id"], [{"method": "cash", "amount": "10800", "tendered": "10800"}])
        self.assertEqual(self.c.get(self.url(co)).json()["people"], 4)
        r = self.c.post(self.url(co), {"split": 4, "addressee": "株式会社テスト"}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertEqual(d["amounts"], ["2700"] * 4)
        self.assertEqual(len(d["slips"]), 4)
        self.assertEqual(d["slips"][0], d["slip"])
        pub = Checkout.objects.get(id=co["id"]).public_id
        for i, slip in enumerate(d["slips"], 1):
            body = texts(slip)
            for s in ("¥ 2,700.-", f"No.{pub[:4]}-{pub[4:]}-{i}", "株式会社テスト", "収 入"):
                self.assertIn(s, body)
            self.assertNotIn("（再発行）", body)  # 分けた 2 枚目以降は再発行ではない
        # 記録は 1 回分（全部の合計と枚数）。もう一度出すと再発行
        issue = ReceiptIssue.objects.get(checkout_id=co["id"])
        self.assertEqual((issue.amount, issue.split_count, issue.date_blank), (Decimal(10800), 4, False))
        again = self.c.post(self.url(co), {"split": 4, "no_date": True}, format="json", **key()).json()
        self.assertTrue(all("（再発行）" in texts(s) for s in again["slips"]))
        row = next(c for c in self.c.get("/api/sales/history").json()["checkouts"] if c["id"] == co["id"])
        self.assertEqual([(x["split_count"], x["date_blank"]) for x in row["receipt_issues"]], [(4, False), (4, True)])

    def test_uneven_split_adds_back_to_the_original(self):
        """割り切れない金額・現金＋カード・8% と 10% の混在でも、全部の枚の合計が元の金額に戻る。"""
        v = self.open_visit(guests=3, beers=1)
        r = self.c.post(f"/api/visits/{v['id']}/lines", {"kind": "product", "product_id": self.fx.products["food"].id, "quantity": 1}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        co = self.checkout(v["id"], [{"method": "cash", "amount": "1001", "tendered": "1001"}, {"method": "card", "amount": "7799"}])  # 8,800
        checkout = Checkout.objects.get(id=co["id"])
        for n in (1, 2, 3, 7):
            d = self.c.get(self.url(co) + f"?split={n}").json()
            amounts = [Decimal(a) for a in d["amounts"]]
            self.assertEqual((len(amounts), sum(amounts)), (n, Decimal(8800)))
            self.assertLessEqual(max(amounts) - min(amounts), 1)
            rows = [self.labels(s) for s in d["slips"]]
            for row, amount in zip(rows, amounts):
                self.assertEqual(row["現金"] + row["カード"], amount)
                self.assertEqual(row["10%対象"] + row["8%対象"], amount)
            self.assertEqual((sum(x["現金"] for x in rows), sum(x["カード"] for x in rows)), (Decimal(1001), Decimal(7799)))
            for tb in checkout.tax_breakdown:
                self.assertEqual(sum(x[f"{int(Decimal(tb['rate']))}%対象"] for x in rows), Decimal(tb["total_incl"]))
            taxes = [Decimal("".join(ch for ch in t if ch.isdigit())) for s in d["slips"] for t in texts(s).split("\n") if t.startswith("(¥")]
            self.assertEqual(sum(taxes), checkout.tax_total)

    def test_bad_split_is_refused(self):
        v = self.open_visit()
        co = self.checkout(v["id"], [{"method": "cash", "amount": "5800", "tendered": "6000"}])
        for n in (0, -1, 31, "x", 2.5):
            self.assertEqual(self.c.get(self.url(co) + f"?split={n}").status_code, 400, n)
            self.assertEqual(self.c.post(self.url(co), {"split": n}, format="json", **key()).status_code, 400, n)
        self.assertFalse(ReceiptIssue.objects.exists())

    def test_split_rows_never_goes_negative(self):
        from apps.sales.receipts import split_rows

        for values in ([9, 1], [0, 10], [1, 0], [3, 9998], [10001, 5001]):
            for n in (1, 2, 3, 4, 7):
                rows = split_rows([Decimal(x) for x in values], n)
                self.assertEqual([sum(c) for c in zip(*rows)], values)
                self.assertTrue(all(x >= 0 for r in rows for x in r), (values, n, rows))
                totals = [sum(r) for r in rows]
                self.assertLessEqual(max(totals) - min(totals), 1)


class ClosingTests(PrintBase):
    def test_closing_slip_before_close(self):
        v = self.open_visit()
        self.checkout(v["id"], [{"method": "cash", "amount": "5800", "tendered": "10000"}])
        day = BusinessDay.objects.get(store=self.store, status="open")
        r = self.c.get(f"/api/cash/days/{day.id}/print/closing")
        self.assertEqual(r.status_code, 200, r.content)
        body = texts(r.json()["slip"])
        self.assertIn("レジ締め伝票（締め前）", body)
        # お客様に出す「精算伝票」とは別の名前にしてある
        self.assertNotIn("精算伝票", body)
        self.assertEqual(r.json()["slip"]["title"], "レジ締め伝票")
        self.assertIn("売上合計 ¥5,800", body)
        self.assertIn("会計件数 1件", body)

    def test_staff_without_closing_cap_is_refused(self):
        day = BusinessDay.objects.get(store=self.store, status="open")
        cast = client_for(self.fx.users["cast"], self.store)
        self.assertEqual(cast.get(f"/api/cash/days/{day.id}/print/closing").status_code, 403)


class ConfigTests(PrintBase):
    def test_read_by_staff_and_edit_by_manager(self):
        staff = client_for(self.fx.users["staff"], self.store)
        r = staff.get("/api/printing/config")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["enabled"])
        self.assertEqual(r.json()["shop_name_default"], self.store.name)
        self.assertEqual(staff.put("/api/printing/config", {"enabled": True}, format="json").status_code, 403)

        r = self.c.put("/api/printing/config", {"enabled": True, "invoice_number": "123"}, format="json")
        self.assertEqual(r.status_code, 400)
        r = self.c.put("/api/printing/config", {"enabled": True, "model_name": "TM-m30III", "invoice_number": "t1234567890123", "paper_width": 80}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["invoice_number"], "T1234567890123")
        self.assertTrue(PrinterConfig.objects.get(store=self.store).enabled)
        self.assertEqual(self.c.put("/api/printing/config", {"paper_width": 70}, format="json").status_code, 400)

    def test_edit_needs_settings_edit(self):
        c = client_for(self.fx.users["staff"], self.store)
        r = c.put("/api/printing/config", {"enabled": True}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["error"]["code"], "forbidden")

    def test_test_print(self):
        r = self.c.get("/api/printing/test")
        self.assertEqual(r.status_code, 200)
        self.assertIn("テスト印刷", texts(r.json()["slip"]))


class OtherStoreTests(PrintBase):
    def test_other_store_ids_are_refused(self):
        other = make_store("s2", company=self.fx.company)
        oc = client_for(self.fx.users["owner"], other.store)
        r = oc.post("/api/visits", {"table_id": other.tables[0].id, "entries": [{"guest_count": 1, "course_id": other.hourly.id}]}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        ov = r.json()
        r = oc.post(f"/api/visits/{ov['id']}/checkouts", {"payments": [{"method": "cash", "amount": "2500", "tendered": "3000"}]}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        oco = r.json()
        oday = BusinessDay.objects.get(store=other.store, status="open")
        # 自店舗（X-Store-Id = s1）の権限で、別店舗の伝票・会計・営業日を指定する
        ov2 = oc.post("/api/visits", {"table_id": other.tables[1].id, "entries": [{"guest_count": 1, "course_id": other.hourly.id}]}, format="json", **key()).json()
        self.assertEqual(self.c.get(f"/api/visits/{ov2['id']}/print/estimate").status_code, 404)
        self.assertEqual(self.c.get(f"/api/visits/{ov2['id']}/print/bill").status_code, 404)
        self.assertEqual(self.c.get(f"/api/visits/{ov2['id']}/print/statement").status_code, 404)
        # その店舗の権限なら出せる（ID が正しいことの確認）
        self.assertEqual(oc.get(f"/api/visits/{ov2['id']}/print/bill").status_code, 200)
        self.assertEqual(oc.get(f"/api/visits/{ov2['id']}/print/statement").status_code, 200)
        self.assertEqual(self.c.get(f"/api/checkouts/{oco['id']}/print/receipt").status_code, 404)
        self.assertEqual(self.c.post(f"/api/checkouts/{oco['id']}/print/ryoshusho", {}, format="json", **key()).status_code, 404)
        self.assertEqual(self.c.get(f"/api/cash/days/{oday.id}/print/closing").status_code, 404)


class SlipLayoutTests(APITestCase):
    def test_width_counts_full_width_as_two(self):
        self.assertEqual(width("ABC"), 3)
        self.assertEqual(width("合計"), 4)
        self.assertEqual(width("¥1,000"), 6)

    def test_pair_fits_columns_and_wraps_long_names(self):
        self.assertEqual(pair_lines("合計", "¥5,800", 20), ["合計" + " " * 10 + "¥5,800"])
        lines = pair_lines("とても長い商品の名前がここに入ります", "¥30,000", 20)
        self.assertTrue(all(width(s) <= 20 for s in lines))
        self.assertTrue(lines[-1].endswith("¥30,000"))

    def test_xml_escapes_text(self):
        s = Slip(kind="test", title="t", columns=48).text("R&B <special>")
        xml = to_epos_xml(s)
        self.assertIn("R&amp;B &lt;special&gt;", xml)
        self.assertNotIn("R&B", xml)

    def test_yen_sign_is_sent_as_backslash_for_japanese_printers(self):
        xml = to_epos_xml(Slip(kind="test", title="t", columns=48).pair("合計", "¥5,800"))
        self.assertIn("\\5,800", xml)
        self.assertNotIn("¥", xml)

    def test_cols_align_cells_and_scale_inside_a_line(self):
        s = Slip(kind="test", title="t", columns=30)
        s.cols(Cell("品名", 10), Cell("@1,000", 8, "right"), Cell("x  2", 5, "right"), Cell("¥2,000", 7, "right"))
        s.cols(Cell("請求金額", 10, h=2, bold=True), Cell("¥9,000", 20, "right", w=2, h=2, bold=True))
        s.cols(Cell("入店: 23:30", 15, underline="dashed"), Cell("終了: 00:30", 15, "right", underline="dashed"))
        s.section("セット").rule("solid").rule("double").rule()
        lines = plain_lines(s)
        self.assertEqual(lines[0], "品名        @1,000 x  2 ¥2,000")
        self.assertEqual(width(lines[0]), 30)
        # 横 2 倍の金額は、倍の桁を使って右端にそろう
        self.assertEqual(lines[1], "請求金額" + " " * 10 + "¥9,000")
        self.assertEqual(lines[2], "入店: 23:30" + " " * 8 + "終了: 00:30")
        self.assertEqual(lines[3], "-" * 11 + " " * 8 + "-" * 11)
        self.assertEqual(lines[4], "---■ セット ■" + "-" * 15)
        self.assertEqual(lines[5:], ["─" * 15, "=" * 30, "-" * 30])
        xml = to_epos_xml(s)
        # 行の途中で倍率を切り替える（項目名は縦だけ 2 倍、金額は縦横 2 倍）。¥ は「\」で送る
        self.assertIn('<text width="1" height="2"/><text em="true"/><text>請求金額</text>', xml)
        self.assertIn('<text width="2" height="2"/><text em="true"/><text>\\9,000&#10;</text>', xml)
        self.assertNotIn("¥", xml)

    def test_long_cell_text_is_cut_to_its_width(self):
        s = Slip(kind="test", title="t", columns=20).cols(Cell("あいうえおかきくけこ", 8), Cell("¥1,000", 12, "right"))
        self.assertEqual(plain_lines(s), ["あいうえ" + " " * 6 + "¥1,000"])

    def test_58mm_paper_has_35_columns(self):
        self.assertEqual(PrinterConfig(paper_width=58).columns(), 35)
        self.assertEqual(PrinterConfig(paper_width=80).columns(), 48)

    def test_plain_lines_never_exceed_columns(self):
        s = Slip(kind="test", title="t", columns=30)
        s.text("センター", align="center").pair("左", "右").pair("あいうえおかきくけこさしすせそ", "¥1,234,567").rule()
        self.assertTrue(all(width(ln) <= 30 for ln in plain_lines(s)))

    def test_product_name_with_ampersand_in_receipt_xml(self):
        fx = standard_fixture(code="s9", company_code="c9")
        p = Product.objects.create(store=fx.store, category=fx.categories["drink"], name="R&B カクテル", price=Decimal(1000))
        c = client_for(fx.users["manager"], fx.store)
        v = c.post("/api/visits", {"table_id": fx.tables[0].id, "entries": [{"guest_count": 1, "course_id": fx.hourly.id}]}, format="json", **key()).json()
        c.post(f"/api/visits/{v['id']}/lines", {"kind": "product", "product_id": p.id, "quantity": 1}, format="json", **key())
        co = c.post(f"/api/visits/{v['id']}/checkouts", {"payments": [{"method": "cash", "amount": "3500", "tendered": "3500"}]}, format="json", **key()).json()
        xml = c.get(f"/api/checkouts/{co['id']}/print/receipt").json()["epos_xml"]
        self.assertIn("R&amp;B カクテル", xml)
