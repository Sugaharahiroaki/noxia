"""
会計金額の計算（Django 側を正とする。浮動小数点は使わない）。

計算手順:
 1. 有効な明細を税率ごとにまとめる（値引きは負の明細として同じ税率グループに入る）。
 2. サービス料を計算する（対象明細・値引き反映・順序は店舗設定）。
    - 価格が税込(内税)の場合: 税込基準額 × 料率。サービス料自体も標準税率の税込金額として扱う。
    - 価格が税抜(外税)の場合:
        before_tax: 税抜基準額 × 料率。サービス料に標準税率の消費税がかかる。
        after_tax : 税込基準額 × 料率。サービス料には消費税をかけない。
 3. 税率グループごとに税額を計算する（丸め方は店舗設定: 既定は切り捨て）。
 4. 合計を丸め単位・丸め方で丸める。差分は「端数調整」として保存し、税額は変えない。
 5. カード払いの手数料（店舗設定 card_fee_rate。0 = なし）: 4 の合計（TAX・サービス料込みの請求額）のうち、カードで払う分に
    料率をかけて上乗せする（円未満切り捨て）。現金＋カードはカードで払う分（card_base）だけ。会計ごとに外せる（card_fee_waived）。
    手数料は標準税率の税込金額として、その税率の税額に含める（税率ごとの端数処理は 1 回のまま）。

サービス料をかけない伝票（no_service_charge）: セット構成の「サービス料をかけない」のセットが入った伝票（例: ガールズバーの店の
バー料金のセット）。2 を飛ばし、サービス料 0・使った料率 0 とする。消費税・合計の丸め・カード払いの手数料はいつもどおり。
伝票がそうかは services.visit_no_service_charge が決める（ここはフラグを受け取るだけ）。

サービス料率は支払方法で変えられる（店舗設定の service_charge_rate_cash / _card / _receivable。null は標準の料率）。
 - 会計の料率: カードを含む支払い（現金＋カードも）はカード、ツケを含めばツケ、それ以外は現金（rate_method_for_payments）。
 - 支払方法が決まる前（ホール・卓詳細・入店の見積）は標準の料率（method=None）。カードの手数料も method="card" のときだけ。
 - バックの計算は支払方法で変えない（confirm_checkout が標準の料率を渡す。会計全体が基準のバックはカードの手数料を除く）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterable

from apps.core.money import D, ZERO, percent_of, round_yen, tax_from_included, tax_on_excluded

COURSE_TYPES = {"course_set", "extension", "course_change", "charge"}  # チャージはサービス料の対象ではセットと同じ扱い
PRODUCT_TYPES = {"product"}
FEE_TYPES = {"nomination", "jounai", "yobi", "douhan", "seat_move", "catch"}

# 支払方法 → 店舗設定の料率の項目
RATE_FIELDS = {"cash": "service_charge_rate_cash", "card": "service_charge_rate_card", "receivable": "service_charge_rate_receivable"}
RATE_METHODS = tuple(RATE_FIELDS)


def service_charge_rate_for(st, method: str | None) -> Decimal:
    """支払方法のサービス料率。method なし・その支払方法の料率が未設定なら標準の料率。"""
    field = RATE_FIELDS.get(method or "")
    value = getattr(st, field, None) if field else None
    return D(value) if value is not None else D(st.service_charge_rate)


def rate_method_for_payments(methods) -> str:
    """会計の支払方法の組み合わせ → 料率を決める支払方法。カードを含めばカード（現金＋カードも）、次にツケ、それ以外は現金。"""
    methods = set(methods)
    if "card" in methods:
        return "card"
    if "receivable" in methods:
        return "receivable"
    return "cash"


def card_fee_rate_for(st) -> Decimal:
    """カード払いの手数料率（%）。0 = 手数料なし。"""
    return D(getattr(st, "card_fee_rate", None) or ZERO)


def has_method_rates(st, no_service_charge: bool = False) -> bool:
    """
    支払方法で金額が変わるか（カード払いの手数料がある、またはサービス料が有効で標準と違う料率の支払方法がある）。
    no_service_charge: サービス料をかけない伝票。サービス料率の違いでは金額が変わらないので、手数料があるときだけ。
    """
    if card_fee_rate_for(st) > 0:
        return True
    if no_service_charge or not st.service_charge_enabled:
        return False
    standard = D(st.service_charge_rate)
    return any(service_charge_rate_for(st, m) != standard for m in RATE_METHODS)


@dataclass
class LineInput:
    id: int | None
    line_type: str
    amount: Decimal
    tax_rate: Decimal
    tax_included: bool


@dataclass
class BillTotals:
    subtotal: Decimal = ZERO                 # 値引き前の明細合計（入力金額ベース）
    discount_total: Decimal = ZERO           # 値引き合計（正の値）
    service_charge: Decimal = ZERO           # サービス料（表示金額: 内税なら税込、外税なら税抜）
    service_charge_tax: Decimal = ZERO       # サービス料にかかる税（外税 before_tax のときのみ別建て）
    tax_total: Decimal = ZERO
    tax_breakdown: list[dict] = field(default_factory=list)
    total_before_rounding: Decimal = ZERO
    rounding_adjustment: Decimal = ZERO
    total: Decimal = ZERO
    total_excl_tax: Decimal = ZERO
    breakdown: dict = field(default_factory=dict)
    settings_snapshot: dict = field(default_factory=dict)
    method: str = ""                         # 料率を決めた支払方法（"" = 標準の料率）
    service_charge_rate: Decimal = ZERO      # 使った料率（サービス料が無効なら 0）
    by_method: dict = field(default_factory=dict)  # 支払方法ごとの金額（支払方法で金額が変わる店だけ。services.quote が入れる）
    # カード払いの手数料（method="card" で店舗の料率が 0 より大きいときだけ。total に含む）
    card_fee_rate: Decimal = ZERO            # 店舗の料率（外したときも出す。0 = 手数料のない会計）
    card_fee_waived: bool = False            # この会計では外した
    card_fee_base: Decimal = ZERO            # 手数料をかけた金額（カードで払う分の、手数料の前の金額）
    card_fee: Decimal = ZERO                 # 手数料
    card_amount: Decimal = ZERO              # カードで決済する金額（card_fee_base + card_fee）
    amount_before_card_fee: Decimal = ZERO   # 手数料の前の請求額（4 の合計）

    def as_dict(self) -> dict:
        return {
            "method": self.method,
            "service_charge_rate": str(self.service_charge_rate),
            "card_fee_rate": str(self.card_fee_rate),
            "card_fee_waived": self.card_fee_waived,
            "card_fee_base": str(self.card_fee_base),
            "card_fee": str(self.card_fee),
            "card_amount": str(self.card_amount),
            "amount_before_card_fee": str(self.amount_before_card_fee),
            "by_method": self.by_method,
            "subtotal": str(self.subtotal),
            "discount_total": str(self.discount_total),
            "service_charge": str(self.service_charge),
            "service_charge_tax": str(self.service_charge_tax),
            "tax_total": str(self.tax_total),
            "tax_breakdown": self.tax_breakdown,
            "total_before_rounding": str(self.total_before_rounding),
            "rounding_adjustment": str(self.rounding_adjustment),
            "total": str(self.total),
            "total_excl_tax": str(self.total_excl_tax),
            "breakdown": {k: str(v) for k, v in self.breakdown.items()},
            "settings_snapshot": self.settings_snapshot,
        }


def settings_snapshot(st, method: str | None = None) -> dict:
    """会計に残す計算条件。service_charge_rate は実際に使った料率、service_charge_method はそれを決めた支払方法。"""
    return {
        "price_basis": st.price_basis,
        "prices_include_tax": st.prices_include_tax,
        "default_tax_rate": str(st.default_tax_rate),
        "service_charge_enabled": st.service_charge_enabled,
        "service_charge_rate": str(service_charge_rate_for(st, method)),
        "service_charge_method": method or "",
        "service_charge_rate_standard": str(st.service_charge_rate),
        "service_charge_target": st.service_charge_target,
        "service_charge_order": st.service_charge_order,
        "service_charge_after_discount": st.service_charge_after_discount,
        "tax_rounding": st.tax_rounding,
        "tax_rounding_unit": st.tax_rounding_unit,
        "service_charge_rounding": st.service_charge_rounding,
        "service_charge_rounding_unit": st.service_charge_rounding_unit,
        "total_rounding_unit": st.total_rounding_unit,
        "total_rounding_mode": st.total_rounding_mode,
        "card_fee_rate": str(card_fee_rate_for(st)),
    }


def _sc_applies(line_type: str, target: str) -> bool:
    if target == "course_only":
        return line_type in COURSE_TYPES
    if target == "products_only":
        return line_type in PRODUCT_TYPES
    return True


def compute_totals(lines: Iterable[LineInput], st, method: str | None = None, *, card_base=None, card_fee_waived: bool = False,
                   no_service_charge: bool = False) -> BillTotals:
    """
    method: 料率を決める支払方法（cash / card / receivable）。None なら標準の料率。
    card_base: カードで払う分（手数料の前）。None = 全額カード。現金＋カードのときに渡す（0〜手数料の前の請求額に収める）。
    card_fee_waived: この会計ではカード払いの手数料を外す。card_base・card_fee_waived は method="card" のときだけ使う。
    no_service_charge: サービス料をかけない伝票（サービス料 0。消費税・丸め・カード払いの手数料はいつもどおり）。
    """
    if method is not None and method not in RATE_FIELDS:
        raise ValueError(f"unknown payment method: {method}")
    lines = list(lines)
    t = BillTotals()
    t.settings_snapshot = settings_snapshot(st, method)
    t.method = method or ""
    sc_rate = ZERO if no_service_charge else service_charge_rate_for(st, method)
    t.service_charge_rate = sc_rate if st.service_charge_enabled else ZERO
    if no_service_charge:
        # 会計に残す計算条件にも、この伝票はサービス料をかけなかったことを残す（使った料率は 0）
        t.settings_snapshot["no_service_charge"] = True
        t.settings_snapshot["service_charge_rate"] = "0"
    tax_mode = st.tax_rounding
    tax_unit = int(st.tax_rounding_unit or 1)
    default_rate = D(st.default_tax_rate)

    # --- 1. 税率グループ ---
    groups: dict[Decimal, dict] = {}

    def grp(rate: Decimal) -> dict:
        rate = D(rate).quantize(Decimal("0.01"))
        if rate not in groups:
            groups[rate] = {"incl": ZERO, "excl": ZERO}
        return groups[rate]

    breakdown: dict[str, Decimal] = {}
    for ln in lines:
        amt = D(ln.amount)
        breakdown[ln.line_type] = breakdown.get(ln.line_type, ZERO) + amt
        if ln.line_type == "discount":
            t.discount_total += -amt
        else:
            t.subtotal += amt
        g = grp(ln.tax_rate)
        if ln.tax_included:
            g["incl"] += amt
        else:
            g["excl"] += amt
    t.breakdown = breakdown

    # --- 2. サービス料 ---
    sc = ZERO
    sc_tax = ZERO
    if st.service_charge_enabled and sc_rate > 0:
        basis_incl = ZERO
        basis_excl = ZERO
        for ln in lines:
            if ln.line_type == "discount":
                if not st.service_charge_after_discount:
                    continue
            elif not _sc_applies(ln.line_type, st.service_charge_target):
                continue
            amt = D(ln.amount)
            if ln.tax_included:
                basis_incl += amt
            else:
                basis_excl += amt
        sc_mode = st.service_charge_rounding
        sc_unit = int(st.service_charge_rounding_unit or 1)
        if st.prices_include_tax:
            # 内税: 税込基準額 × 料率。外税明細が混在していれば税込換算して合算する。
            mixed_incl = basis_incl
            if basis_excl:
                mixed_incl += basis_excl + tax_on_excluded(basis_excl, default_rate, tax_mode, tax_unit)
            sc = percent_of(mixed_incl, sc_rate, sc_mode, sc_unit)
            if sc:
                grp(default_rate)["incl"] += sc
        else:
            if st.service_charge_order == "after_tax":
                base = basis_excl + tax_on_excluded(basis_excl, default_rate, tax_mode, tax_unit) + basis_incl
                sc = percent_of(base, sc_rate, sc_mode, sc_unit)
                # 税をかけない: 税率0のグループとして加える
                if sc:
                    grp(ZERO)["excl"] += sc
            else:
                base = basis_excl
                if basis_incl:
                    base += basis_incl - tax_from_included(basis_incl, default_rate, tax_mode, tax_unit)
                sc = percent_of(base, sc_rate, sc_mode, sc_unit)
                if sc:
                    grp(default_rate)["excl"] += sc
                    sc_tax = tax_on_excluded(sc, default_rate, tax_mode, tax_unit)
    t.service_charge = sc
    t.service_charge_tax = sc_tax

    # --- 3. 税額 ---
    def taxes() -> tuple[list[dict], Decimal, Decimal]:
        total_incl = ZERO
        tax_total = ZERO
        rows = []
        for rate in sorted(groups.keys(), reverse=True):
            g = groups[rate]
            tax_in = tax_from_included(g["incl"], rate, tax_mode, tax_unit)
            tax_ex = tax_on_excluded(g["excl"], rate, tax_mode, tax_unit)
            excl = (g["incl"] - tax_in) + g["excl"]
            tax = tax_in + tax_ex
            incl = excl + tax
            if g["incl"] == 0 and g["excl"] == 0:
                continue
            rows.append({
                "rate": str(rate),
                "taxable_excl": str(excl),
                "tax": str(tax),
                "total_incl": str(incl),
            })
            total_incl += incl
            tax_total += tax
        return rows, total_incl, tax_total

    t.tax_breakdown, total_incl, t.tax_total = taxes()
    t.total_before_rounding = total_incl

    # --- 4. 合計の丸め ---
    total = round_yen(total_incl, st.total_rounding_mode, int(st.total_rounding_unit or 1))
    t.rounding_adjustment = total - total_incl
    t.amount_before_card_fee = total

    # --- 5. カード払いの手数料（TAX・サービス料込みの請求額のうち、カードで払う分に上乗せ） ---
    fee_rate = card_fee_rate_for(st)
    if method == "card":
        base = total if card_base is None else min(max(D(card_base), ZERO), total)
        base = max(base, ZERO)
        t.card_fee_base = base
        t.card_amount = base
        if fee_rate > 0:
            t.card_fee_rate = fee_rate
            t.card_fee_waived = bool(card_fee_waived)
            t.settings_snapshot["card_fee_waived"] = t.card_fee_waived
            t.settings_snapshot["card_fee_base"] = str(base)
            if not card_fee_waived:
                fee = percent_of(base, fee_rate, "floor", 1)
                if fee > 0:
                    # 標準税率の税込金額として足し、税額を計算し直す（税率ごとの端数処理は 1 回）
                    grp(default_rate)["incl"] += fee
                    t.tax_breakdown, _incl, t.tax_total = taxes()
                    t.card_fee = fee
                    t.card_amount = base + fee
                    total += fee
    t.total = total
    t.total_excl_tax = total - t.tax_total
    return t


def line_inputs_from_orderlines(order_lines) -> list[LineInput]:
    return [
        LineInput(id=ol.id, line_type=ol.line_type, amount=D(ol.amount), tax_rate=D(ol.tax_rate), tax_included=ol.tax_included)
        for ol in order_lines
    ]
