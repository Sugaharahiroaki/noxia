"""
バック計算。

- 「お客様に請求する料金（明細）」と「従業員へのバック（BackEntry）」を分ける。
- ルールの優先順位: 個人別 > 店舗共通。対象の具体性: 商品 > カテゴリ > カテゴリ種別 > 全商品。
- 計算条件はエントリにスナップショットし、後から設定を変えても確定済みの集計は変わらない。
- 複数従業員への分配: share_type=percent は合計100%を検証、fixed は固定額をそのまま付与。
- 取消・返金・担当変更は打消しエントリ（負の金額）で履歴を残す。
- 役割がオーナーの人にはバックを付けない（roles.py）。明細の担当（back_targets）と料金はそのまま残り、エントリだけ作らない。
"""
from __future__ import annotations

from decimal import Decimal

from django.utils import timezone

from apps.core.business_date import business_date_now, current_business_date
from apps.core.exceptions import ApiError
from apps.core.money import D, ZERO, HUNDRED, percent_of, round_yen, tax_from_included

from .models import BackCalcType, BackEntry, BackEntryStatus, BackRule, BackTargetType, SubtotalBackBasis, SubtotalBackSplit
from .roles import owner_ids


FEE_KINDS = ("nomination", "jounai", "yobi", "douhan", "seat_move", "catch")


def validate_targets(targets: list[dict], line_amount: Decimal) -> list[dict]:
    """[{employee, share_type, share_value}] を検証して正規化する。"""
    if not targets:
        return []
    seen = set()
    cleaned = []
    percent_sum = ZERO
    for t in targets:
        emp = t["employee"]
        if emp.id in seen:
            raise ApiError("validation_error", "同じ従業員が複数回指定されています。")
        seen.add(emp.id)
        share_type = t.get("share_type") or "percent"
        if share_type not in ("percent", "fixed"):
            raise ApiError("validation_error", "分配方法は percent または fixed を指定してください。")
        value = D(t.get("share_value", 100 if share_type == "percent" else 0))
        if value < 0:
            raise ApiError("validation_error", "分配値は0以上で指定してください。")
        if share_type == "percent":
            percent_sum += value
        cleaned.append({"employee": emp, "share_type": share_type, "share_value": value})
    percent_targets = [t for t in cleaned if t["share_type"] == "percent"]
    if percent_targets and percent_sum != HUNDRED:
        raise ApiError("validation_error", f"割合分配の合計は100%にしてください（現在 {percent_sum}%）。")
    fixed_sum = sum((t["share_value"] for t in cleaned if t["share_type"] == "fixed"), ZERO)
    if fixed_sum > abs(D(line_amount)) and D(line_amount) != 0:
        raise ApiError("validation_error", "固定額バックの合計が明細金額を超えています。")
    return cleaned


def find_rule(store, employee, line, on_date) -> BackRule | None:
    from django.db.models import Q

    qs = BackRule.objects.filter(store=store, is_active=True, effective_from__lte=on_date).filter(
        models_q_effective_to(on_date)
    ).filter(Q(employee=employee) | Q(employee__isnull=True))
    candidates = [rule for rule in qs if _matches(rule, line)]
    if not candidates:
        return None
    candidates.sort(key=lambda r: (r.employee_id is not None, r.specificity(), r.effective_from, r.id), reverse=True)
    return candidates[0]


def models_q_effective_to(on_date):
    from django.db.models import Q
    return Q(effective_to__isnull=True) | Q(effective_to__gte=on_date)


def _matches(rule: BackRule, line) -> bool:
    lt = line.line_type
    if lt == "nomination":
        return rule.target_type == BackTargetType.NOMINATION
    if lt == "jounai":
        return rule.target_type == BackTargetType.JOUNAI
    if lt == "yobi":
        return rule.target_type == BackTargetType.YOBI
    if lt == "douhan":
        return rule.target_type == BackTargetType.DOUHAN
    if lt == "seat_move":
        return rule.target_type == BackTargetType.SEAT_MOVE
    if lt == "catch":
        return rule.target_type == BackTargetType.CATCH
    if lt != "product":
        return False
    if rule.target_type == BackTargetType.ALL_PRODUCTS:
        return True
    if rule.target_type == BackTargetType.PRODUCT:
        return rule.product_id is not None and rule.product_id == line.product_id
    if rule.target_type == BackTargetType.CATEGORY:
        return rule.category_id is not None and rule.category_id == line.category_id_snapshot
    if rule.target_type == BackTargetType.CATEGORY_KIND:
        return bool(rule.category_kind) and rule.category_kind == line.category_kind
    return False


