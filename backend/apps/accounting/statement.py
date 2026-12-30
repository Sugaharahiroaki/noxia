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
  減価償却費 = 固定資産の登録から計算した 1 年分を、使った月で割って日割り。帳簿では年度末に 1 年分をまとめて仕訳するので、その仕訳は足さない
  領収書・経費の「○月分」（使用月・請求月） = 払った日ではなく、その月に入れる（12/3 に払った 11月分の電気代は 11 月。expenses.service_month）
  まだ締めていない営業日の分も入れる
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Prefetch, Q, Sum

from apps.core.business_date import business_date_now, store_tz
from apps.core.exceptions import ApiError
from apps.core.money import D, ZERO, round_yen
from apps.expenses import service_month

from . import books, journals, ledgers
from .books import PL_CATEGORIES, ensure_accounts
from .models import AccountCategory, CardSettlement, Expense, StoreRent, TaxCategory, TaxPayer

UNASSIGNED = "unassigned"
LABOR_KEYS = ("cast_fee", "salary")
# 経費の行（上から順）。青色申告決算書の経費の項目を、0 円でも全部並べる。
# (行の key, この行にまとめる勘定科目, 名前（空なら勘定科目の名前）, 何が入る行か)
# ここに無い科目（雑損失・事業者が足した科目など）は、金額があるときだけこの下に勘定科目の並び順で出す
EXPENSE_ROWS = (
    ("labor", LABOR_KEYS, "人件費", ""),
    ("rent", ("rent",), "家賃", ""),
    ("outsourcing", ("outsourcing",), "外注費", "清掃・送り・デザインなどを外に頼んだ分"),
    ("advertising", ("advertising",), "", "求人・看板・SNS・名刺・チラシ"),
    ("supplies", ("supplies",), "", "洗剤・ティッシュ・グラス・10万円未満の備品"),
    ("utilities", ("utilities",), "", "電気・ガス・水道"),
    ("communication", ("communication",), "", "電話・インターネット・切手"),
    ("entertainment", ("entertainment",), "", "お客様・取引先との飲食、贈り物、お祝いの花、ご祝儀"),
    ("welfare", ("welfare",), "", "従業員への差し入れ・食事、常備薬、衣装のクリーニング"),
    ("travel", ("travel",), "", "タクシー・電車・ガソリン・駐車場"),
    ("repair", ("repair",), "", "設備・内装の修理"),
    ("fees", ("fees", "card_fee"), "支払手数料", "振込・カード決済の手数料、税理士"),
    ("insurance", ("insurance",), "", "火災保険・賠償保険"),
    ("taxes_dues", ("taxes_dues",), "", "印紙・組合費・許可や届出の費用"),
    ("freight", ("freight",), "", "宅配便・送料"),
    ("depreciation", ("depreciation", "opening_cost_amort"), "", "10万円以上の備品・内装・車などを、使う年数で割った分"),
    ("interest", ("interest",), "", "借入の利息"),
    ("bad_debt", ("bad_debt",), "", "回収できなくなったツケ"),
    ("misc_expense", ("misc_expense",), "", "ほかのどれにも当てはまらないもの"),
)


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
    """
    start〜end（その月の 1 日〜前日）に入る科目ごとの明細。
    「○月分」（months）が決まっているものは、払った日（day）ではなくその月に入れる。何か月分かをまとめて払ったものは月数で割る。
    店舗を絞ったときに店舗の付いていない経費があれば no_store に数える（足さない）。
    """

    def __init__(self, accounts: dict, store_ids: list[int], single_store: bool, start: date, end: date):
        self.accounts, self.store_ids, self.single_store = accounts, set(store_ids), single_store
        self.start, self.end = start, end
        self.by_key: dict[str, list[dict]] = defaultdict(list)
        self.no_store = ZERO
        self.moved: dict[date, Decimal] = defaultdict(lambda: ZERO)  # この月に払ったが、ほかの月の損益に入れた分（月 → 金額）

    def add(self, key: str, day: date, amount, *, vendor: str = "", memo: str = "", store_id=None, months: tuple[date, date] | None = None) -> None:
        amount = D(amount)
        if not amount:
            return
        paid_here = self.start <= day <= self.end
        if months is None and not paid_here:
            return
        if months is not None:
            first, last = (m.year * 12 + m.month - 1 for m in months)
            n = last - first + 1
            if self.single_store and store_id is not None and store_id not in self.store_ids:
                return
            shares = {date(i // 12, i % 12 + 1, 1): round_yen(amount * (i - first + 1) / n, "floor") - round_yen(amount * (i - first) / n, "floor")
                      for i in range(first, last + 1)}
            if paid_here and (store_id is not None or not self.single_store):
                for m, v in shares.items():
                    if m != self.start:
                        self.moved[m] += v
            if self.start not in shares:
                return
            amount = shares[self.start]
            if n > 1:
                memo = f"{memo}（{service_month.label(months)}を {n}か月で割った分）"
            elif not paid_here and "月分" not in memo:
                memo = f"{memo}（{service_month.label(months)}）"
        if self.single_store and store_id not in self.store_ids:
            if store_id is None:
                self.no_store += amount
            return
        memo = (memo or "").strip()
        if vendor and memo.startswith(vendor):
            memo = memo[len(vendor):].strip()
        self.by_key[key].append({"date": day, "vendor": vendor or "", "memo": memo, "amount": amount, "store_id": store_id})

    def add_debits(self, lines: list[dict], day: date, store_id, months=None) -> None:
        """仕訳の行のうち、借方の費用・売上原価だけを足す。"""
        for ln in lines:
            acc = self.accounts.get(ln["key"])
            if ln["side"] == "debit" and (acc is None or acc.category in (AccountCategory.COGS, AccountCategory.EXPENSE)):
                self.add(ln["key"], day, ln["amount"], vendor=ln.get("counterparty", ""), memo=ln.get("memo", ""), store_id=store_id, months=months)

    def total(self, key: str) -> Decimal:
        return sum((e["amount"] for e in self.by_key.get(key, [])), ZERO)


def _collect_expenses(tp: TaxPayer, stores: list, start: date, end: date, entries: _Entries, *, known: date) -> dict:
    """
    領収書・経費・買掛金・レジの出金・カード手数料・現金過不足を科目ごとに集める。戻り値は集計に入れなかったものの合計。
    known = 記録を見る最後の日（いまの前日）。「○月分」と分かるものは、あとの月に払ったもの・前の月に払ったものも拾う。
    """
    from apps.analytics.reports import movement_profit_side
    from apps.cash.models import BusinessDay, CashMovement
    from apps.cash.services import infer_difference_kind
    from apps.expenses.models import ExpenseReceipt, Payable, ReceiptStatus
    from apps.expenses.services import payable_debit_lines, receipt_cash_lines

    def in_month(field: str, maybe: Q) -> Q:
        """この月の日付のもの ＋「この月の分」かもしれないもの（日付は、読み違いとみなす範囲の外まで見なくてよい）。"""
        oldest = date(start.year - 1, start.month, 1)
        return Q(**{f"{field}__gte": start, f"{field}__lte": end}) | (Q(**{f"{field}__gte": oldest, f"{field}__lte": known}) & maybe)

    store_ids = [s.id for s in stores]
    expenses = Expense.objects.filter(in_month("date", service_month.maybe_q("description", receipt="receipt")), taxpayer=tp, is_voided=False)
    for e in expenses.select_related("account", "receipt", "taxpayer"):
        entries.add_debits(journals.expense_lines(e), e.date, e.store_id, service_month.resolve(e.date, e.description, receipt=getattr(e, "receipt", None)))
    payables = Payable.objects.filter(in_month("invoice_date", service_month.maybe_q("description", receipt="receipts")), taxpayer=tp, is_voided=False)
    for p in payables.distinct().select_related("account").prefetch_related(Prefetch("receipts", queryset=ExpenseReceipt.objects.all())):
        entries.add_debits(payable_debit_lines(tp, p), p.invoice_date, p.store_id, service_month.resolve(p.invoice_date, p.description, receipt=next(iter(p.receipts.all()), None)))

    # レジの出金。日払いは人件費（働いた分）で数えるので入れない。納付・経営者との資金移動は損益ではない
    suspense = ZERO
    moves = CashMovement.objects.filter(in_month("business_day__date", Q(kind="expense") & service_month.maybe_q("reason", receipt="expense_receipt")),
                                        store_id__in=store_ids, is_voided=False)
    moves = moves.filter(kind__in=["expense", "other_in", "other_out"], tax_remittance__isnull=True, owner_transfer__isnull=True)
    for mv in moves.select_related("business_day", "account", "expense_receipt__account", "expense_receipt__taxpayer"):
        day = mv.business_day.date
        if mv.kind != "expense":
            # その他の入出金は、帳簿と同じく内容が分かるまで損益に入れない（両替など「粗利に含めない」項目は知らせる必要もない）
            if movement_profit_side(mv.kind, mv.affects_profit) is not None:
                suspense += mv.amount
            continue
        receipt = getattr(mv, "expense_receipt", None)
        # 領収書があればその内容（承認画面で直したもの）、無ければレジで入れた理由の文字で決める
        months = service_month.resolve(day, receipt=receipt) if receipt is not None else service_month.resolve(day, mv.reason)
        where = {"vendor": receipt.effective_vendor if receipt is not None else "", "memo": mv.reason, "store_id": mv.store_id, "months": months}
        if receipt is not None and receipt.own_journal and receipt.status == ReceiptStatus.APPROVED:
            entries.add_debits(receipt_cash_lines(receipt, mv), day, mv.store_id, months)
        elif mv.account_id is None:
            entries.add(UNASSIGNED, day, mv.amount, **where)
        elif mv.account.category in (AccountCategory.COGS, AccountCategory.EXPENSE):  # 買掛金の支払いは、請求の日に費用にしてある
            entries.add(mv.account.key, day, mv.amount, **where)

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


def _add_depreciation(tp: TaxPayer, month_first: date, through: date, month_days: int, entries: _Entries) -> dict:
    """
    固定資産（会計 → 固定資産・棚卸）の減価償却を、この月の 1 日〜through の分だけ entries に足す。
    1 年分の額は年間決算と同じ計算（closing.depreciation.compute_asset_year）で、使った月数で割り、月の途中は日割り。
    買った年に全額を経費にする方法（少額・30万円未満の特例）は、買った日に全額。
    """
    from apps.closing.depreciation import compute_asset_year
    from apps.closing.models import DepreciationEntry, DepreciationMethod, FixedAsset, FixedAssetStatus

    year = books.year_of(tp, month_first)
    fy = books.peek_fiscal_year(tp, year)
    requested = dict(DepreciationEntry.objects.filter(asset__taxpayer=tp, fiscal_year__year=year).values_list("asset_id", "requested_amount"))
    days = (through - month_first).days + 1
    out = {"assets": 0, "failed": []}
    blue_used = ZERO
    for asset in FixedAsset.objects.filter(taxpayer=tp, acquired_on__lte=fy.end_date).select_related("taxpayer").order_by("acquired_on", "id"):
        out["assets"] += 1
        try:
            res = compute_asset_year(asset, fy, requested=requested.get(asset.id), blue_used=blue_used)
        except ApiError:
            out["failed"].append(asset.name)
            continue
        amount = res["amount_business"]
        if asset.depreciation_method == DepreciationMethod.BLUE_SMALL_ASSET:
            blue_used += res["amount_total"]
        if not amount or asset.acquired_on > through:
            continue
        if asset.depreciation_method in (DepreciationMethod.IMMEDIATE, DepreciationMethod.BLUE_SMALL_ASSET):
            if asset.acquired_on >= month_first:
                entries.add(asset.expense_account_key, asset.acquired_on, amount, vendor=asset.name, memo="買った年に全額を経費にする資産", store_id=asset.store_id)
            continue
        if asset.status != FixedAssetStatus.IN_USE and asset.disposed_on and asset.disposed_on < month_first:
            continue
        share = round_yen(amount * days / (res["months"] * month_days), "floor")
        memo = f"{year}年度の分 {_yen(amount)} ÷ {res['months']}か月" + ("" if days == month_days else f"（{days}日分）")
        entries.add(asset.expense_account_key, through, share, vendor=asset.name, memo=memo, store_id=asset.store_id)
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
    yesterday = min([business_date_now(s) for s in stores] or [month_end + timedelta(days=1)]) - timedelta(days=1)
    through = min(month_end, yesterday)
    days = max((through - month_first).days + 1, 0)
    head = {
        "month": f"{month_first:%Y-%m}", "from": month_first.isoformat(), "to": month_end.isoformat(), "through": through.isoformat() if days else None,
        "days": days, "month_days": month_days, "store_id": store.id if store is not None else None,
        "stores": [{"id": s.id, "name": s.name} for s in all_stores],
    }
    if not days:
        return {**head, "rows": [], "notes": []}

    entries = _Entries(accounts, store_ids, store is not None, month_first, through)
    other = _collect_expenses(tp, stores, month_first, through, entries, known=yesterday)
    gross_sales, refunds = journals.pos_sales_and_refunds(store_ids, month_first, through)
    sales = gross_sales - refunds
    income: dict[str, Decimal] = defaultdict(lambda: ZERO)
    income["other_deduction_income"] += _payout_deductions(store_ids, month_first, through)
    income["cash_overage"] += other["overage"]
    # 手入力・決算整理の仕訳（自動の仕訳は上で元の記録から数えている）
    manual = ledgers.lines_qs(tp, month_first, through).exclude(journal__entry_kind="auto").filter(account__category__in=PL_CATEGORIES)
    manual = manual.exclude(journal__source_type="depreciation")  # 年度末にまとめて入る 1 年分。下で月割りにして足す
    for ln in manual:
        if ln.account.category != AccountCategory.REVENUE:
            entries.add(ln.account.key, ln.date, ln.signed_amount, vendor=ln.counterparty, memo=ln.memo or ln.journal.description, store_id=ln.store_id)
        elif store is None or ln.store_id == store.id:
            if ln.account.key == "sales":
                sales += ln.signed_amount
            else:
                income[ln.account.key] += ln.signed_amount
    labor = _labor(stores, month_first, through)
    assets = _add_depreciation(tp, month_first, through, month_days, entries)

    def ratio(v: Decimal) -> str | None:
        r = ratio_percent(v, sales, 1)
        return str(r) if r is not None else None

    store_names = {s.id: s.name for s in all_stores}

    def item(key: str, label: str, amount: Decimal, *, kind: str = "item", keys: tuple = (), subs: list | None = None, note: str = "", href: str = "", hint: str = "") -> dict:
        detail = sorted((e for k in keys for e in entries.by_key.get(k, [])), key=lambda e: (e["date"], -e["amount"]), reverse=True)
        return {
            "key": key, "label": label, "kind": kind, "amount": str(amount), "ratio": ratio(amount), "hint": hint, "note": note, "href": href,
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
    booked_labor = sum((entries.total(k) for k in LABOR_KEYS), ZERO)
    amounts["labor"] = labor["cast"] + labor["staff"] + booked_labor
    subs["labor"] = [("キャスト", labor["cast"]), ("スタッフ", labor["staff"]), ("経費・仕訳で入れた分", booked_labor)]
    amounts["rent"] = sum((v for _n, v in rent_subs), ZERO) + entries.total("rent")
    if len(stores) > 1:
        subs["rent"] = rent_subs + [("経費で登録した分", entries.total("rent"))]
    amounts["outsourcing"] = labor["outsourcing"] + entries.total("outsourcing")
    if labor["outsourcing"]:
        subs["outsourcing"] = [("業務委託の人（勤怠から）", labor["outsourcing"]), ("経費で登録した分", entries.total("outsourcing"))]
    more = {
        "rent": {"note": rent_note, "href": "/settings/store?s=rent"},
        "depreciation": {"note": "" if assets["assets"] else "固定資産がまだ登録されていません。登録すると、1か月分ずつここに入ります。", "href": "/accounting/assets"},
        UNASSIGNED: {"note": "レジから出した経費のうち、領収書の科目が決まっていない分です。決まると、その科目の行に移ります。", "href": "/accounting/expenses"},
    }
    done = set(cogs_keys) | {k for _r, ks, _l, _h in EXPENSE_ROWS for k in ks}
    rest = [k for k in entries.by_key if k not in done and entries.by_key[k]]
    rest.sort(key=lambda k: (k == UNASSIGNED, accounts[k].sort_order if k in accounts else 9999, k))
    others = [(k, (k,), "科目がまだ決まっていない経費" if k == UNASSIGNED else "", "") for k in rest]
    for row_key, account_keys, label, hint in list(EXPENSE_ROWS) + others:
        if row_key not in amounts:
            amounts[row_key] = sum((entries.total(k) for k in account_keys), ZERO)
            used = [k for k in account_keys if entries.by_key.get(k)]
            if len(used) > 1:
                subs[row_key] = [(accounts[k].name, entries.total(k)) for k in used]
        if not label:
            label = accounts[row_key].name if row_key in accounts else row_key
        rows.append(item(row_key, label, amounts[row_key], keys=account_keys, subs=subs.get(row_key), hint=hint, **more.get(row_key, {})))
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
    if entries.moved:
        listed = "・".join(f"{m.month}月分 {_yen(v)}" for m, v in sorted(entries.moved.items()))
        notes.append({"code": "moved", "text": f"この月に払った経費のうち、ほかの月の分は、その月の損益に入れています（{listed}）。", "href": ""})
    if assets["failed"]:
        notes.append({"code": "assets", "text": f"減価償却を計算できない固定資産があります（{'・'.join(assets['failed'][:3])}{'など' if len(assets['failed']) > 3 else ''}）。償却方法・耐用年数を確認してください。", "href": "/accounting/assets"})
    if entries.no_store:
        notes.append({"code": "no_store", "text": f"店舗を決めずに登録した経費 {_yen(entries.no_store)}は入っていません（全店の表示には入ります）。", "href": ""})
    return {**head, "rows": rows, "notes": notes}
