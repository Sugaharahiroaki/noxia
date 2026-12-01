"""
商品ごとのバック（店舗共通）を、商品マスターの編集画面から簡単な形で読み書きする。

- 「この商品が入ったら、付けたキャストにいくら」。1 つにつき固定額（円 × 数量）か、売値の %。
  中身は既存の BackRule の店舗共通ルール（対象「商品」・employee なし）。付く相手は、注文のときに「誰に付けるか」で選んだ人
  （OrderLine.back_targets）。計算は backs.find_rule / compute_amount のまま（ここでは金額を計算しない）。
- 決めない（none）: その商品のルールを終わらせる。カテゴリ・カテゴリ種別・全商品のルールがあればそちらが付く（fallback で画面に知らせる）。
  「この商品だけバックなし」にしたいときは 0 円にする。
- % の基準額は売値そのまま（店舗の価格が税込なら税込、税抜なら税抜の金額。BackRule.basis を店舗設定に合わせて作る）。
  会計の値引きは割合で反映する（BackRule.include_discount の既定）。前からのルールがあれば、細かい条件（端数処理・確定のタイミングなど）は引き継ぐ。
- 値を変えると、それまでのルールを前の営業日で終わらせ、いまの営業日から新しいルールにする（designation_backs._apply と同じ）。
  付いたバック（BackEntry）は取引時点のルールを保存しているので、過去の分は変わらない。
- キャスト個人別のルール（「バック設定（詳しく）」で作るもの）には触らない。個人別は、対象がカテゴリや全商品でも店舗共通の商品のルールより
  優先（backs.find_rule）なので、この商品に個人別のルールが当たる人数を画面に知らせる（personal_rules）。
"""
from __future__ import annotations

from decimal import InvalidOperation

from apps.core.business_date import current_business_date
from apps.core.exceptions import ApiError
from apps.core.money import D

from .backs import models_q_effective_to
from .designation_backs import MAX_FIXED, _apply, _end, _percent
from .models import BackBasis, BackCalcType, BackRule, BackTargetType

MODES = ("none", BackCalcType.FIXED.value, BackCalcType.PERCENT.value)
# 商品のルールが無いときに付く店舗共通のルールの対象（backs._matches と同じ。具体的な順は BackRule.specificity）
FALLBACK_TARGETS = (BackTargetType.CATEGORY, BackTargetType.CATEGORY_KIND, BackTargetType.ALL_PRODUCTS)


def _price_basis(store) -> str:
    """売値そのままを基準額にする basis（backs.line_basis が税を足し引きしない組み合わせ）。"""
    return BackBasis.TAX_INCLUDED.value if store.settings.prices_include_tax else BackBasis.TAX_EXCLUDED.value


def _current(store, on_date, *, personal: bool, targets=(BackTargetType.PRODUCT,)):
    qs = BackRule.objects.filter(store=store, is_active=True, target_type__in=targets, effective_from__lte=on_date).filter(models_q_effective_to(on_date))
    return qs.filter(employee__isnull=not personal)


def _rules(store, product, on_date) -> list[BackRule]:
    """その商品にいま効いている店舗共通のルール（効く順。先頭が使われる。backs.find_rule と同じ順）。"""
    return sorted(_current(store, on_date, personal=False).filter(product=product), key=lambda r: (r.effective_from, r.id), reverse=True)


def _hits(rule: BackRule, product) -> bool:
    """そのルールがこの商品の注文に当たるか（backs._matches と同じ条件を、商品マスターの値で見る）。"""
    if rule.target_type == BackTargetType.PRODUCT:
        return rule.product_id == product.id
    if rule.target_type == BackTargetType.CATEGORY:
        return rule.category_id is not None and rule.category_id == product.category_id
    if rule.target_type == BackTargetType.CATEGORY_KIND:
        return bool(rule.category_kind) and rule.category_kind == product.category.kind
    return rule.target_type == BackTargetType.ALL_PRODUCTS


def _fallback(product, rules: list[BackRule]) -> dict | None:
    """商品のルールが無いときに付く店舗共通のルール（カテゴリ > カテゴリ種別 > 全商品）。rules は効く順。"""
    from apps.catalog.models import CategoryKind

    for r in rules:
        if not _hits(r, product):
            continue
        if r.target_type == BackTargetType.CATEGORY:
            label = f"カテゴリ「{product.category.name}」"
        elif r.target_type == BackTargetType.CATEGORY_KIND:
            label = f"種別「{dict(CategoryKind.choices).get(r.category_kind, r.category_kind)}」"
        else:
            label = "全商品"
        return {"mode": r.calc_type, "value": str(r.value), "label": label, "rule_name": r.name}
    return None


