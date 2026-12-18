"""
終了時間アラームの判定。保存された終了予定時刻と現在時刻から毎回再計算する（端末内カウントに依存しない）。

- 終了10分前: warn10（黄色）残り時間を表示
- 終了5分前 : warn5 （オレンジ）「確認してください」
- 終了時刻  : overdue（赤）「時間終了・対応待ち」
店舗設定 alarm_mode: "10" / "5" / "both"

戻り値の "message" が表示文言。"label" は後方互換のため同じ文言を入れる（卓一覧の alarms では対象名で上書きされる）。
"""
from __future__ import annotations

from datetime import datetime

WARN10_SECONDS = 10 * 60
WARN5_SECONDS = 5 * 60


def _state(level: str, message: str, remaining: int, entry) -> dict:
    return {"level": level, "message": message, "label": message, "remaining_seconds": remaining, "planned_end_at": entry.planned_end_at}


def has_present_guest(entry) -> bool:
    """
    在席のお客様がいるセットか。客の行があるセットで全員が退店していれば False
    （客の行が無い従来の伝票は、人数だけで数えているので True）。
    """
    guests = getattr(entry, "guests", None)
    if guests is None:
        return True
    rows = list(guests.all())
    return not rows or any(g.status == "present" for g in rows)


def _timed(entry) -> bool:
    return bool(entry.is_active) and not entry.is_unlimited and entry.planned_end_at is not None


def left_behind_ids(entries) -> set:
    """
    同じ伝票の、同じ時刻に始まったほかのセットが先まで延長しているのに、延長していないセットの ID。
    「2 人のうち 1 人分だけ延長した = もう 1 人は帰った」とみなし、退店を押さなくても時間を数えない
    （あとからそのセットも延長すれば、また数える）。entries は複数の伝票のものが混ざっていてよい。
    """
    by_visit: dict = {}
    for e in entries:
        if _timed(e):
            by_visit.setdefault(e.visit_id, []).append(e)
    out = set()
    for group in by_visit.values():
        for e in group:
            if any(
                x.id != e.id and x.started_at == e.started_at and x.extension_count > e.extension_count
                and x.planned_end_at > e.planned_end_at and has_present_guest(x)
                for x in group
            ):
                out.add(e.id)
    return out


def timer_off_ids(entries) -> set:
    """時間を数えないセット（全員が退店した・ほかのセットだけ延長して置いていかれた）の ID。"""
    return left_behind_ids(entries) | {e.id for e in entries if _timed(e) and not has_present_guest(e)}


def alarm_state(entry, now: datetime, alarm_mode: str) -> dict | None:
    if not entry.is_active or entry.is_unlimited or entry.planned_end_at is None:
        return None
    # 全員が退店したセットは、時間が過ぎても通知しない（残った人だけ延長したとき、帰った人の終了時刻で超過のままにしない）
    if not has_present_guest(entry):
        return None
    remaining = int((entry.planned_end_at - now).total_seconds())
    if remaining <= 0:
        return _state("overdue", "時間終了・対応待ち", remaining, entry)
    if remaining <= WARN5_SECONDS:
        if alarm_mode in ("5", "both"):
            return _state("warn5", "確認してください", remaining, entry)
        # 10分前のみの設定: 10分前の警告を継続表示
        return _state("warn10", "終了間近", remaining, entry)
    if remaining <= WARN10_SECONDS and alarm_mode in ("10", "both"):
        return _state("warn10", "終了間近", remaining, entry)
    return None
