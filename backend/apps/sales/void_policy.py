"""
「売上・会計履歴」からの会計の取消（暗証番号・記録ごと削除）を履歴に残すかの判定。

- 会社オーナーのアカウント（タブレット用でないもの）からの取消は残さない（2026-11-17 の方針のまま）
- タブレット用でない、オーナー以外のアカウント（店長・スタッフ・運営者など）からの取消は、どの会社も残す（2026-12-24 の依頼。
  オーナーがアルバイトの取消を見られるように。それまでは PC からの取消はどの会社も残さなかった）
- タブレット用アカウントからの取消は、会社ごとに決める（下の一覧）。一覧に無い会社は残す。
  タブレットで鍵付きの画面を暗証番号で開けていても、タブレット用アカウントとして扱う
- 残すときは操作履歴（checkout.delete.tablet）と削除履歴に出し、「お客様に全額返す」で取消になった伝票も取消済みの一覧に出す
- 会社ごとの設定は NOXIA 側（開発）でこの一覧を直して main に push して変える。会社の画面・運営者画面・DB には持たない
"""
from __future__ import annotations

# 操作履歴に書く操作の名前（削除履歴もこの名前で拾う）。名前は前からのまま（タブレット以外の、オーナーでない人の取消もこの名前で書く）
TABLET_DELETE_ACTION = "checkout.delete.tablet"

# 会社コード → タブレットからの会計の取消を履歴に残すか。一覧に無い会社は DEFAULT_TABLET_VOID_LOGGED
TABLET_VOID_LOGGED_BY_COMPANY: dict[str, bool] = {
    "pixis": False,  # LOUNGE PIXIS: タブレットからの取消は残さない（2026-11-27 の依頼。2026-12-24 に「今まで通り」と確認）
}
# 一覧に無い会社（BAR Ribbon など）: タブレットからの取消は残す
DEFAULT_TABLET_VOID_LOGGED = True


def tablet_void_logged(company) -> bool:
    """この会社は、タブレットからの会計の取消を履歴に残すか。"""
    if company is None:
        return False
    return TABLET_VOID_LOGGED_BY_COMPANY.get(company.code, DEFAULT_TABLET_VOID_LOGGED)


def keeps_history(access) -> bool:
    """
    この操作（店舗へのアクセス）で消した会計を履歴に残すか。
    タブレット用アカウント → 会社の一覧どおり。タブレット用でない → 会社オーナーだけ残さず、ほか（店長・スタッフ・運営者など）は残す。
    """
    if access is None:
        return True
    if getattr(access, "is_tablet", False):
        return tablet_void_logged(getattr(access, "company", None))
    return getattr(access, "role", "") != "owner"


def can_cancel_closed_day(access) -> bool:
    """
    締めた営業日（レジ締めのあと）の会計を取り消せるか。会社オーナーのアカウント（タブレット用でないもの）だけ（2026-12-31 の依頼）。
    タブレットで鍵付きの画面を開けていても、店長・スタッフ・運営者でも、締めた日の会計は取り消せない。
    """
    return access is not None and not getattr(access, "is_tablet", False) and getattr(access, "role", "") == "owner"