def line_basis(line, rule: BackRule, discount_ratio: Decimal = Decimal("1"), service_charge_rate: Decimal = ZERO) -> Decimal:
    amount = D(line.amount)
    if rule.basis == "tax_excluded" and line.tax_included:
        amount = amount - tax_from_included(amount, line.tax_rate, "floor")
    elif rule.basis == "tax_included" and not line.tax_included:
        amount = amount + round_yen(amount * D(line.tax_rate) / HUNDRED, "floor")
    if rule.include_discount and discount_ratio != 1:
        amount = round_yen(amount * discount_ratio, "floor")
    if rule.include_service_charge and service_charge_rate:
        amount = amount + percent_of(amount, service_charge_rate, "floor")
    return amount


def compute_amount(rule: BackRule, basis: Decimal, share: dict, quantity: Decimal) -> Decimal:
    if share["share_type"] == "fixed":
        return round_yen(share["share_value"], rule.rounding)
    if rule.calc_type == BackCalcType.FIXED:
        full = D(rule.value) * D(quantity)
    else:
        full = D(basis) * D(rule.value) / HUNDRED
    return round_yen(full * share["share_value"] / HUNDRED, rule.rounding)


def _live_entries(line):
    """有効なエントリ（打消し済み・打消しエントリ自体・取消状態を除く）。"""
    return BackEntry.objects.filter(
        order_line=line, status__in=[BackEntryStatus.PENDING, BackEntryStatus.CONFIRMED], reversal_of__isnull=True, reversals__isnull=True
    )


def create_entries_for_line(line, *, user, business_date, default_timing: str, now=None) -> list[BackEntry]:
    """注文時: 対象従業員ごとにルールを解決してエントリを作る（timing=order なら即確定）。"""
    now = now or timezone.now()
    entries = []
    store = line.store
    kind = line.line_type if line.line_type in FEE_KINDS else "product"
    owners = owner_ids(store)
    for target in line.back_targets.select_related("employee"):
        if target.employee_id in owners:
            # オーナーの分は付けない（折半なら、ほかの人は自分の割合の分だけ付く）
            continue
        rule = find_rule(store, target.employee, line, business_date)
        if rule is None:
            continue
        share = {"share_type": target.share_type, "share_value": D(target.share_value)}
        basis = line_basis(line, rule)
        amount = compute_amount(rule, basis, share, line.quantity)
        timing = rule.confirm_timing or default_timing
        entry = BackEntry.objects.create(
            store=store, employee=target.employee, visit=line.visit, order_line=line, kind=kind, business_date=business_date,
            basis_amount=basis, share_percent=share["share_value"] if share["share_type"] == "percent" else ZERO,
            amount=amount, rule=rule, rule_snapshot=rule.snapshot(),
            status=BackEntryStatus.CONFIRMED if timing == "order" else BackEntryStatus.PENDING,
            confirm_timing=timing, confirmed_at=now if timing == "order" else None, created_by=user,
        )
        entries.append(entry)
    return entries


def settle_entries_for_checkout(checkout, lines, *, user, discount_ratio: Decimal, service_charge_rate: Decimal, has_receivable: bool, now=None):
    """
    会計確定時: 対象明細の未確定エントリを再計算して確定する。
    timing=payment で未収がある場合は、未収回収完了まで未確定のまま checkout に関連付ける。
    """
    now = now or timezone.now()
    for line in lines:
        if line.line_type != "product" and line.line_type not in FEE_KINDS:
            continue
        live = list(_live_entries(line).select_related("rule", "employee"))
        if not live and line.back_targets.exists():
            live = create_entries_for_line(line, user=user, business_date=checkout.business_date, default_timing="checkout", now=now)
        for entry in live:
            entry.checkout = checkout
            entry.business_date = checkout.business_date
            if entry.status == BackEntryStatus.PENDING:
                rule = entry.rule
                if rule is not None:
                    share = {"share_type": "percent" if entry.share_percent else "fixed",
                             "share_value": entry.share_percent if entry.share_percent else entry.amount}
                    if share["share_type"] == "percent":
                        entry.basis_amount = line_basis(line, rule, discount_ratio, service_charge_rate)
                        entry.amount = compute_amount(rule, entry.basis_amount, share, line.quantity)
                if entry.confirm_timing == "payment" and has_receivable:
                    pass  # 未収回収で確定
                else:
                    entry.status = BackEntryStatus.CONFIRMED
                    entry.confirmed_at = now
            entry.save()
    create_subtotal_entries(checkout, lines, user=user, has_receivable=has_receivable, now=now)


