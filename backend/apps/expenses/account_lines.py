"""
1 枚のレシートを品目ごとに勘定科目で分ける（例: お客様に出す飲み物は仕入高、ストロー・ティッシュは消耗品費）。

行の形: {"account": 科目の key, "rate": "8" / "10" / "0" / ""（税率の記載なし）, "amount": 税込の円（整数の文字列）, "items": 品目の要約}
- 科目が 1 つだけなら分けない（空の配列。今までどおり 1 科目で帳簿に入れる）。
- AI の金額は品目の値段の合計なので、税込合計・税率ごとの内訳と 1 円単位では合わないことがある。
  normalize で、税率ごとの内訳の額（無ければ合計）に比例で合わせ、端数はいちばん大きい行に寄せる。
- 承認画面で人が直した行は validate で厳しく確かめる（合計＝金額、税率ごとの合計＝内訳）。
"""
from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal, InvalidOperation

from apps.core.exceptions import ApiError

RATES = ("", "0", "8", "10")


def _int(v) -> Decimal | None:
    try:
        d = Decimal(str(v).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None
    return d.quantize(Decimal(1)) if d == d.quantize(Decimal(1)) else d


def _rate(v) -> str | None:
    if v in (None, ""):
        return ""
    d = _int(v)
    if d is None or d not in (Decimal(0), Decimal(8), Decimal(10)):
        return None
    return str(int(d))


def _targets(total: Decimal, breakdown: list[dict]) -> dict[str, Decimal]:
    """税率ごとに合わせる額。内訳が無ければ合計（税率なし）。内訳の合計が金額に足りない分は税率なしの行にする。"""
    out: dict[str, Decimal] = {}
    for row in breakdown or []:
        rate = _rate(row.get("rate"))
        amt = _int(row.get("taxable_incl"))
        if rate is None or amt is None or amt <= 0:
            continue
        out[rate] = out.get(rate, Decimal(0)) + amt
    rest = total - sum(out.values(), Decimal(0))
    if rest > 0:
        out[""] = out.get("", Decimal(0)) + rest
    return out


def _merge(rows: list[dict]) -> list[dict]:
    merged: dict[tuple, dict] = {}
    for r in rows:
        k = (r["account"], r["rate"])
        if k in merged:
            m = merged[k]
            m["amount"] += r["amount"]
            if r.get("items") and r["items"] not in m["items"]:
                m["items"] = (m["items"] + "・" + r["items"]).strip("・")[:60]
        else:
            merged[k] = {"account": r["account"], "rate": r["rate"], "amount": r["amount"], "items": (r.get("items") or "")[:60]}
    return list(merged.values())


def _out(rows: list[dict]) -> list[dict]:
    rows = [r for r in _merge(rows) if r["amount"] > 0]
    if len({r["account"] for r in rows}) < 2:
        return []
    rows.sort(key=lambda r: (-r["amount"], r["account"], r["rate"]))
    return [{"account": r["account"], "rate": r["rate"], "amount": str(int(r["amount"])), "items": r["items"]} for r in rows]


def normalize(raw, *, total, breakdown, account_keys: set[str] | None = None) -> list[dict]:
    """AI の行を、金額（税率ごとの内訳があればその額）に 1 円単位で合わせる。分けられないとき・科目が 1 つのときは []。"""
    total = _int(total) if total is not None else None
    if not raw or total is None or total <= 0:
        return []
    rows = []
    for x in raw:
        if not isinstance(x, dict):
            continue
        key = str(x.get("account") or x.get("key") or "")
        amt = _int(x.get("amount"))
        rate = _rate(x.get("rate"))
        if not key or (account_keys is not None and key not in account_keys) or amt is None or amt <= 0 or rate is None:
            continue
        rows.append({"account": key, "rate": rate, "amount": amt, "items": str(x.get("items") or "")})
    rows = _merge(rows)
    if len({r["account"] for r in rows}) < 2:
        return []
    targets = _targets(total, breakdown)
    if set(targets) == {""}:
        # レシートに税率の記載が無い: 行の税率は使わない（品名から税率を決めない）
        for r in rows:
            r["rate"] = ""
        rows = _merge(rows)
    else:
        known = [t for t in targets if t != ""]
        for r in rows:
            if r["rate"] not in targets:
                # 内訳に無い税率の行: 税率が 1 つだけのレシートならそれ、そうでなければ分けない
                if len(known) != 1:
                    return []
                r["rate"] = known[0]
        rows = _merge(rows)
    primary = max(rows, key=lambda r: r["amount"])["account"]
    out = []
    for rate, target in targets.items():
        group = [r for r in rows if r["rate"] == rate]
        if not group:
            # 行の無い税率（内訳の残り・読めなかった品目）は、いちばん大きい科目に入れる
            out.append({"account": primary, "rate": rate, "amount": target, "items": ""})
            continue
        base = sum((r["amount"] for r in group), Decimal(0))
        scaled = [{**r, "amount": (target * r["amount"] / base).quantize(Decimal(1), rounding=ROUND_FLOOR)} for r in group]
        rest = target - sum((r["amount"] for r in scaled), Decimal(0))
        max(scaled, key=lambda r: r["amount"])["amount"] += rest
        out.extend(scaled)
    return _out(out)


def validate(raw, *, accounts: dict, amount: Decimal, breakdown: list[dict]) -> list[dict]:
    """
    承認画面から送られた行を確かめる。accounts = その事業者の使える科目（key → Account）。
    科目が 1 つだけなら [] を返す（呼び出し側はその科目 1 つで入れる）。おかしいときは ApiError（400）。
    """
    if raw in (None, "") or raw == []:
        return []
    if not isinstance(raw, list):
        raise ApiError("validation_error", "科目ごとの内訳の形式が正しくありません。", details={"account_lines": "配列"})
    rows = []
    for i, x in enumerate(raw):
        if not isinstance(x, dict):
            raise ApiError("validation_error", "科目ごとの内訳の形式が正しくありません。", details={"account_lines": f"{i + 1} 行目"})
        key = str(x.get("account") or "")
        acc = accounts.get(key)
        if acc is None or not acc.is_active or acc.category not in ("expense", "cogs"):
            raise ApiError("validation_error", f"科目ごとの内訳の {i + 1} 行目の科目が使えません。", details={"account_lines": f"{i + 1} 行目の科目"})
        amt = _int(x.get("amount"))
        if amt is None or amt <= 0 or amt != amt.quantize(Decimal(1)):
            raise ApiError("validation_error", f"科目ごとの内訳の {i + 1} 行目の金額は 1 円以上の整数で入れてください。", details={"account_lines": f"{i + 1} 行目の金額"})
        rate = _rate(x.get("rate"))
        if rate is None:
            raise ApiError("validation_error", f"科目ごとの内訳の {i + 1} 行目の税率が正しくありません。", details={"account_lines": f"{i + 1} 行目の税率"})
        rows.append({"account": key, "rate": rate, "amount": amt, "items": str(x.get("items") or "")})
    total = sum((r["amount"] for r in rows), Decimal(0))
    if total != amount:
        raise ApiError("validation_error", f"科目ごとの内訳の合計 {total:,.0f}円 が金額 {amount:,.0f}円 と合いません。", details={"account_lines": "合計"})
    targets = _targets(amount, breakdown)
    if set(targets) != {""}:
        for rate, target in targets.items():
            got = sum((r["amount"] for r in rows if r["rate"] == rate), Decimal(0))
            if got != target:
                label = f"{rate}%" if rate else "税率なし"
                raise ApiError("validation_error", f"科目ごとの内訳の {label} の合計 {got:,.0f}円 が、税率ごとの内訳 {target:,.0f}円 と合いません。",
                               details={"account_lines": f"{label} の合計"})
        if any(r["rate"] not in targets for r in rows):
            raise ApiError("validation_error", "科目ごとの内訳に、税率ごとの内訳に無い税率があります。", details={"account_lines": "税率"})
    return _out(rows)


def primary_account(lines: list[dict]) -> str:
    """いちばん金額の大きい行の科目（一覧の表示・買掛金の科目などに使う代表の科目）。"""
    return max(lines, key=lambda r: Decimal(r["amount"]))["account"] if lines else ""
