"""
タブレットの鍵付きの画面: 権限の表でチェックしていない画面を、会計の取消と同じ暗証番号で開く（会社ごと。apps/core/tablet.py）。
開けた鍵（X-Tablet-Unlock）を付けた要求だけ、オーナーと同じ操作になる。
"""
from __future__ import annotations

import uuid
from unittest import mock

from rest_framework.test import APITestCase

from apps.core import tablet, void_pin
from apps.core.models import AuditLog, StoreMembership
from apps.core.permissions import CAP_ACCOUNTING_VIEW, CAP_AUDIT_VIEW, CAP_COMPANY_MANAGE
from apps.core.testing import add_user, client_for, standard_fixture

PIN = "4826"


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


def make_tablet(fx, name="tablet"):
    user = add_user(fx, name, store_role="manager")
    StoreMembership.objects.filter(user=user, store=fx.store).update(is_tablet=True)
    return user, client_for(user, fx.store)


class TabletUnlockTests(APITestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.store = self.fx.store
        void_pin.set_pin(self.store, PIN)
        patcher = mock.patch.dict(tablet.UNLOCK_BY_COMPANY, {self.store.company.code: True})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tablet_user, self.tablet = make_tablet(self.fx)
        self.owner = client_for(self.fx.users["owner"], self.store)

    def unlock(self, client=None, pin=PIN, screen="/accounting/dashboard"):
        return (client or self.tablet).post("/api/store/tablet/unlock", {"pin": pin, "screen": screen, "label": "会計ダッシュボード"}, format="json", **key())

    def token(self):
        r = self.unlock()
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["token"]

    def test_production_settings(self):
        """本番: LOUNGE PIXIS（pixis）だけ開ける。一覧に無い会社（BAR Ribbon など）は表でチェックした画面だけ。"""
        self.assertIs(tablet.UNLOCK_BY_COMPANY["pixis"], True)
        self.assertIs(tablet.DEFAULT_UNLOCK, False)

    def test_me_tells_the_tablet_it_can_unlock(self):
        s = self.tablet.get("/api/auth/me").json()["stores"][0]
        self.assertTrue(s["tablet_unlock"])
        self.assertIn(CAP_ACCOUNTING_VIEW, s["unlock_caps"])
        self.assertNotIn(CAP_ACCOUNTING_VIEW, s["caps"])  # 鍵を開けるまでは今までのタブレットの操作だけ
        self.assertNotIn(CAP_COMPANY_MANAGE, s["unlock_caps"])
        owner = self.owner.get("/api/auth/me").json()["stores"][0]
        self.assertFalse(owner["tablet_unlock"])
        self.assertEqual(owner["unlock_caps"], [])
        # 権限の表にも「暗証番号で開ける会社」と出す
        self.assertTrue(self.owner.get("/api/store/tablet").json()["unlock_enabled"])

    def test_right_pin_opens_the_screen_with_owner_operations(self):
        self.assertEqual(self.tablet.get("/api/audit/logs").status_code, 403)
        r = self.unlock()
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertIn(CAP_AUDIT_VIEW, d["caps"])
        self.assertEqual(d["screen"], "/accounting/dashboard")
        log = AuditLog.objects.get(action="tablet.unlock")
        self.assertEqual(log.changes, {"screen": "/accounting/dashboard", "label": "会計ダッシュボード"})
        # 鍵を付けた要求だけ通る（付けなければ今までどおり断る）
        self.assertEqual(self.tablet.get("/api/audit/logs", HTTP_X_TABLET_UNLOCK=d["token"]).status_code, 200)
        self.assertEqual(self.tablet.get("/api/audit/logs").status_code, 403)

    def test_wrong_pin_is_refused_and_counts_with_void(self):
        r = self.unlock(pin="1111")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "void_pin_wrong"))
        self.assertNotIn("token", r.json())
        for _ in range(4):
            r = self.unlock(pin="1111")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (423, "void_pin_locked"))
        self.assertIn("暗証番号で画面を開くこと", r.json()["error"]["message"])
        # 失敗の数は会計の取消と同じ（総当たりを防ぐ）: 正しい番号でも止まっている
        self.assertEqual(self.unlock().status_code, 423)
        with self.assertRaises(Exception):
            void_pin.verify(self.store, PIN)
        self.assertFalse(AuditLog.objects.filter(action="tablet.unlock").exists())

    def test_pin_not_set(self):
        void_pin.set_pin(self.store, None)
        r = self.unlock()
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "void_pin_not_set"))
        self.assertIn("会計の取消と同じ", r.json()["error"]["message"])

    def test_unlocked_tablet_still_cannot_change_pin_or_permissions(self):
        t = self.token()
        r = self.tablet.put("/api/store/void-pin", {"pin": "5937"}, format="json", HTTP_X_TABLET_UNLOCK=t)
        self.assertEqual(r.status_code, 403, r.content)
        r = self.tablet.put("/api/store/tablet", {"menu": ["/floor"]}, format="json", HTTP_X_TABLET_UNLOCK=t)
        self.assertEqual(r.status_code, 403, r.content)
        void_pin.verify(self.store, PIN)  # 変わっていない

    def test_token_stops_working(self):
        t = self.token()
        ok = {"HTTP_X_TABLET_UNLOCK": t}
        self.assertEqual(self.tablet.get("/api/audit/logs", **ok).status_code, 200)
        # 書き換えた鍵
        r = self.tablet.get("/api/audit/logs", HTTP_X_TABLET_UNLOCK=t[:-2] + ("aa" if not t.endswith("aa") else "bb"))
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "tablet_locked"))
        # 有効時間が過ぎた
        with mock.patch.object(tablet, "UNLOCK_MAX_AGE", -1):
            r = self.tablet.get("/api/audit/logs", **ok)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "tablet_locked"))
        # 同じ店舗の別のタブレット用アカウントでは使えない
        _, other_tablet = make_tablet(self.fx, "tablet2")
        self.assertEqual(other_tablet.get("/api/audit/logs", **ok).json()["error"]["code"], "tablet_locked")
        # 暗証番号を変えると、それまでの鍵は使えない
        void_pin.set_pin(self.store, "5937")
        self.assertEqual(self.tablet.get("/api/audit/logs", **ok).json()["error"]["code"], "tablet_locked")

    def test_company_not_in_the_list_cannot_unlock(self):
        t = self.token()
        with mock.patch.dict(tablet.UNLOCK_BY_COMPANY, {self.store.company.code: False}):
            r = self.unlock()
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "tablet_unlock_disabled"))
            self.assertEqual(self.tablet.get("/api/audit/logs", HTTP_X_TABLET_UNLOCK=t).json()["error"]["code"], "tablet_locked")
            s = self.tablet.get("/api/auth/me").json()["stores"][0]
            self.assertFalse(s["tablet_unlock"])
            self.assertEqual(s["unlock_caps"], [])

    def test_pc_accounts_do_not_unlock(self):
        r = self.unlock(client=self.owner)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (400, "not_tablet"))
        manager = client_for(self.fx.users["manager"], self.store)
        self.assertEqual(self.unlock(client=manager).status_code, 400)

    def test_other_store(self):
        other = standard_fixture("s2", company_code="c2")
        void_pin.set_pin(other.store, PIN)
        # 所属していない店舗の ID では開けない
        r = self.unlock(client=client_for(self.tablet_user, other.store))
        self.assertEqual(r.status_code, 403, r.content)
        self.assertFalse(AuditLog.objects.filter(action="tablet.unlock").exists())
        # 別の店舗の鍵は、その店舗のタブレットでも使えない
        t = self.token()
        with mock.patch.dict(tablet.UNLOCK_BY_COMPANY, {other.store.company.code: True}):
            other_user, other_client = make_tablet(other, "tablet-b")
            r = other_client.get("/api/audit/logs", HTTP_X_TABLET_UNLOCK=t)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "tablet_locked"))

    def test_replay_returns_same_result(self):
        k = key()
        r1 = self.tablet.post("/api/store/tablet/unlock", {"pin": PIN, "screen": "/payroll"}, format="json", **k)
        r2 = self.tablet.post("/api/store/tablet/unlock", {"pin": PIN, "screen": "/payroll"}, format="json", **k)
        self.assertEqual(r2["Idempotent-Replayed"], "true")
        self.assertEqual(r1.json()["token"], r2.json()["token"])
        self.assertEqual(AuditLog.objects.filter(action="tablet.unlock").count(), 1)
