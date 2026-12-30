"""
領収書・経費が「何月分」か（使用月・請求月）。月次損益は、払った日ではなくこの月に入れる。

- 12/3 に払った「電気料金 8年11月分」は 11 月の損益、「水道料金 10〜11月分」は 10 月と 11 月に半分ずつ。
- 決め方: 内容の文字に「○月分」があればその月 → 無ければ AI が領収書から読んだ使用月（ocr_raw の service_month_from / _to）→ どちらも無ければ日付の月（None）。
  文字を先に見るので、承認画面で内容を「11月分」と直せば、その月に移る。取り込み済みの領収書も読み直さずに決まる。
- 帳簿（仕訳・freee 用 CSV）の日付は変えない。変わるのは月次損益に入れる月だけ。
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date

from django.db.models import Q

# 日付から離れすぎた月は読み違いとみなして使わない（前 18 か月・先 12 か月）
MAX_PAST, MAX_FUTURE = 18, 12
MAX_SPAN = 12

_YEAR = r"(?:(?P<w{n}>20\d\d)\s*[年./-]\s*|(?:令和|R)\s*(?P<r{n}>\d{{1,2}})\s*[年./]\s*|(?P<b{n}>\d{{1,2}})\s*年\s*)?"
_UNIT = r"月\s*(?:度分|度|(?:ご)?(?:利用|使用|請求|検針)?分)(?!割)"
_RE = re.compile(
    r"(?<!\d)(?:" + _YEAR.format(n=1) + r"(?P<m1>\d{1,2})\s*(?:" + _UNIT + r"|月)?\s*(?:〜|~|-|ー|–|・|、|,|/|と|から)\s*)?"
    + _YEAR.format(n=2) + r"(?<!\d)(?P<m2>\d{1,2})\s*" + _UNIT)
_AI_RE = re.compile(r"^(20\d\d)-(\d{1,2})")


def _index(d: date) -> int:
    return d.year * 12 + d.month - 1


def _month(i: int) -> date:
    return date(i // 12, i % 12 + 1, 1)


def _checked(start: int, end: int, base: date) -> tuple[date, date] | None:
    b = _index(base)
    if start > end or end - start >= MAX_SPAN or end < b - MAX_PAST or start > b + MAX_FUTURE:
        return None
    return _month(start), _month(end)


def _year(m: re.Match, n: int) -> int | None:
    if m[f"w{n}"]:
        return int(m[f"w{n}"])
    y = m[f"r{n}"] or m[f"b{n}"]
    if not y:
        return None
    # 「8年」は令和 8 年、「26年」は 2026 年
    return 2018 + int(y) if m[f"r{n}"] or int(y) < 20 else 2000 + int(y)


def parse(text: str, base: date) -> tuple[date, date] | None:
    """文字の「○月分」→（最初の月, 最後の月）。年が無ければ base（領収書の日付）にいちばん近い年。無ければ None。"""
    months: list[int] = []
    for m in _RE.finditer(unicodedata.normalize("NFKC", text or "")):
        first, last = int(m["m1"]) if m["m1"] else None, int(m["m2"])
        if not 1 <= last <= 12 or (first is not None and not 1 <= first <= 12):
            continue
        y1, y2 = _year(m, 1), _year(m, 2)
        if y2 is None and y1 is not None:
            y2 = y1 + (last < first)
        if y2 is None:
            y2 = min((base.year, base.year - 1, base.year + 1), key=lambda y: abs(y * 12 + last - 1 - _index(base)))
        end = y2 * 12 + last - 1
        months.append(end)
        if first is not None:
            months.append((y1 if y1 is not None else y2 - (first > last)) * 12 + first - 1)
    return _checked(min(months), max(months), base) if months else None


def from_ai(raw, base: date) -> tuple[date, date] | None:
    """AI が領収書から読んだ使用月（YYYY-MM）。"""
    if not isinstance(raw, dict):
        return None
    a, b = (_AI_RE.match(str(raw.get(k) or "").strip()) for k in ("service_month_from", "service_month_to"))
    a, b = a or b, b or a
    if a is None or not 1 <= int(a[2]) <= 12 or not 1 <= int(b[2]) <= 12:
        return None
    return _checked(int(a[1]) * 12 + int(a[2]) - 1, int(b[1]) * 12 + int(b[2]) - 1, base)


def resolve(base: date | None, *texts: str, receipt=None) -> tuple[date, date] | None:
    """texts（内容・メモ）→ 領収書の内容・メモ → AI の読取 の順に決める。"""
    if base is None:
        return None
    if receipt is not None:
        texts = (*texts, receipt.summary, receipt.memo)
    for t in texts:
        found = parse(t, base)
        if found:
            return found
    return from_ai(receipt.ocr_raw, base) if receipt is not None else None


def of_receipt(r) -> tuple[date, date] | None:
    return resolve(r.effective_date, receipt=r)


def label(months: tuple[date, date]) -> str:
    a, b = months
    return f"{a.month}月分" if a == b else f"{a.month}〜{b.month}月分"


def maybe_q(*text_fields: str, receipt: str = "") -> Q:
    """「何月分」が決まるかもしれない行（広めに拾って resolve で決める）。receipt は領収書への参照名（例: "receipt"）。"""
    q = Q()
    for f in text_fields:
        q |= Q(**{f"{f}__contains": "月"})
    if receipt:
        q |= Q(**{f"{receipt}__summary__contains": "月"}) | Q(**{f"{receipt}__memo__contains": "月"})
        q |= Q(**{f"{receipt}__ocr_raw__service_month_from__startswith": "20"})
    return q