# 会計に対するバック（会計の何%）。種類ごとにルールの対象がある。
# 1 人に 1 会計 1 件（同じ人が 1 つの会計で本指名と場内など複数の種類を持つときは、並びの先の種類のルール）。BackEntry.kind は集計の区分
SUBTOTAL_BACKS = (
    # (BackEntry.kind, ((明細種別, ルールの対象), ...))
    ("yobi_subtotal", (("nomination", BackTargetType.NOMINATION_SUBTOTAL), ("yobi", BackTargetType.YOBI_SUBTOTAL),
                       ("jounai", BackTargetType.JOUNAI_SUBTOTAL))),
    ("douhan_subtotal", (("douhan", BackTargetType.DOUHAN_SUBTOTAL),)),
    # 席移動・キャッチは種類ごとに別のバック（ほかの種類のバックがある人にも上乗せで付く）
    ("seat_move_subtotal", (("seat_move", BackTargetType.SEAT_MOVE_SUBTOTAL),)),
    ("catch_subtotal", (("catch", BackTargetType.CATCH_SUBTOTAL),)),
)


def find_subtotal_rule(store, employee, target_type, on_date) -> BackRule | None:
    from django.db.models import Q

    qs = BackRule.objects.filter(store=store, is_active=True, target_type=target_type, effective_from__lte=on_date).filter(
        models_q_effective_to(on_date)).filter(Q(employee=employee) | Q(employee__isnull=True))
    rules = sorted(qs, key=lambda r: (r.employee_id is not None, r.effective_from, r.id), reverse=True)
    return rules[0] if rules else None


SET_EXTENSION_LINE_TYPES = ("course_set", "course_change", "extension")


def subtotal_back_base(checkout, rule: BackRule) -> Decimal:
    """
    伝票の小計に対するバックの基準額（ルールの subtotal_basis）。金額は会計の確定時に保存した値（Checkout）から取る。
      subtotal      = 会計の小計（TAX・サービス料の前）。「値引きを反映」なら値引き後
      set_extension = セット＋延長（＋無制限への変更）の明細の合計。「値引きを反映」なら会計の値引きを小計の割合で按分して引く
      total         = 請求額（TAX・サービス料・端数処理の後。値引きは常に反映済み。カード払いの手数料は除く）
    """
    subtotal = D(checkout.subtotal)
    discount = D(checkout.discount_total)
    if rule.subtotal_basis == SubtotalBackBasis.TOTAL:
        # カード払いの手数料は除く（バックは支払方法で変えない）
        return D(checkout.total) - D(getattr(checkout, "card_fee", None) or 0)
    if rule.subtotal_basis == SubtotalBackBasis.SET_EXTENSION:
        bd = checkout.breakdown or {}
        base = sum((D(bd.get(k) or 0) for k in SET_EXTENSION_LINE_TYPES), ZERO)
        if rule.include_discount and subtotal > 0 and discount > 0:
            base = round_yen(base - base * discount / subtotal, "floor")
        return base
    return subtotal - (discount if rule.include_discount else ZERO)


def create_subtotal_entries(checkout, lines, *, user, has_receivable: bool = False, now=None) -> list[BackEntry]:
    """
    会計の確定時: この会計に入った 本指名・場内指名・呼び／同伴 の明細の対象の人に、会計に対するバックを付ける。
    ルール（対象「本指名／場内指名／呼び／同伴のある会計」）が無ければ何も作らない（既存の店舗の結果は変わらない）。
      基準額 = ルールの基準（会計全体の小計／セット＋延長／請求額。subtotal_back_base）。
      対象が複数人なら、ルールの分け方で 均等割り（円未満切り捨て・余りは先頭の人）か、それぞれに半分（ダブル指名。3 人以上でも半分ずつ）か、
      それぞれに全額。人数は、そのグループの明細に付いた人全員（バックのルールが無い人・役割がオーナーの人も数える）。
      役割がオーナーの人には付けない（その人の分は店に残る。ほかの人の取り分は増えない）。
      金額   = 基準額 × 率（%）。固定額のルールは 1 会計あたりの額。丸めはルールの設定。
    取消・返金・会計の削除は、会計に結び付いたエントリとして既存の処理（打消し／削除）に乗る。
    """
    now = now or timezone.now()
    created = []
    store = checkout.store
    owners = owner_ids(store)
    for kind, by_type in SUBTOTAL_BACKS:
        employees = {}
        types_of: dict[int, set] = {}
        line_types = {lt for lt, _ in by_type}
        for line in lines:
            if line.line_type in line_types:
                for t in line.back_targets.select_related("employee"):
                    employees[t.employee_id] = t.employee
                    types_of.setdefault(t.employee_id, set()).add(line.line_type)
        if not employees:
            continue
        ids = sorted(employees)
        for i, eid in enumerate(ids):
            if eid in owners:
                continue
            emp = employees[eid]
            rule = None
            for line_type, target_type in by_type:
                if line_type in types_of[eid]:
                    rule = find_subtotal_rule(store, emp, target_type, checkout.business_date)
                    if rule is not None:
                        break
            if rule is None:
                continue
            base = subtotal_back_base(checkout, rule)
            if rule.split_mode == SubtotalBackSplit.FULL_EACH:
                basis = base
            elif rule.split_mode == SubtotalBackSplit.HALF_EACH:
                # ダブル指名など: 2 人以上なら、それぞれ会計の半分（3 人でも半分ずつ。円未満切り捨て）。1 人なら全額
                basis = base if len(ids) == 1 else round_yen(base / 2, "floor")
            else:
                each = round_yen(base / len(ids), "floor")
                basis = each + (base - each * len(ids) if i == 0 else ZERO)
            amount = round_yen(D(rule.value), rule.rounding) if rule.calc_type == BackCalcType.FIXED else round_yen(basis * D(rule.value) / HUNDRED, rule.rounding)
            timing = rule.confirm_timing or "checkout"
            pending = timing == "payment" and has_receivable
            created.append(BackEntry.objects.create(
                store=store, employee=emp, visit=checkout.visit, checkout=checkout, kind=kind, business_date=checkout.business_date,
                basis_amount=basis, share_percent=ZERO, amount=amount, rule=rule, rule_snapshot=rule.snapshot(),
                status=BackEntryStatus.PENDING if pending else BackEntryStatus.CONFIRMED, confirm_timing=timing,
                confirmed_at=None if pending else now, created_by=user,
            ))
    return created


