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
from types import SimpleNamespace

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
    if getattr(line, "uncharged_fee", None) is not None:
        # 会計のあとに付けた呼び・同伴など: お客様への請求は 0 円だが、バックは会計の前に付けたときと同じ料金で計算する
        amount = D(line.uncharged_fee) * D(line.quantity)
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
    _settle_line_entries(checkout, lines, user=user, discount_ratio=discount_ratio, service_charge_rate=service_charge_rate,
                         has_receivable=has_receivable, now=now)
    create_subtotal_entries(checkout, lines, user=user, has_receivable=has_receivable, now=now)


def _settle_line_entries(checkout, lines, *, user, discount_ratio: Decimal, service_charge_rate: Decimal, has_receivable: bool, now):
    """明細ごとのバック（1 回ごと・商品）を会計に結び付けて確定する。エントリが無い明細はここで作る。"""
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
    return [_create_subtotal_entry(checkout, p, user=user, has_receivable=has_receivable, now=now)
            for p in _plan_subtotal_entries(checkout, lines, SUBTOTAL_BACKS)]


# 会計に対するバックの計算に使うルールの項目（snapshot から計算し直すときに要る）
_SUBTOTAL_RULE_KEYS = ("subtotal_basis", "include_discount", "split_mode", "calc_type", "value", "rounding", "confirm_timing")


def _snapshot_rule(entry, target_type):
    """付いているバックのルール（付けたときの値）。対象の種類が違う・項目が足りないときは None。"""
    snap = (entry.rule_snapshot or {}) if entry is not None else {}
    if snap.get("target_type") != target_type or any(k not in snap for k in _SUBTOTAL_RULE_KEYS):
        return None
    return SimpleNamespace(**{k: snap[k] for k in _SUBTOTAL_RULE_KEYS})


def _plan_subtotal_entries(checkout, lines, groups, *, current: dict | None = None) -> list[dict]:
    """
    会計に対するバックの {kind, employee, basis, amount, terms（計算の条件）, rule, snapshot} を計算する（保存しない）。
    current: {従業員 ID: いま付いているエントリ}。同じ種類のルールで付いている人は、付けたときのルールの値で計算し直す
    （会計のあとに設定を変えても、付いているバックの率は変えない）。
    """
    plan = []
    store = checkout.store
    owners = owner_ids(store)
    current = current or {}
    for kind, by_type in groups:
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
            old = current.get(eid)
            rule = None
            snapshot = {}
            row = None  # 保存する BackRule（付けたときのルールが消えていれば None）
            for line_type, target_type in by_type:
                if line_type in types_of[eid]:
                    rule = _snapshot_rule(old, target_type)
                    if rule is not None:
                        row, snapshot = old.rule, old.rule_snapshot
                        break
                    rule = row = find_subtotal_rule(store, emp, target_type, checkout.business_date)
                    if rule is not None:
                        snapshot = rule.snapshot()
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
            plan.append({"kind": kind, "employee": emp, "basis": basis, "amount": amount, "timing": rule.confirm_timing or "checkout",
                         "rule": row, "snapshot": snapshot})
    return plan


def _create_subtotal_entry(checkout, p: dict, *, user, has_receivable: bool, now) -> BackEntry:
    pending = p["timing"] == "payment" and has_receivable
    return BackEntry.objects.create(
        store=checkout.store, employee=p["employee"], visit=checkout.visit, checkout=checkout, kind=p["kind"], business_date=checkout.business_date,
        basis_amount=p["basis"], share_percent=ZERO, amount=p["amount"], rule=p["rule"], rule_snapshot=p["snapshot"],
        status=BackEntryStatus.PENDING if pending else BackEntryStatus.CONFIRMED, confirm_timing=p["timing"],
        confirmed_at=None if pending else now, created_by=user,
    )


