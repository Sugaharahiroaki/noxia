"""
伝票の中身。
- 会計の前（営業中の伝票）: 会計伝票（かんたん）・精算伝票（明細つき）・概算伝票（いま／延長したら）
- 会計のあと: 精算伝票（入金内訳つき。これまでの「レシート」）・領収書
- レジ締め: レジ締め伝票（営業日の集計。2026-12-01 までは「精算伝票（締め）」と呼んでいた）
- テスト印刷

金額はここで計算しない。見積（sales.services.quote / estimate_tiers / per_person_amount）、会計の確定値（Checkout の
スナップショット）、締めの集計（cash.services.day_summary）をそのまま並べるだけ（同じ名前の明細をまとめるときの足し算は除く）。
飾りは文字（罫線素片・記号）だけで作る（画像は使わない）。
"""
from __future__ import annotations

from datetime import date, datetime

from django.utils import timezone

from apps.core.ids import format_public_id
from apps.core.money import D, ZERO, round_yen
from apps.sales.models import FEE_LINE_TYPES
from apps.sales.pricing import COURSE_TYPES, FEE_TYPES, PRODUCT_TYPES

from .models import PrinterConfig
from .slip import Canvas, Cell, Slip, width, wrap

WEEKDAYS = "月火水木金土日"

# 明細の列（等倍の半角の桁数）: 単価・数量・金額。残りが品名
UNIT_W, QTY_W, AMT_W = 10, 6, 11
# 伝票の頭の項目名（「テーブル」）の桁数
LABEL_W = 8
# 題の上下の飾り罫（58mm の紙 = 35 桁にも収まる長さ）
ORN_FRAME = ("┏" + "━" * 10 + "┓", "┗" + "━" * 10 + "┛")
ORN_FLOURISH = ("━" * 4 + "◇◆◇" + "━" * 4, "━" * 11)
ORN_DIAMOND = ("◆◇" + "━" * 8 + "◇◆", "◆◇" + "━" * 8 + "◇◆")


def yen(v, *, minus: bool = False) -> str:
    n = int(round_yen(D(v), "half_up"))
    if minus and n:
        n = -abs(n)
    return f"-¥{abs(n):,}" if n < 0 else f"¥{n:,}"


def _rate(v) -> str:
    """10.00 → "10"、8.50 → "8.5"。"""
    return f"{D(v).normalize():f}"


def _dt(v: datetime) -> str:
    t = timezone.localtime(v)
    return f"{t.year}年{t.month}月{t.day}日({WEEKDAYS[t.weekday()]}) {t:%H:%M}"


def _d(v: date) -> str:
    return f"{v.year}年{v.month}月{v.day}日({WEEKDAYS[v.weekday()]})"


def _hm(v) -> str:
    if not v:
        return ""
    if isinstance(v, str):
        v = datetime.fromisoformat(v)
    return f"{timezone.localtime(v):%H:%M}"


def _shop_header(s: Slip, cfg: PrinterConfig, *, big: bool = True) -> None:
    s.text(cfg.display_shop_name(), align="center", size=2 if big else 1, bold=True)
    for a in (cfg.address1, cfg.address2, cfg.address3):
        if a:
            s.text(a, align="center")
    if cfg.phone:
        s.text(f"TEL {cfg.phone}", align="center")
    if cfg.invoice_number:
        s.text(f"登録番号 {cfg.invoice_number}", align="center")


# --- 会計の前に出す伝票（会計伝票・精算伝票・概算伝票）で共通の部品 ----------------------------
def _ts(v: datetime) -> str:
    """2026/12/01 00:06（伝票の頭に出す日時）。"""
    return f"{timezone.localtime(v):%Y/%m/%d %H:%M}"


def _num(v) -> str:
    return f"{int(round_yen(D(v), 'half_up')):,}"


def _qty(v) -> str:
    """3.00 → "3"、0.50 → "0.5"。"""
    return f"{D(v).normalize():f}"


def _title(s: Slip, title: str, ornament: tuple[str, str]) -> None:
    """題（縦横 2 倍）と、その上下の飾り罫。"""
    s.text(ornament[0], align="center")
    s.text(title, align="center", size=2, bold=True)
    s.text(ornament[1], align="center")