def undo_entries_for_checkout(checkout):
    """
    会計の削除（記録ごと消す）: 打消しエントリは作らず、会計前の状態に戻す。
    - 会計のときに作られたエントリは消す（もう一度会計すると作り直される）
    - 注文のときからあったエントリは、会計との結び付きを外し、会計で確定したものは未確定に戻す（注文時確定のものはそのまま）
    - 打消しの関係があるエントリは、結び付きを外すだけ（履歴を壊さない）
    """
    from apps.core.models import BackConfirmTiming

    for e in BackEntry.objects.select_for_update().filter(checkout=checkout):
        if e.reversal_of_id or e.reversals.exists():
            BackEntry.objects.filter(pk=e.pk).update(checkout=None)
            continue
        if checkout.confirmed_at and e.created_at >= checkout.confirmed_at:
            e.delete()
            continue
        e.checkout = None
        if e.status == BackEntryStatus.CONFIRMED and e.confirm_timing != BackConfirmTiming.ORDER:
            e.status = BackEntryStatus.PENDING
            e.confirmed_at = None
        e.save(update_fields=["checkout", "status", "confirmed_at"])


def confirm_payment_timing_entries(checkout, *, now=None):
    now = now or timezone.now()
    BackEntry.objects.filter(checkout=checkout, status=BackEntryStatus.PENDING, confirm_timing="payment").update(
        status=BackEntryStatus.CONFIRMED, confirmed_at=now
    )


def reverse_entries(entries, *, user, reason: str, now=None):
    """確定済みは打消しエントリを作成、未確定は取消状態にする。"""
    now = now or timezone.now()
    created = []
    for entry in entries:
        if entry.status == BackEntryStatus.REVERSED or entry.reversals.exists():
            continue
        entry.reason = (entry.reason + " / " if entry.reason else "") + reason
        if entry.status == BackEntryStatus.CONFIRMED:
            # 確定済みは元のエントリを残し、打消し（負の金額）を打消し日の営業日に計上する → 合計は 0 になる
            created.append(BackEntry.objects.create(
                store=entry.store, employee=entry.employee, visit=entry.visit, order_line=entry.order_line, checkout=entry.checkout,
                kind=entry.kind, business_date=current_business_date(entry.store), basis_amount=entry.basis_amount, share_percent=entry.share_percent,
                amount=-entry.amount, rule=entry.rule, rule_snapshot=entry.rule_snapshot, status=BackEntryStatus.CONFIRMED,
                confirm_timing=entry.confirm_timing, confirmed_at=now, reversal_of=entry, reason=reason, created_by=user,
            ))
            entry.save(update_fields=["reason"])
        else:
            # 未確定は確定前なので取消状態にするだけ（集計対象外）
            entry.status = BackEntryStatus.REVERSED
            entry.save(update_fields=["status", "reason"])
    return created


def reverse_entries_for_line(line, *, user, reason: str):
    return reverse_entries(list(_live_entries(line)), user=user, reason=reason)


def reverse_entries_for_checkout(checkout, *, user, reason: str):
    qs = BackEntry.objects.filter(
        checkout=checkout, status__in=[BackEntryStatus.PENDING, BackEntryStatus.CONFIRMED], reversal_of__isnull=True, reversals__isnull=True
    )
    return reverse_entries(list(qs), user=user, reason=reason)
