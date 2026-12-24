"""会計の取消（売上・会計履歴・暗証番号）を履歴に残すか: 会社オーナーの PC は残さない、タブレットは会社の一覧どおり（pixis は残さない）、店長・スタッフなどの PC は残す（apps/sales/void_policy.py）。"""
from __future__ import annotations

from decimal import Decimal
from unittest import mock

from apps.core import void_pin
from apps.core.audit_labels import action_label, changes_summary
from apps.core.models import AuditLog, StoreMembership
from apps.core.testing import add_user, client_for, standard_fixture
from apps.sales import void_policy
from apps.sales.models import Checkout, Visit

from .test_flow import FlowBase, key


def make_tablet(fx, name="tablet"):
    user = add_user(fx, name, store_role="manager")
    StoreMembership.objects.filter(user=user, store=fx.store).update(is_tablet=True)
    return client_for(user, fx.store)


class CheckoutVoidPolicyTests(FlowBase):
    def setUp(self):
        super().setUp()
        void_pin.set_pin(self.store, "4826")
        self.tablet = make_tablet(self.fx)
        self.owner = client_for(self.fx.users["owner"], self.store)

    def _confirmed(self):
        v = self.open_visit()
        self.add_line(v["id"], {"kind": "product", "product_id": self.p["cast_drink"].id, "quantity": 1, "back_targets": [{"employee_id": self.cast1.id}]})
        co = self.checkout(v["id"], [{"method": "cash", "amount": "4000", "tendered": "5000"}])
        return v, co

    def delete(self, client, co, mode=None):
        body = {"pin": "4826", **({"mode": mode} if mode else {})}
        r = client.post(f"/api/checkouts/{co['id']}/delete", body, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["deleted"]

    def deletions(self, client=None):
        r = (client or self.owner).get("/api/reports/deletions")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_owner_pc_leaves_no_trace(self):
        """会社オーナーの PC からの取消は、打ち間違い・全額返す とも操作履歴にも削除履歴にも残らない。"""
        _, co1 = self._confirmed()
        self.delete(self.owner, co1)
        v2, co2 = self._confirmed()
        self.delete(self.owner, co2, "refund")
        self.assertFalse(AuditLog.objects.filter(action__startswith="checkout.delete").exists())
        self.assertTrue(Visit.objects.get(id=v2["id"]).hide_from_history)
        d = self.deletions()
        self.assertEqual((d["logs"], d["cancelled"]), ([], []))
        self.assertIn("会社オーナーの PC から暗証番号で取り消した会計は、操作履歴にもこの履歴にも残しません", d["note"])

    def test_tablet_and_non_owner_accounts_keep_history(self):
        """一覧に無い会社: タブレット用アカウントと、タブレット用でない店長からの取消は、操作履歴・削除履歴に残る。"""
        self.assertNotIn(self.store.company.code, void_policy.TABLET_VOID_LOGGED_BY_COMPANY)
        # タブレット: 打ち間違い（伝票を会計前に戻す）
        v1, co1 = self._confirmed()
        self.delete(self.tablet, co1)
        self.assertEqual(Visit.objects.get(id=v1["id"]).status, "open")
        # タブレット: お客様に全額返す（伝票ごと取消。取消済みの一覧に出す）
        v2, co2 = self._confirmed()
        self.delete(self.tablet, co2, "refund")
        visit2 = Visit.objects.get(id=v2["id"])
        self.assertEqual((visit2.status, visit2.hide_from_history), ("cancelled", False))
        self.assertIn("取消（お客様に全額返す）", visit2.cancel_reason)
        # PC の店長（タブレット用でない）: 残す
        v3, co3 = self._confirmed()
        self.delete(self.c, co3)
        logs = AuditLog.objects.filter(action=void_policy.TABLET_DELETE_ACTION).order_by("id")
        self.assertEqual([(l.target_type, l.target_id, l.changes["mode"]) for l in logs],
                         [("Checkout", str(co1["id"]), "redo"), ("Checkout", str(co2["id"]), "refund"), ("Checkout", str(co3["id"]), "redo")])
        self.assertEqual(Decimal(logs[0].changes["total"]), Decimal("4000"))
        self.assertEqual(logs[2].user_id, self.fx.users["manager"].id)
        # オーナーの PC からの取消は増えない
        _, co4 = self._confirmed()
        self.delete(self.owner, co4)
        self.assertEqual(AuditLog.objects.filter(action__startswith="checkout.delete").count(), 3)
        # 削除履歴: オーナー以外の 3 件。方法・金額・伝票・操作した人が出る
        d = self.deletions()
        rows = [(r["action_label"], r["public_id"], r["detail"], Decimal(r["amount"])) for r in d["logs"]]
        self.assertEqual(rows, [
            ("会計の取消（売上・会計履歴）", Visit.objects.get(id=v3["id"]).public_id, "打ち間違い（会計し直す）", Decimal("4000")),
            ("会計の取消（売上・会計履歴）", visit2.public_id, "お客様に全額返す", Decimal("4000")),
            ("会計の取消（売上・会計履歴）", Visit.objects.get(id=v1["id"]).public_id, "打ち間違い（会計し直す）", Decimal("4000")),
        ])
        self.assertEqual(d["logs"][0]["user_name"], str(self.fx.users["manager"]))
        self.assertEqual([r["id"] for r in d["cancelled"]], [v2["id"]])
        # 操作履歴の表示も日本語
        self.assertEqual(action_label("checkout.delete.tablet"), "会計の取消（売上・会計履歴・記録ごと削除）")
        self.assertIn("方法 お客様に全額返す", changes_summary(logs[1].changes))
        # 店舗設定（見るだけ）に出る。店舗設定の保存で送っても変わらない
        s = self.owner.get("/api/store/settings").json()
        self.assertTrue(s["tablet_void_logged"])
        self.assertEqual(self.owner.put("/api/store/settings", {**s, "tablet_void_logged": False}, format="json").status_code, 200)
        self.assertTrue(self.owner.get("/api/store/settings").json()["tablet_void_logged"])

    def test_production_settings(self):
        """本番の会社: LOUNGE PIXIS（pixis）はタブレットからの取消を残さない（今まで通り）。一覧に無い会社（BAR Ribbon など）は残す。"""
        self.assertIs(void_policy.TABLET_VOID_LOGGED_BY_COMPANY["pixis"], False)
        self.assertIs(void_policy.DEFAULT_TABLET_VOID_LOGGED, True)
        fx = standard_fixture("s9", "pixis")
        self.assertFalse(void_policy.tablet_void_logged(fx.store.company))

    def test_listed_company_tablet_leaves_no_trace_but_manager_pc_is_logged(self):
        """一覧で「残さない」の会社（pixis）: タブレットからの取消は残さない。オーナーの PC も残さない。店長の PC からの取消は残す。"""
        with mock.patch.dict(void_policy.TABLET_VOID_LOGGED_BY_COMPANY, {self.store.company.code: False}):
            _, co1 = self._confirmed()
            self.delete(self.tablet, co1)
            v2, co2 = self._confirmed()
            self.delete(self.tablet, co2, "refund")
            _, co3 = self._confirmed()
            self.delete(self.owner, co3)
            self.assertFalse(AuditLog.objects.filter(action__startswith="checkout.delete").exists())
            self.assertTrue(Visit.objects.get(id=v2["id"]).hide_from_history)
            d = self.deletions()
            self.assertEqual((d["logs"], d["cancelled"]), ([], []))
            self.assertIn("会社オーナーの PC とタブレットから暗証番号で取り消した会計は", d["note"])
            self.assertFalse(self.owner.get("/api/store/settings").json()["tablet_void_logged"])
            # 店長の PC（タブレット用でない）からの取消は残る
            _, co4 = self._confirmed()
            self.delete(self.c, co4)
            self.assertEqual(list(AuditLog.objects.filter(action=void_policy.TABLET_DELETE_ACTION).values_list("target_id", flat=True)), [str(co4["id"])])
            self.assertEqual(len(self.deletions()["logs"]), 1)

    def test_store_scoped(self):
        """別店舗の会計 ID は、タブレットからも消せない（見つからない）。消せないので履歴も増えない。"""
        other = standard_fixture("s2", "c2")
        void_pin.set_pin(other.store, "4826")
        other_tablet = make_tablet(other, "tablet2")
        _, co = self._confirmed()
        r = other_tablet.post(f"/api/checkouts/{co['id']}/delete", {"pin": "4826"}, format="json", **key())
        self.assertEqual(r.status_code, 404)
        self.assertTrue(Checkout.objects.filter(id=co["id"]).exists())
        self.assertFalse(AuditLog.objects.filter(action__startswith="checkout.delete").exists())
        # 自分の店舗のタブレットなら消せて残る。もう一方の会社の削除履歴には何も出ない
        self.delete(self.tablet, co)
        self.assertEqual(AuditLog.objects.filter(action=void_policy.TABLET_DELETE_ACTION).count(), 1)
        self.assertEqual(self.deletions(client_for(other.users["owner"], other.store))["logs"], [])