def _info(s: Slip, label: str, value: str, right: str = "") -> None:
    """伝票の頭の 1 行（印字 : 2026/12/01 00:06）。right は同じ行の右端（人数）。収まらなければ行を分ける。"""
    head = LABEL_W + 2
    rw = width(right) + 1 if right else 0
    if right and head + width(value) + rw > s.columns:
        _info(s, label, value)
        s.text(right, align="right")
        return
    if head + width(value) > s.columns:
        s.text(f"{label}: {value}")
        return
    cells = [Cell(label, LABEL_W), Cell(":", 2), Cell(value, s.columns - head - rw)]
    if right:
        cells.append(Cell(right, rw, "right"))
    s.cols(*cells)


def _people(present_count: int, guest_count: int) -> str:
    """人数（在席）。途中で帰った人がいる伝票は、来店の人数も出す。"""
    return f"人数: {present_count}名" + (f"（来店 {guest_count}名）" if guest_count != present_count else "")


def _arrived(visit) -> datetime:
    """来店・入店の時刻（いちばん早いセットの開始。セットが無ければ伝票を開いた時刻）。"""
    return min((e.started_at for e in visit.course_entries.all() if e.is_active), default=visit.opened_at)


def _sections(lines, labels: dict) -> list[tuple[str, list]]:
    """未会計の明細を「セット」「指名・同伴」「注文」に分ける（値引きは小計の下に出すので入れない）。空の区切りは出さない。"""
    parts = [
        (labels.get("set") or "セット", [ln for ln in lines if ln.line_type in COURSE_TYPES]),
        ("指名・同伴", [ln for ln in lines if ln.line_type in FEE_TYPES]),
        ("注文", [ln for ln in lines if ln.line_type in PRODUCT_TYPES]),
    ]
    return [(label, part) for label, part in parts if part]


def _groups(lines) -> list[dict]:
    """
    同じ名前・同じ単価の明細を 1 つにまとめる。商品は、注文のときに付けたキャストごとの数量・金額も持つ
    （casts: {キャスト名（付けていない分は ""）: [数量, 金額]}。2 人に付けた明細は「えみ・もも」で 1 つ）。
    """
    out: dict[tuple, dict] = {}
    for ln in lines:
        # 値引きした商品（単価は値引き後）は「（値引き）」を付けて、値引きしていない同じ商品と分ける
        name = f"{ln.name}（値引き）" if D(getattr(ln, "unit_discount", None) or 0) > 0 else ln.name
        g = out.setdefault((name, D(ln.unit_price)), {"name": name, "unit": D(ln.unit_price), "qty": ZERO, "amount": ZERO, "casts": {}})
        g["qty"] += D(ln.quantity)
        g["amount"] += D(ln.amount)
        who = ""
        if ln.line_type in PRODUCT_TYPES:
            who = "・".join(t.employee.display_name for t in sorted(ln.back_targets.all(), key=lambda t: t.id))
        c = g["casts"].setdefault(who, [ZERO, ZERO])
        c[0] += D(ln.quantity)
        c[1] += D(ln.amount)
    return list(out.values())


def _item(s: Slip, name: str, unit: str, qty, amount, *, indent: int = 0) -> None:
    """明細の 1 行（品名・@単価・x 数量・金額）。品名が列に収まらないときは、品名だけ上の行に出す。"""
    name_w = s.columns - UNIT_W - QTY_W - AMT_W
    text = " " * indent + name if name else ""
    if width(text) > name_w:
        for ln in wrap(name, s.columns - indent):
            s.text(" " * indent + ln)
        text = ""
    s.cols(
        Cell(text, name_w),
        Cell(unit, UNIT_W, "right"),
        Cell("" if qty is None else f"x{_qty(qty):>3}", QTY_W, "right"),
        Cell("" if amount is None else yen(amount), AMT_W, "right"),
    )


def _section_total(s: Slip, lines) -> None:
    _item(s, "", "", sum((D(ln.quantity) for ln in lines), ZERO), sum((D(ln.amount) for ln in lines), ZERO))