def _resettle_subtotal(checkout, lines, line_type: str, *, user, has_receivable: bool, reason: str, now) -> list:
    """
    会計のあとに指名・同伴などを付けた／外したとき: その種類と同じグループの「会計の%」のバックを、いまの明細（lines）で計算し直す。
    変わる人の分だけ、前のエントリを打ち消して（会計の営業日で）作り直す。金額の変わった従業員を返す。
    """
    group = next(g for g in SUBTOTAL_BACKS if any(lt == line_type for lt, _ in g[1]))
    current = {e.employee_id: e for e in BackEntry.objects.filter(
        checkout=checkout, kind=group[0], status__in=[BackEntryStatus.PENDING, BackEntryStatus.CONFIRMED],
        reversal_of__isnull=True, reversals__isnull=True).select_related("employee", "rule")}
    changed = []
    for p in _plan_subtotal_entries(checkout, lines, (group,), current=current):
        old = current.pop(p["employee"].id, None)
        if old is not None:
            if old.amount == p["amount"] and old.basis_amount == p["basis"]:
                continue
            reverse_entries([old], user=user, reason=reason, now=now, business_date=old.business_date)
        _create_subtotal_entry(checkout, p, user=user, has_receivable=has_receivable, now=now)
        changed.append(p["employee"])
    for old in current.values():
        reverse_entries([old], user=user, reason=reason, now=now, business_date=old.business_date)
        changed.append(old.employee)
    return changed


def add_line_after_checkout(checkout, line, lines, *, user, discount_ratio: Decimal, service_charge_rate: Decimal, has_receivable: bool, now=None) -> list:
    """
    会計のあとに付けた明細（line。呼び・同伴など）のバックを、会計の前に付けたときと同じ形で付ける。
    1 回ごとのバックを作って確定し、「会計の%」のバックは同じグループの人の分も計算し直す（人数で割る店では、先に付いていた人の分も変わる）。
    lines: この会計の有効な明細すべて（line を含む）。バックの変わった従業員を返す（同じ人は 1 回）。
    """
    now = now or timezone.now()
    _settle_line_entries(checkout, [line], user=user, discount_ratio=discount_ratio, service_charge_rate=service_charge_rate,
                         has_receivable=has_receivable, now=now)
    changed = [e.employee for e in _live_entries(line).select_related("employee")]
    changed += _resettle_subtotal(checkout, lines, line.line_type, user=user, has_receivable=has_receivable, reason=f"会計のあとに追加: {line.name}", now=now)
    return list({e.id: e for e in changed}.values())


def remove_line_after_checkout(checkout, line, lines, *, user, has_receivable: bool, now=None) -> list:
    """会計のあとに付けた明細を外す: そのバックを打ち消し、「会計の%」を残りの明細（lines）で計算し直す。バックの変わった従業員を返す。"""
    now = now or timezone.now()
    reason = f"会計のあとの追加を取り消し: {line.name}"
    live = list(_live_entries(line).select_related("employee"))
    reverse_entries(live, user=user, reason=reason, now=now, business_date=checkout.business_date)
    changed = [e.employee for e in live]
    changed += _resettle_subtotal(checkout, lines, line.line_type, user=user, has_receivable=has_receivable, reason=reason, now=now)
    return list({e.id: e for e in changed}.values())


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


def reverse_entries(entries, *, user, reason: str, now=None, business_date=None):
    """確定済みは打消しエントリを作成、未確定は取消状態にする。business_date: 打消しを計上する営業日（既定はいまの営業日）。"""
    now = now or timezone.now()
    created = []
    for entry in entries:
        if entry.status == BackEntryStatus.REVERSED or entry.reversals.exists():
            continue
        reason = reason[:200]
        entry.reason = ((entry.reason + " / " if entry.reason else "") + reason)[:200]
        if entry.status == BackEntryStatus.CONFIRMED:
            # 確定済みは元のエントリを残し、打消し（負の金額）を打消し日の営業日に計上する → 合計は 0 になる
            created.append(BackEntry.objects.create(
                store=entry.store, employee=entry.employee, visit=entry.visit, order_line=entry.order_line, checkout=entry.checkout,
                kind=entry.kind, business_date=business_date or current_business_date(entry.store), basis_amount=entry.basis_amount, share_percent=entry.share_percent,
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
