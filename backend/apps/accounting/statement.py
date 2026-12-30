"""
月次の損益計算書（経営者が毎日見る概算）。

帳簿の損益（ledgers.pl_summary）は「仕訳」の集計なので、「仕訳を作る」を押すまで・レジを締めるまで数字が出ない。
こちらは仕訳を待たずに、元の記録（会計・勤怠・バック・領収書・レジの出金など）から、その月の 1 日〜前日までを毎回集計する。何も書き込まない。

帳簿と同じところ
  売上 = 会計した日の売上 − 返金（journals.pos_sales_and_refunds）。金額は税込
  仕入・経費の科目 = 仕訳と同じ関数の借方行（expense_lines・payable_debit_lines・receipt_cash_lines）と、手入力・決算整理の仕訳
帳簿と違うところ
  人件費 = 渡した額ではなく、働いた分（時給分＋送り＋確定バック。支払集計と同じ計算）。日払いの残り・月払いの人の分も前日までの分が入る
  家賃 = 店舗設定の月額（StoreRent）の日割り。設定がある店舗は、帳簿に入れた地代家賃を足さない（二重になるため）
  まだ締めていない営業日の分も入れる
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Prefetch, Q, Sum

from apps.core.business_date import business_date_now, store_tz
from apps.core.money import D, ZERO, round_yen

from . import journals, ledgers
from .books import PL_CATEGORIES, ensure_accounts
from .models import AccountCategory, CardSettlement, Expense, StoreRent, TaxCategory, TaxPayer

UNASSIGNED = "unassigned"
LABOR_KEYS = ("cast_fee", "salary")
# 0 円でも必ず出す経費（上から順）。ほかの科目は、金額があるときだけこの下に勘定科目の並び順で出す
MAIN_EXPENSES = ("labor", "rent", "outsourcing", "advertising", "supplies", "utilities", "communication")
LABELS = {
    "labor": "人件費", "rent": "家賃", "outsourcing": "外注費", "advertising": "広告宣伝費", "supplies": "消耗品費", "utilities": "水道光熱費",
    "communication": "通信費", UNASSIGNED: "科目がまだ決まっていない経費",
}


# --- 家賃 ---------------------------------------------------------------------------------
def rent_for(store_ids: list[int], month_first: date) -> dict[int, Decimal]:
    """店舗 → その月の家賃（月額）。from_month がその月以前でいちばん新しい行。設定が無い店舗は入らない。"""
    out: dict[int, Decimal] = {}
    for r in StoreRent.objects.filter(store_id__in=store_ids, from_month__lte=month_first).order_by("store_id", "-from_month"):
        out.setdefault(r.store_id, r.amount)
    return out


def rent_payload(store) -> dict:
    rows = StoreRent.objects.filter(store=store).order_by("-from_month")
    today = business_date_now(store).replace(day=1)
    current = rent_for([store.id], today).get(store.id)
    return {
        "current_month": f"{today:%Y-%m}", "current_amount": str(current) if current is not None else None,
        "rows": [{"id": r.id, "from_month": f"{r.from_month:%Y-%m}", "amount": str(r.amount)} for r in rows],
    }


# --- 集計 ---------------------------------------------------------------------------------
class _Entries:
    """科目ごとの明細。店舗を絞ったときに店舗の付いていない経費があれば no_store に数える（足さない）。"""

    def __init__(self, accounts: dict, store_ids: list[int], single_store: bool):
        self.accounts, self.store_ids, self.single_store = accounts, set(store_ids), single_store
        self.by_key: dict[str, list[dict]] = defaultdict(list)
        self.no_store = ZERO

    def add(self, key: str, day: date, amount, *, vendor: str = "", memo: str = "", store_id=None) -> None:
        amount = D(amount)
        if not amount:
            return
        if self.single_store and store_id not in self.store_ids:
            if store_id is None:
                self.no_store += amount
            return
        memo = (memo or "").strip()
        if vendor and memo.startswith(vendor):
            memo = memo[len(vendor):].strip()
        self.by_key[key].append({"date": day, "vendor": vendor or "", "memo": memo, "amount": amount, "store_id": store_id})

    def add_debits(self, lines: list[dict], day: date, store_id) -> None:
        """仕訳の行のうち、借方の費用・売上原価だけを足す。"""
        for ln in lines:
            acc = self.accounts.get(ln["key"])
            if ln["side"] == "debit" and (acc is None or acc.category in (AccountCategory.COGS, AccountCategory.EXPENSE)):
                self.add(ln["key"], day, ln["amount"], vendor=ln.get("counterparty", ""), memo=ln.get("memo", ""), store_id=store_id)

    def total(self, key: str) -> Decimal:
        return sum((e["amount"] for e in self.by_key.get(key, [])), ZERO)


def _collect_expenses(tp: TaxPayer, stores: list, start: date, end: date, entries: _Entries) -> dict:
    """領収書・経費・買掛金・レジの出金・カード手数料・現金過不足を科目ごとに集める。戻り値は集計に入れなかったものの合計。"""
    from apps.analytics.reports import movement_profit_side
    from apps.cash.models import BusinessDay, CashMovement
    from apps.cash.services import infer_difference_kind
    from apps.expenses.models import ExpenseReceipt, Payable, ReceiptStatus
    from apps.expenses.services import payable_debit_lines, receipt_cash_lines

    store_ids = [s.id for s in stores]
    for e in Expense.objects.filter(taxpayer=tp, is_voided=False, date__gte=start, date__lte=end).select_related("account", "receipt", "taxpayer"):
        entries.add_debits(journals.expense_lines(e), e.date, e.store_id)
    payables = Payable.objects.filter(taxpayer=tp, is_voided=False, invoice_date__gte=start, invoice_date__lte=end).select_related("account")
    for p in payables.prefetch_related(Prefetch("receipts", queryset=ExpenseReceipt.objects.all())):
        entries.add_debits(payable_debit_lines(tp, p), p.invoice_date, p.store_id)

    # レジの出金。日払いは人件費（働いた分）で数えるので入れない。納付・経営者との資金移動は損益ではない
    suspense = ZERO
    moves = CashMovement.objects.filter(store_id__in=store_ids, is_voided=False, business_day__date__gte=start, business_day__date__lte=end)
    moves = moves.filter(kind__in=["expense", "other_in", "other_out"], tax_remittance__isnull=True, owner_transfer__isnull=True)
    for mv in moves.select_related("business_day", "account", "expense_receipt__account", "expense_receipt__taxpayer"):
        day = mv.business_day.date
        if mv.kind != "expense":
            # その他の入出金は、帳簿と同じく内容が分かるまで損益に入れない（両替など「粗利に含めない」項目は知らせる必要もない）
            if movement_profit_side(mv.kind, mv.affects_profit) is not None:
                suspense += mv.amount
            continue
        receipt = getattr(mv, "expense_receipt", None)
        if receipt is not None and receipt.own_journal and receipt.status == ReceiptStatus.APPROVED:
            entries.add_debits(receipt_cash_lines(receipt, mv), day, mv.store_id)
        elif mv.account_id is None:
            entries.add(UNASSIGNED, day, mv.amount, vendor=receipt.effective_vendor if receipt is not None else "", memo=mv.reason, store_id=mv.store_id)
        elif mv.account.category in (AccountCategory.COGS, AccountCategory.EXPENSE):  # 買掛金の支払いは、請求の日に費用にしてある
            entries.add(mv.account.key, day, mv.amount, vendor=receipt.effective_vendor if receipt is not None else "", memo=mv.reason, store_id=mv.store_id)

    for s in CardSettlement.objects.filter(taxpayer=tp, is_voided=False, deposit_date__gte=start, deposit_date__lte=end, fee_amount__gt=0):
        entries.add("card_fee", s.deposit_date, s.fee_amount, vendor=s.provider_name, memo="カード決済手数料", store_id=s.store_id)
    overage = ZERO
    for day in BusinessDay.objects.filter(store_id__in=store_ids, status="closed", date__gte=start, date__lte=end).exclude(difference=None):
        diff = D(day.difference)
        if diff > 0:
            overage += diff
        elif diff < 0 and journals.cash_shortage_key(tp, day.difference_kind or infer_difference_kind(day.difference_reason)) == "cash_shortage":
            entries.add("cash_shortage", day.date, -diff, memo=day.difference_reason, store_id=day.store_id)
    return {"suspense": suspense, "overage": overage}


def _labor(stores: list, start: date, end: date) -> dict:
    """
    人件費 = 働いた分（時給分＋送り＋確定バック）。キャスト（配属の役割が cast）／スタッフ／業務委託の人（外注費に入れる）に分ける。
    業務委託 = キャスト以外で、契約の税務区分が「業務委託（外注費）」に確定している人（ドライバーなど）。帳簿の科目と同じ決め方。
    """
    from apps.analytics.reports import store_roles
    from apps.staff.models import BackEntry, Employee, Shift
    from apps.staff.payroll import _wage_lookup, shift_minutes, shift_pay

    from .compensation import tax_profile

    out = {"cast": ZERO, "staff": ZERO, "outsourcing": ZERO, "missing_wage": 0, "open_shifts": 0}
    for store in stores:
        rng = dict(store=store, business_date__gte=start, business_date__lte=end)
        roles, tz = store_roles(store), store_tz(store)
        per: dict[int, Decimal] = defaultdict(lambda: ZERO)
        wages: dict[int, object] = {}
        for sh in Shift.objects.filter(**rng).select_related("employee", "store").prefetch_related("breaks"):
            if sh.employee_id not in wages:
                wages[sh.employee_id] = _wage_lookup(sh.employee, store)
            p = shift_pay(sh, shift_minutes(sh), wages[sh.employee_id](sh.business_date), tz=tz)
            per[sh.employee_id] += p["amount"] + p["send_amount"]
            out["missing_wage"] += p["wage"] is None
            out["open_shifts"] += sh.clock_out is None
        for r in BackEntry.objects.filter(status="confirmed", **rng).values("employee_id").annotate(s=Sum("amount")):
            per[r["employee_id"]] += r["s"] or ZERO
        for emp in Employee.objects.filter(id__in=per):
            if roles.get(emp.id) == "cast":
                group = "cast"
            else:
                group = "outsourcing" if tax_profile(emp, store, end)["category"] == TaxCategory.OUTSOURCING_FEE else "staff"
            out[group] += per[emp.id]
    return out


def _payout_deductions(store_ids: list[int], start: date, end: date) -> Decimal:
    """報酬から差し引いた厚生費・備品代など（帳簿の「雑収入（報酬からの控除）」）。支払集計と同じ日に数える。"""
    from apps.staff.models import EmployeePayment
    from apps.staff.payroll import payments_in_range_q

    qs = EmployeePayment.objects.filter(payments_in_range_q(start, end), store_id__in=store_ids, is_voided=False)
    return qs.aggregate(s=Sum("deduction_amount"))["s"] or ZERO


def _pending_receipts(store_ids: list[int], start: date, end: date) -> tuple[int, Decimal]:
    """まだ帳簿に入れていない領収書（レジから引いた分は「科目がまだ決まっていない経費」に入るので数えない）。"""
    from apps.expenses.models import ExpenseReceipt

    dated = Q(receipt_date__gte=start, receipt_date__lte=end)
    undated = Q(receipt_date__isnull=True) & (
        Q(ocr_date__gte=start, ocr_date__lte=end) | Q(ocr_date__isnull=True, created_at__date__gte=start, created_at__date__lte=end))
    qs = ExpenseReceipt.objects.filter(dated | undated, store_id__in=store_ids, status__in=["pending", "returned", "ocr_running"], cash_movement__isnull=True)
    rows = list(qs)
    return len(rows), sum((r.effective_amount or ZERO for r in rows), ZERO)


def _yen(v) -> str:
    return f"{int(round_yen(D(v), 'half_up')):,}円"


def monthly_statement(tp: TaxPayer, month_first: date, *, store=None) -> dict:
    """
    month_first の月の 1 日〜前日（終わった月は月末）までの損益計算書。store を渡すとその店舗だけ、渡さなければ事業者の全店。
    前日 = いまの営業日の前の日（店舗の切替時刻で決める。全店のときはいちばん早い店舗に合わせる）。
    """
    from apps.analytics.reports import ratio_percent
    from apps.cash.models import BusinessDay

    accounts = ensure_accounts(tp)
    all_stores = list(journals.stores_of(tp).select_related("settings", "company").order_by("id"))
    stores = [s for s in all_stores if store is None or s.id == store.id]
    store_ids = [s.id for s in stores]
    month_days = calendar.monthrange(month_first.year, month_first.month)[1]
    month_end = month_first.replace(day=month_days)
    through = min([month_end] + [business_date_now(s) - timedelta(days=1) for s in stores])
    days = max((through - month_first).days + 1, 0)
    head = {
        "month": f"{month_first:%Y-%m}", "from": month_first.isoformat(), "to": month_end.isoformat(), "through": through.isoformat() if days else None,
        "days": days, "month_days": month_days, "store_id": store.id if store is not None else None,
        "stores": [{"id": s.id, "name": s.name} for s in all_stores],
    }
    if not days:
        return {**head, "rows": [], "notes": []}

    entries = _Entries(accounts, store_ids, single_store=store is not None)
    other = _collect_expenses(tp, stores, month_first, through, entries)
    gross_sales, refunds = journals.pos_sales_and_refunds(store_ids, month_first, through)
    sales = gross_sales - refunds
    income: dict[str, Decimal] = defaultdict(lambda: ZERO)
    income["other_deduction_income"] += _payout_deductions(store_ids, month_first, through)
    income["cash_overage"] += other["overage"]
    # 手入力・決算整理の仕訳（自動の仕訳は上で元の記録から数えている）
    manual = ledgers.lines_qs(tp, month_first, through).exclude(journal__entry_kind="auto").filter(account__category__in=PL_CATEGORIES)
    for ln in manual:
        if ln.account.category != AccountCategory.REVENUE:
            entries.add(ln.account.key, ln.date, ln.signed_amount, vendor=ln.counterparty, memo=ln.memo or ln.journal.description, store_id=ln.store_id)
        elif store is None or ln.store_id == store.id:
            if ln.account.key == "sales":
                sales += ln.signed_amount
            else:
                income[ln.account.key] += ln.signed_amount
    labor = _labor(stores, month_first, through)

    def ratio(v: Decimal) -> str | None:
        r = ratio_percent(v, sales, 1)
        return str(r) if r is not None else None

    store_names = {s.id: s.name for s in all_stores}

    def item(key: str, label: str, amount: Decimal, *, kind: str = "item", keys: tuple = (), subs: list | None = None, note: str = "", href: str = "") -> dict:
        detail = sorted((e for k in keys for e in entries.by_key.get(k, [])), key=lambda e: (e["date"], -e["amount"]), reverse=True)
        return {
            "key": key, "label": label, "kind": kind, "amount": str(amount), "ratio": ratio(amount), "note": note, "href": href,
            "subs": [{"label": n, "amount": str(v)} for n, v in subs or [] if v],
            "entries": [{"date": e["date"].isoformat(), "vendor": e["vendor"], "memo": e["memo"], "amount": str(e["amount"]),
                         "store": store_names.get(e["store_id"], "") if len(stores) > 1 else ""} for e in detail],
        }

    notes: list[dict] = []
    rows = [item("sales", "売上", sales, note=f"返金 {_yen(refunds)}を引いたあとの額です。" if refunds else "")]

    cogs_keys = tuple(k for k in entries.by_key if k in accounts and accounts[k].category == AccountCategory.COGS)
    cogs = sum((entries.total(k) for k in cogs_keys), ZERO)
    rows.append(item("cogs", "仕入れ（食材・飲み物など）", cogs, keys=cogs_keys,
                     subs=[(accounts[k].name, entries.total(k)) for k in cogs_keys] if len(cogs_keys) > 1 else None))
    gross_profit = sales - cogs
    rows.append(item("gross_profit", "粗利（売上 − 仕入れ）", gross_profit, kind="total"))

    amounts: dict[str, Decimal] = {}
    # 家賃: 設定した店舗は月額の日割り。その店舗の地代家賃の記録は足さない（店舗の付いていない記録は、全部の店舗に設定があるときに足さない）
    rents = rent_for(store_ids, month_first)
    recorded = entries.by_key.pop("rent", [])
    covered = [e for e in recorded if e["store_id"] in rents or (e["store_id"] is None and len(rents) == len(stores))]
    entries.by_key["rent"] = [e for e in recorded if e not in covered]
    rent_subs = [(store_names[sid], round_yen(monthly * days / month_days, "floor")) for sid, monthly in sorted(rents.items())]
    rent_note = ""
    if rents:
        monthly_total = _yen(sum(rents.values(), ZERO))
        rent_note = f"月額 {monthly_total}" + ("" if days == month_days else f" の {days}日分（{month_days}日で日割り）")
    elif not recorded:
        rent_note = "家賃がまだ入っていません。店舗設定で月額を入れると、ここに日割りで入ります。"
    if covered:
        rent_note += f"。地代家賃として登録した {_yen(sum((e['amount'] for e in covered), ZERO))}は、二重になるため足していません"
    if rents and len(rents) < len(stores):
        rent_note += "。家賃が未設定の店舗: " + "・".join(s.name for s in stores if s.id not in rents)

    subs: dict[str, list] = {}
    keys: dict[str, tuple] = {}
    booked_labor = sum((entries.total(k) for k in LABOR_KEYS), ZERO)
    amounts["labor"] = labor["cast"] + labor["staff"] + booked_labor
    keys["labor"] = LABOR_KEYS
    subs["labor"] = [("キャスト", labor["cast"]), ("スタッフ", labor["staff"]), ("経費・仕訳で入れた分", booked_labor)]
    amounts["rent"] = sum((v for _n, v in rent_subs), ZERO) + entries.total("rent")
    if len(stores) > 1:
        subs["rent"] = rent_subs + [("経費で登録した分", entries.total("rent"))]
    amounts["outsourcing"] = labor["outsourcing"] + entries.total("outsourcing")
    if labor["outsourcing"]:
        subs["outsourcing"] = [("業務委託の人（勤怠から）", labor["outsourcing"]), ("経費で登録した分", entries.total("outsourcing"))]
    done = set(cogs_keys) | set(LABOR_KEYS) | set(MAIN_EXPENSES)
    rest = [k for k in entries.by_key if k not in done]
    rest.sort(key=lambda k: (k == UNASSIGNED, accounts[k].sort_order if k in accounts else 9999, k))
    for k in [k for k in MAIN_EXPENSES if k not in amounts] + rest:
        amounts[k] = entries.total(k)
    for k in list(MAIN_EXPENSES) + rest:
        label = LABELS.get(k) or (accounts[k].name if k in accounts else k)
        extra = {}
        if k == "rent":
            extra = {"note": rent_note, "href": "/settings/store?s=rent"}
        elif k == UNASSIGNED:
            extra = {"note": "レジから出した経費のうち、領収書の科目が決まっていない分です。決まると、その科目の行に移ります。", "href": "/accounting/expenses"}
        rows.append(item(k, label, amounts[k], keys=keys.get(k, (k,)), subs=subs.get(k), **extra))
    expense_total = sum(amounts.values(), ZERO)
    rows.append(item("expense_total", "経費の合計", expense_total, kind="subtotal"))
    other_income = sum(income.values(), ZERO)
    if any(income.values()):
        rows.append(item("other_income", "そのほかの収入", other_income,
                         subs=[("厚生費など（報酬から差し引いた分）" if k == "other_deduction_income" else accounts[k].name if k in accounts else k, v)
                               for k, v in income.items()]))
    profit = gross_profit - expense_total + other_income
    rows.append(item("profit", "利益（概算）", profit, kind="result"))

    # --- 数字を見るときに知っておくこと ---
    open_days = list(BusinessDay.objects.filter(store_id__in=store_ids, status="open", date__gte=month_first, date__lte=through).order_by("date").values_list("date", flat=True))
    if open_days:
        listed = "・".join(f"{d.month}/{d.day}" for d in open_days[:5]) + ("など" if len(open_days) > 5 else "")
        notes.append({"code": "open_days", "text": f"{listed} はまだレジを締めていません。締めると数字が変わることがあります。", "href": "/closing"})
    n, amt = _pending_receipts(store_ids, month_first, through)
    if n:
        notes.append({"code": "pending_receipts", "text": f"確認待ちの領収書が {n}枚（読み取れた分で {_yen(amt)}）あります。確認するまで入りません。", "href": "/accounting/expenses"})
    if other["suspense"]:
        notes.append({"code": "suspense", "text": f"レジの「その他の入出金」{_yen(other['suspense'])}は、内容が分からないため入れていません。経費なら領収書で登録してください。", "href": "/closing"})
    if labor["missing_wage"]:
        notes.append({"code": "missing_wage", "text": f"時給が決まっていない勤務が {labor['missing_wage']}件あり、時給分を 0円で数えています。", "href": "/employees"})
    if labor["open_shifts"]:
        notes.append({"code": "open_shifts", "text": f"退勤を押していない勤務が {labor['open_shifts']}件あり、いままで働いたものとして数えています。", "href": "/attendance"})
    if entries.no_store:
        notes.append({"code": "no_store", "text": f"店舗を決めずに登録した経費 {_yen(entries.no_store)}は入っていません（全店の表示には入ります）。", "href": ""})
    return {**head, "rows": rows, "notes": notes}