def _detail_sections(s: Slip, lines, labels: dict) -> None:
    """精算伝票の明細: 区切りごとに 1 行ずつ（商品は付けたキャストごとの数量・金額まで）出し、区切りの最後にその合計。"""
    for label, part in _sections(lines, labels):
        s.section(label)
        for g in _groups(part):
            unit = f"@{_num(g['unit'])}"
            if set(g["casts"]) == {""}:
                _item(s, g["name"], unit, g["qty"], g["amount"])
                continue
            # キャストに付けた商品: 品名と単価の下に、キャストごとの数量・金額
            _item(s, g["name"], unit, None, None)
            for who, (qty, amount) in g["casts"].items():
                _item(s, who or "（指定なし）", "", qty, amount, indent=1)
        s.rule()
        _section_total(s, part)


def _service_label(totals) -> str:
    """サービス料の行の名前。支払方法で料率が変わる店は、会計の前は標準の料率で出しているのでそう書く。"""
    rate = _rate(totals.service_charge_rate)
    differs = any(D(m.get("rate", totals.service_charge_rate)) != D(totals.service_charge_rate) for m in (totals.by_method or {}).values())
    return f"サービス料（標準 {rate}%）" if differs else f"サービス料（{rate}%）"


def _totals(s: Slip, totals) -> None:
    """小計〜合計（compute_totals の結果を並べる。小計 − 値引き ＋ サービス料 ＋ 消費税（税抜の店だけ）＋ 端数調整 = 合計）。"""
    incl = bool((totals.settings_snapshot or {}).get("prices_include_tax", True))
    s.rule("solid")
    s.pair("小計", yen(totals.subtotal))
    if D(totals.discount_total) > 0:
        s.pair("値引き", yen(totals.discount_total, minus=True))
    if D(totals.service_charge) > 0:
        s.pair(_service_label(totals), yen(totals.service_charge))
    if not incl and D(totals.tax_total) > 0:
        s.pair("消費税", yen(totals.tax_total))
    if D(totals.rounding_adjustment) != 0:
        s.pair("端数調整", yen(totals.rounding_adjustment))
    s.rule("solid")
    s.pair("合計", yen(totals.total), size=2, bold=True)


def _tax_block(s: Slip, tax_breakdown, incl: bool) -> None:
    """合計の下の（10%対象 ¥…）（内消費税 ¥…）。右に寄せて 2 行で出す。"""
    margin = s.columns // 4
    value_w = AMT_W + 1
    for tb in tax_breakdown or []:
        if D(tb.get("rate", 0)) == 0:
            continue
        for label, value in ((f"({_rate(tb['rate'])}%対象", tb["total_incl"]), ("(内消費税" if incl else "(消費税", tb["tax"])):
            s.cols(Cell("", margin), Cell(label, s.columns - margin - value_w), Cell(f"{yen(value)})", value_w, "right"))


def _method_rows(s: Slip, cash, card) -> None:
    """支払方法で金額が変わる店（サービス料率が支払方法で違う・カード払いの手数料がある）は、現金とカードの金額を並べる。"""
    if cash and card:
        s.pair("現金でのお支払い", yen(cash))
        s.pair("カードでのお支払い", yen(card))


def _notes(s: Slip, visit, *, has_paid: bool = False, estimate: bool = False) -> None:
    notes = []
    if estimate:
        notes.append("※税・サービス料を含む金額です。")
    fee_rate = D(getattr(getattr(visit.store, "settings", None), "card_fee_rate", None) or 0)
    if fee_rate > 0:
        notes.append(f"※カードでのお支払いは、カード手数料 {_rate(fee_rate)}% を含みます。")
    if estimate:
        notes.append("※ご注文を追加すると金額が変わります。")
    if has_paid:
        notes.append("※会計済みの明細は含みません。")
    for n in notes:
        s.text(n)
    # 画面（卓詳細・明細）と突き合わせるための伝票 ID。連番ではなく ID を出す
    s.text(f"伝票 {format_public_id(visit.public_id)}", align="right")


