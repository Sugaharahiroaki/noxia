"""
「売上・会計履歴」からの会計の取消（暗証番号・記録ごと削除）を履歴に残すかの判定。

- PC（タブレット用でないアカウント: 会社オーナー・運営者など）からの取消は、どの会社も残さない（2026-11-17 の方針）
- タブレット用アカウントからの取消は、会社ごとに決める（下の一覧）。残すときは操作履歴（checkout.delete.tablet）と
  削除履歴に出し、「お客様に全額返す」で取消になった伝票も取消済みの一覧に出す
- 会社ごとの設定は NOXIA 側（開発）でこの一覧を直して main に push して変える。会社の画面・運営者画面・DB には持たない
"""
from __future__ import annotations

# 操作履歴に書く操作の名前（削除履歴もこの名前で拾う）
TABLET_DELETE_ACTION = "checkout.delete.tablet"

# 会社コード → タブレットからの会計の取消を履歴に残すか。一覧に無い会社は DEFAULT_TABLET_VOID_LOGGED
TABLET_VOID_LOGGED_BY_COMPANY: dict[str, bool] = {
    "pixis": False,  # LOUNGE PIXIS: タブレットからの取消も残さない（2026-11-27 の依頼）
}
# 一覧に無い会社（BAR Ribbon など）: タブレットからの取消は残す
DEFAULT_TABLET_VOID_LOGGED = True


def tablet_void_logged(company) -> bool:
    """この会社は、タブレットからの会計の取消を履歴に残すか。"""
    if company is None:
        return False
    return TABLET_VOID_LOGGED_BY_COMPANY.get(company.code, DEFAULT_TABLET_VOID_LOGGED)


def keeps_history(access) -> bool:
    """この操作（店舗へのアクセス）で消した会計を履歴に残すか。タブレット用アカウントで、会社が「残す」のときだけ。"""
    return bool(access is not None and getattr(access, "is_tablet", False) and tablet_void_logged(access.company))