def payload(store) -> dict:
    """店舗の商品すべて（販売停止も含む）の、いまの営業日のバック。"""
    from apps.catalog.models import Product

    on_date = current_business_date(store)
    price_basis = _price_basis(store)
    best: dict[int, BackRule] = {}
    for r in sorted(_current(store, on_date, personal=False), key=lambda r: (r.effective_from, r.id), reverse=True):
        if r.product_id is not None:
            best.setdefault(r.product_id, r)
    # 個人別のルール（商品・カテゴリ・カテゴリ種別・全商品のどれでも、店舗共通の商品のルールより優先）
    personal = list(_current(store, on_date, personal=True, targets=(BackTargetType.PRODUCT, *FALLBACK_TARGETS)).filter(employee__is_active=True))
    others = sorted(_current(store, on_date, personal=False, targets=FALLBACK_TARGETS),
                    key=lambda r: (r.specificity(), r.effective_from, r.id), reverse=True)
    rows = []
    for p in Product.objects.filter(store=store).select_related("category").order_by("id"):
        r = best.get(p.id)
        rows.append({
            "product_id": p.id,
            "mode": r.calc_type if r else "none",
            "value": str(r.value) if r else None,
            "rule_id": r.id if r else None,
            "effective_from": r.effective_from.isoformat() if r else None,
            # 売値そのまま・値引き反映・サービス料なし 以外の条件（「バック設定（詳しく）」で決めたもの）が付いている
            "detailed": bool(r) and not (r.basis == price_basis and r.include_discount and not r.include_service_charge),
            # この商品に個人別のルールが当たる在籍中の人数
            "personal_rules": len({x.employee_id for x in personal if _hits(x, p)}),
            "fallback": None if r else _fallback(p, others),
        })
    return {"business_date": on_date.isoformat(), "backs": rows}


def _clean(store, raw) -> list[dict]:
    from apps.catalog.models import Product

    if not isinstance(raw, list):
        raise ApiError("validation_error", "バックの設定を一覧で指定してください。")
    items: list[tuple[int, dict]] = []
    seen: set[int] = set()
    for item in raw:
        try:
            pid = int(item.get("product_id")) if isinstance(item, dict) and not isinstance(item.get("product_id"), bool) else None
        except (TypeError, ValueError):
            pid = None
        if pid is None:
            raise ApiError("validation_error", "商品を指定してください。")
        if pid in seen:
            raise ApiError("validation_error", "同じ商品が 2 回指定されています。")
        seen.add(pid)
        mode = item.get("mode") or "none"
        if mode not in MODES:
            raise ApiError("validation_error", "バックの決め方は none / fixed / percent のどれかです。")
        row: dict = {"mode": mode}
        if mode == "percent":
            row["value"] = _percent(item.get("value"))
        elif mode == "fixed":
            try:
                value = D(str(item.get("value")).strip())
            except (InvalidOperation, ValueError, TypeError):
                raise ApiError("validation_error", "バックの金額を数字で入れてください。")
            if not value.is_finite() or value < 0:
                raise ApiError("validation_error", "バックの金額は 0 以上で入れてください。")
            if value != value.to_integral_value() or value > MAX_FIXED:
                raise ApiError("validation_error", "バックの金額は円単位（整数）で入れてください。")
            row["value"] = value
        items.append((pid, row))
    # 別の店舗・別の会社の商品の ID は受け付けない
    products = {p.id: p for p in Product.objects.filter(store=store, id__in=seen)}
    if len(products) != len(seen):
        raise ApiError("validation_error", "この店舗の商品を指定してください。")
    return [{"product": products[pid], **row} for pid, row in items]


def _describe(rule: BackRule | None) -> str | None:
    if rule is None:
        return None
    return f"売値の {rule.value}%" if rule.calc_type == BackCalcType.PERCENT else f"1 つにつき {rule.value}円"


def save(store, user, raw) -> dict:
    """
    指定した商品だけ変える（指定しない商品はそのまま）。[{product_id, mode: none | fixed | percent, value}]。
    変更点を {商品名: {product_id, before, after}} で返す（操作履歴用）。呼び出し側でトランザクションを張ること。
    """
    rows = _clean(store, raw)
    on_date = current_business_date(store)
    changes: dict[str, dict] = {}
    for row in rows:
        product = row["product"]
        rules = _rules(store, product, on_date)
        cur = rules[0] if rules else None
        before = _describe(cur)
        if row["mode"] == "none":
            for r in rules:
                _end(r, on_date)
            if cur is not None:
                changes[product.name] = {"product_id": product.id, "before": before, "after": None}
            continue
        fields = {"calc_type": row["mode"], "value": row["value"]}
        if cur is None:
            fields["basis"] = _price_basis(store)
        after = _apply(store, user, BackTargetType.PRODUCT.value, rules, fields, on_date, note="商品マスターから登録",
                       name=f"{product.name[:60]}のバック（店舗共通）", extra={"product": product})
        if after is not None:
            changes[product.name] = {"product_id": product.id, "before": before, "after": _describe(after)}
    return changes