def _marks(visit, lines, labels: dict) -> list[str]:
    """伝票の下に出す目印: 指名・同伴などを付けたキャスト（[同伴] えみ）と、伝票のタグ（[タグ名]）。"""
    out = []
    for kind in FEE_LINE_TYPES:
        names: list[str] = []
        for ln in lines:
            if ln.line_type != kind:
                continue
            for t in sorted(ln.back_targets.all(), key=lambda t: t.id):
                if t.employee.display_name not in names:
                    names.append(t.employee.display_name)
        if names:
            out.append(f"[{labels.get(kind) or kind}] " + "・".join(names))
    out.extend(f"[{vt.tag.name}]" for vt in visit.visit_tags.all())
    return out


# --- 会計伝票（会計の前。区切りごとの合計だけのかんたんな伝票） ---------------------------------
def bill_slip(cfg: PrinterConfig, visit, totals, lines, present_count: int, per_person, *, labels: dict | None = None, has_paid: bool = False) -> Slip:
    labels = labels or {}
    s = Slip(kind="bill", title="会計伝票", columns=cfg.columns())
    shop = cfg.display_shop_name()
    s.text(shop, align="center", size=2 if width(shop) * 2 <= s.columns else 1, bold=True)
    for a in (cfg.address1, cfg.address2, cfg.address3):
        if a:
            s.text(a, align="center")
    _title(s, "会計伝票", ORN_FLOURISH)
    s.feed()
    _info(s, "印字", _ts(timezone.now()))
    _info(s, "テーブル", visit.table.name, _people(present_count, visit.guest_count))
    _info(s, "来店", _ts(_arrived(visit)))
    s.feed()
    for label, part in _sections(lines, labels):
        if sum((D(ln.amount) for ln in part), ZERO) == 0:
            continue  # 料金のかからない区切り（0 円の同伴など）は、かんたんな伝票には出さない（精算伝票には出る）
        s.section(label)
        _section_total(s, part)
    _totals(s, totals)
    s.rule("solid")
    s.text(f"お一人様 {yen(per_person)}", align="right")
    bm = totals.by_method or {}
    _method_rows(s, (bm.get("cash") or {}).get("total"), (bm.get("card") or {}).get("total"))
    _notes(s, visit, has_paid=has_paid)
    return s


# --- 精算伝票（会計の前。誰に何がいくつ付いたかまで出す、明細つきの伝票） --------------------------
def statement_slip(cfg: PrinterConfig, visit, totals, lines, present_count: int, *, labels: dict | None = None, has_paid: bool = False) -> Slip:
    labels = labels or {}
    s = Slip(kind="statement", title="精算伝票", columns=cfg.columns())
    _title(s, "精算伝票", ORN_FRAME)
    s.feed()
    _info(s, "印字", _ts(timezone.now()))
    _info(s, "店舗名", cfg.display_shop_name())
    _info(s, "テーブル", visit.table.name, _people(present_count, visit.guest_count))
    _info(s, "来店", _ts(_arrived(visit)))
    s.feed()
    _detail_sections(s, lines, labels)
    _totals(s, totals)
    _tax_block(s, totals.tax_breakdown, bool((totals.settings_snapshot or {}).get("prices_include_tax", True)))
    bm = totals.by_method or {}
    _method_rows(s, (bm.get("cash") or {}).get("total"), (bm.get("card") or {}).get("total"))
    _notes(s, visit, has_paid=has_paid)
    return s


# --- 概算伝票（会計の前。いまの金額と、延長の候補ごとの金額） -------------------------------------
def estimate_slip(cfg: PrinterConfig, visit, tiers: list[dict], present_count: int, *, lines=(), labels: dict | None = None) -> Slip:
    labels = labels or {}
    s = Slip(kind="estimate", title="概算伝票", columns=cfg.columns())
    _title(s, "概算伝票", ORN_DIAMOND)
    s.feed()
    _info(s, "印字", _ts(timezone.now()))
    _info(s, "テーブル", visit.table.name, _people(present_count, visit.guest_count))
    entries = [e for e in visit.course_entries.all() if e.is_active]
    end = tiers[0].get("planned_end_at") if tiers else None
    half = s.columns // 2
    time_cells = [Cell(f"入店時刻: {_hm(_arrived(visit))}", half, h=2, underline="dashed")]
    if entries:
        time_cells.append(Cell(f"終了時刻: {_hm(end)}" if end else "時間無制限", s.columns - half, "right", h=2, underline="dashed"))
    s.cols(*time_cells)
    for t in tiers:
        s.feed()
        if t["minutes"] == 0:
            head = "現在のお会計"
        else:
            head = f"{t['minutes']}分{labels.get('extension') or '延長'}" + (f"（{_hm(t['planned_end_at'])} まで）" if t.get("planned_end_at") else "")
        s.cols(Cell(head, s.columns, "center", bold=True, underline="double"))
        if t["minutes"] and t.get("extended_entries"):  # セットが複数あるときだけ入っている
            s.text("延長するセット: " + "・".join(t["extended_entries"]), align="center")
        s.cols(Cell("請求金額", 10, h=2, bold=True), Cell(yen(t["total"]), s.columns - 10, "right", w=2, h=2, bold=True))
        s.rule("solid")
        s.text(f"お一人様: {yen(t['per_person'])}", align="right")
        bm = t.get("by_method") or {}
        _method_rows(s, bm.get("cash"), bm.get("card"))
    marks = _marks(visit, lines, labels)
    if marks:
        s.feed()
    for mark in marks:
        s.text(mark)
    s.rule()
    _notes(s, visit, estimate=True)
    return s


# --- 精算伝票（会計のあと。これまでの「レシート」。入金内訳つき） ------------------------------------
def _valid_payments(checkout) -> list:
    return [p for p in checkout.payments.all() if p.status == "valid"]


def receipt_slip(cfg: PrinterConfig, checkout, present_count: int | None = None, *, labels: dict | None = None) -> Slip:
    """
    会計のあとの精算伝票（これまでの「レシート」）。会計の前の精算伝票と同じ形（明細・付けたキャストごとの数量）に、入金内訳を足す。
    金額は会計で確定した値（Checkout のスナップショット）をそのまま並べる。店名・登録番号・会計の日時・税率ごとの金額を入れる。
    """
    labels = labels or {}
    visit = checkout.visit
    # 会計のあとに付けた呼び・同伴など（請求していない）は、お客様に渡す伝票には出さない（お会計のときの内容のまま）
    lines = [ln for ln in checkout.lines.all() if ln.status == "active" and getattr(ln, "uncharged_fee", None) is None]
    s = Slip(kind="receipt", title="精算伝票", columns=cfg.columns())
    _title(s, "精算伝票", ORN_FRAME)
    if checkout.status == "voided":
        s.text("＊＊ 取消済みの会計 ＊＊", align="center", bold=True)
    s.feed()
    _info(s, "印字", _ts(timezone.now()))
    _info(s, "店舗名", cfg.display_shop_name())
    _info(s, "テーブル", visit.table.name, _people(visit.guest_count if present_count is None else present_count, visit.guest_count))
    # 来店 = この会計に入っているセットのいちばん早い開始（セットの明細が無ければ伝票を開いた時刻）
    starts = [ln.course_entry.started_at for ln in lines if ln.course_entry_id and ln.course_entry]
    _info(s, "来店", _ts(min(starts, default=visit.opened_at)))
    _info(s, "会計", _ts(checkout.confirmed_at))
    s.feed()
    _detail_sections(s, lines, labels)
    snap = checkout.settings_snapshot or {}
    incl = bool(snap.get("prices_include_tax", True))
    s.rule("solid")
    s.pair("小計", yen(checkout.subtotal))
    if D(checkout.discount_total) > 0:
        s.pair("値引き", yen(checkout.discount_total, minus=True))
    if D(checkout.service_charge) > 0:
        rate = snap.get("service_charge_rate")
        s.pair(f"サービス料（{_rate(rate)}%）" if rate else "サービス料", yen(checkout.service_charge))
    if not incl and D(checkout.tax_total) > 0:
        s.pair("消費税", yen(checkout.tax_total))
    if D(checkout.rounding_adjustment) != 0:
        s.pair("端数調整", yen(checkout.rounding_adjustment))
    if D(getattr(checkout, "card_fee", 0)) > 0:
        fee_rate = snap.get("card_fee_rate")
        s.pair(f"カード手数料（{_rate(fee_rate)}%）" if fee_rate else "カード手数料", yen(checkout.card_fee))
    s.rule("solid")
    s.pair("合計", yen(checkout.total), size=2, bold=True)
    _tax_block(s, checkout.tax_breakdown, incl)
    s.section("入金内訳")
    for p in _valid_payments(checkout):
        if p.method == "cash":
            s.pair("現金", yen(p.amount))
            if p.tendered is not None:
                s.pair("　お預かり", yen(p.tendered))
                s.pair("　お釣り", yen(p.change_amount))
        elif p.method == "card":
            s.pair("カード", yen(p.amount))
        elif p.method == "receivable":
            s.pair("後日のお支払い（未収）", yen(p.amount))
    s.rule()
    for a in (cfg.address1, cfg.address2, cfg.address3, f"TEL {cfg.phone}" if cfg.phone else "", f"登録番号 {cfg.invoice_number}" if cfg.invoice_number else ""):
        if a:
            s.text(a, align="center")
    if cfg.receipt_message:
        s.text(cfg.receipt_message, align="center")
    s.text(f"伝票 {format_public_id(visit.public_id)}  会計 {format_public_id(checkout.public_id)}", align="right")
    return s


# --- 領収書 ------------------------------------------------------------------------
def ryoshusho_amounts(checkout) -> dict:
    pays = _valid_payments(checkout)
    cash = sum((D(p.amount) for p in pays if p.method == "cash"), D(0))
    card = sum((D(p.amount) for p in pays if p.method == "card"), D(0))
    receivable = sum((D(p.amount) for p in pays if p.method == "receivable"), D(0))
    return {"cash": cash, "card": card, "receivable": receivable, "amount": cash + card}


def ryoshusho_parts(checkout, count: int = 1) -> list[dict]:
    """
    領収書を count 枚に分けたときの 1 枚ごとの金額（1 枚なら会計で確定した値のまま）。税・サービス料は計算し直さない。
    領収額・現金・カード・税率ごとの対象額と消費税を、それぞれ全部の枚の合計が元の金額に戻るように 1 円単位で分ける（receipts.split_rows）。
    """
    from apps.sales.receipts import split_rows

    a = ryoshusho_amounts(checkout)
    rates = [tb for tb in checkout.tax_breakdown or [] if D(tb.get("rate", 0)) != 0]
    pays = split_rows([a["cash"], a["card"]], count)
    incl = split_rows([D(tb["total_incl"]) for tb in rates], count)
    tax = split_rows([D(tb["tax"]) for tb in rates], count)
    return [{
        "amount": pays[i][0] + pays[i][1], "cash": pays[i][0], "card": pays[i][1], "receivable": a["receivable"],
        "tax": [{"rate": tb["rate"], "total_incl": incl[i][j], "tax": tax[i][j]} for j, tb in enumerate(rates)],
        # 分けたときは No. の後ろに枝番を付ける（同じ会計の領収書が何枚もあることが分かるように）
        "suffix": f"-{i + 1}" if count > 1 else "",
    } for i in range(count)]


# 日付なしの領収書の日付の欄（手書き用に空ける）
BLANK_DATE = "　　　　年　　　月　　　日"


# 横型の領収書の大きさ（80mm の紙の印字ドット。高さ = 紙の印字幅 72mm、長さ = 150mm）
RYOSHUSHO_W, RYOSHUSHO_H = 1200, 576


def _corner(c: Canvas, x: int, y: int, dx: int, dy: int) -> None:
    """飾り枠の角（ひし形 3 つ）。x, y は外側の枠の角、dx・dy は内側へ向かう向き（±1）。"""
    # 角の枠線を消してから描く（紙の端から内側へ 44 ドットの四角）
    c.rect(x - 14 if dx > 0 else x - 30, y - 14 if dy > 0 else y - 30, 44, 44, fill="white")

    def diamond(cx: int, cy: int, r: int):
        c.poly([(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)])

    diamond(x + dx * 4, y + dy * 4, 15)
    diamond(x + dx * 34, y + dy * 4, 7)
    diamond(x + dx * 4, y + dy * 34, 7)


def ryoshusho_slip(cfg: PrinterConfig, checkout, *, addressee: str, proviso: str, reissue: bool, no_date: bool = False, part: dict | None = None) -> Slip:
    """
    横型の領収書（紙を横に使う。絵として印字する）。
    左上に題と宛名（空なら手書き用に線だけ）、右上に No.、中央に金額・但し書き・日付、右に収入印紙を貼る枠、
    左下に税率ごとの金額と現金／カードの内訳、中央下に店名・住所・電話・登録番号。
    no_date: 日付を印字せず、手書き用に空ける。part: 何枚かに分けたときの 1 枚分（ryoshusho_parts の 1 つ。省略 = 分けない）
    """
    a = part or ryoshusho_parts(checkout)[0]
    snap = checkout.settings_snapshot or {}
    incl = bool(snap.get("prices_include_tax", True))
    c = Canvas(width=RYOSHUSHO_W, height=RYOSHUSHO_H)
    w, h = RYOSHUSHO_W, RYOSHUSHO_H

    # 二重線の飾り枠と、四隅の飾り
    c.rect(14, 14, w - 28, h - 28, width=3)
    c.rect(24, 24, w - 48, h - 48, width=1)
    for x, y, dx, dy in ((14, 14, 1, 1), (w - 14, 14, -1, 1), (14, h - 14, 1, -1), (w - 14, h - 14, -1, -1)):
        _corner(c, x, y, dx, dy)

    # 題・宛名・No.
    c.text(64, 108, "領収書", size=46, weight=500)
    c.text(270, 106, addressee.strip(), size=38, max_width=540)
    c.text(886, 110, "様", size=44, align="right")
    c.line(250, 122, 890, 122)
    c.text(930, 84, f"No.{format_public_id(checkout.public_id)}{a['suffix']}", size=24, max_width=228)
    c.line(925, 94, 1160, 94)
    if reissue:
        c.text(1160, 126, "（再発行）", size=22, align="right")

    # 金額・但し書き・日付
    c.text(250, 222, f"¥ {_num(a['amount'])}.-", size=66, weight=500, max_width=630)
    c.line(240, 240, 890, 240, width=3)
    c.text(300, 284, "但", size=26)
    c.text(350, 284, proviso.strip() or cfg.ryoshusho_proviso, size=26, max_width=530)
    c.line(290, 296, 890, 296)
    day = checkout.business_date or timezone.localtime(checkout.confirmed_at).date()
    date_text = BLANK_DATE if no_date else f"{day.year}年{day.month}月{day.day}日"
    c.text(590, 328, f"{date_text}　上記正に領収いたしました", size=22, align="center", max_width=600)

    # 収入印紙を貼る枠
    c.rect(955, 150, 150, 170, dash=[8, 6])
    c.text(1030, 228, "収 入", size=26, weight=600, align="center")
    c.text(1030, 272, "印 紙", size=26, weight=600, align="center")

    # 左下: 税率ごとの金額と、現金／カードの内訳（金額は会計で確定した値）
    left, right, y = 64, 440, 374
    for tb in a["tax"]:
        c.text(left, y, f"{_rate(tb['rate'])}%対象", size=21)
        c.text(right, y, yen(tb["total_incl"]), size=22, align="right")
        c.text(left + 22, y + 27, "内消費税" if incl else "消費税", size=21)
        c.text(right, y + 27, f"({yen(tb['tax'])})", size=22, align="right")
        y += 54
    c.line(left, y - 14, right, y - 14, width=1, dash=[5, 4])
    for label, value in (("現金", a["cash"]), ("カード", a["card"])):
        c.text(left, y + 12, label, size=21)
        c.text(right, y + 12, yen(value), size=22, align="right")
        y += 28
    c.line(left, y - 4, right, y - 4, width=1, dash=[5, 4])

    # 中央下: 店名・住所・電話・登録番号
    c.text(520, 394, cfg.display_shop_name(), size=36, weight=500, max_width=400)
    y = 428
    for line in (cfg.address1, cfg.address2, cfg.address3, f"TEL {cfg.phone}" if cfg.phone else "", f"登録番号 {cfg.invoice_number}" if cfg.invoice_number else ""):
        if line:
            c.text(520, y, line, size=21, max_width=420)
            y += 27
    if a["receivable"] > 0:
        c.text(1150, 540, f"※後日のお支払い（未収）{yen(a['receivable'])} は含みません。", size=19, align="right", max_width=620)
    return Slip(kind="ryoshusho", title="領収書", columns=cfg.columns(), canvas=c)


# --- レジ締め伝票（営業日の集計） ----------------------------------------------------------
def closing_slip(cfg: PrinterConfig, day, summary: dict) -> Slip:
    closed = day.status == "closed"
    s = Slip(kind="closing", title="レジ締め伝票", columns=cfg.columns())
    s.text("レジ締め伝票" if closed else "レジ締め伝票（締め前）", align="center", size=2 if cfg.columns() >= 44 else 1, bold=True)
    s.text(cfg.display_shop_name(), align="center")
    s.text(f"営業日 {_d(day.date)}")
    if closed and day.closed_at:
        who = str(day.closed_by) if day.closed_by else ""
        s.text(f"締め {_dt(day.closed_at)}" + (f" {who}" if who else ""))
    s.text(f"印字 {_dt(timezone.now())}")
    s.rule()
    s.pair("売上合計", yen(summary["sales_total"]), bold=True)
    s.pair("会計件数", f"{summary['checkout_count']}件")
    s.pair("来店人数", f"{summary['guest_count']}名")
    s.pair("　現金売上", yen(summary["cash_sales"]))
    s.pair("　カード売上", yen(summary["card_sales"]))
    if D(summary["receivable_sales"]) > 0:
        s.pair("　未収（ツケ）", yen(summary["receivable_sales"]))
    if D(summary["cash_refunds"]) > 0 or D(summary["card_refunds"]) > 0:
        s.pair("返金（現金）", yen(summary["cash_refunds"], minus=True))
        s.pair("返金（カード）", yen(summary["card_refunds"], minus=True))
    if D(summary["receivable_collected_cash"]) > 0 or D(summary["receivable_collected_card"]) > 0:
        s.pair("未収の回収（現金）", yen(summary["receivable_collected_cash"]))
        s.pair("未収の回収（カード）", yen(summary["receivable_collected_card"]))
    s.rule()
    s.text("レジの現金", bold=True)
    s.pair("釣銭準備金", yen(summary["opening_float"]))
    s.pair("入金（その他）", yen(summary["cash_in_other"]))
    s.pair("経費（現金）", yen(summary["cash_out_expense"], minus=True))
    s.pair("日払い", yen(summary["cash_out_daily_pay"], minus=True))
    s.pair("その他の出金", yen(summary["cash_out_other"], minus=True))
    s.pair("途中回収", yen(summary["cash_out_mid_collection"], minus=True))
    s.pair("レジにあるはずの現金", yen(summary["theoretical_cash"]), bold=True)
    if closed:
        if day.counted_cash is not None:
            s.pair("数えた現金", yen(day.counted_cash))
        if day.difference is not None:
            diff = int(round_yen(D(day.difference), "half_up"))
            s.pair("過不足", ("+" if diff > 0 else "") + yen(diff))
        if day.next_day_float is not None:
            s.pair("翌日の釣銭準備金", yen(day.next_day_float))
    if D(summary.get("bank_deposits_total") or 0) > 0:
        s.pair("銀行への預け入れ", yen(summary["bank_deposits_total"]))
    return s


# --- テスト印刷 --------------------------------------------------------------------
def test_slip(cfg: PrinterConfig) -> Slip:
    s = Slip(kind="test", title="テスト印刷", columns=cfg.columns())
    _shop_header(s, cfg)
    s.rule()
    s.text("テスト印刷", align="center", size=2, bold=True)
    s.text(_dt(timezone.now()), align="center")
    s.text(f"{cfg.printer_name}" + (f"（{cfg.model_name}）" if cfg.model_name else ""), align="center")
    s.rule()
    s.pair("金額の例", yen(12345))
    s.text("この紙が出れば、iPad とプリンターはつながっています。")
    return s
