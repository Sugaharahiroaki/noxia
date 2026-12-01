"""
伝票のレイアウト（印字と画面のプレビューで同じものを使う）と、エプソンの ePOS-Print XML への変換。
ふつうの伝票は文字の行（Row）で作り、サーバーが XML にする。横型の領収書だけは絵（Canvas）で作り、ブラウザが画像にして渡す。

行の種類:
  text    … 1 行の文字（align: left / center / right、size: 1 = 普通 / 2 = 縦横 2 倍、bold）
  pair    … 左に項目名、右に金額（収まらなければ 2 行に分ける）
  cols    … 桁をそろえた列（cells。セルごとに桁数・寄せ・横倍 w・縦倍 h・太字・下線を持つ。合計は紙の桁数）
  section … 見出しつきの区切り（---■ セット ■-----）
  rule    … 区切り線（style: "" = 破線 / "solid" = 実線 / "double" = 二重線）
  feed    … 空行
"""
from __future__ import annotations

import unicodedata
from dataclasses import asdict, dataclass, field
from xml.sax.saxutils import escape

EPOS_NS = "http://www.epson-pos.com/schemas/2011/03/epos-print"


@dataclass
class Cell:
    text: str = ""
    width: int = 0          # 等倍の半角で数えた桁数（倍角の文字はその倍だけ使う）
    align: str = "left"
    w: int = 1              # 横の倍率（1 / 2）
    h: int = 1              # 縦の倍率（1 / 2）
    bold: bool = False
    underline: str = ""     # "" / "dashed" / "double"（文字の下に、次の行で - か = を引く）


@dataclass
class Row:
    kind: str
    left: str = ""
    right: str = ""
    align: str = "left"
    size: int = 1
    bold: bool = False
    style: str = ""
    cells: list[Cell] = field(default_factory=list)


@dataclass
class Canvas:
    """
    絵として印字する伝票（横型の領収書）。紙を横に使うので、文字の行ではなく「どこに何を描くか」の命令で持つ。
    左上が原点。単位は 80mm の紙の印字ドット（height 576 = 紙の印字幅、width = 紙を送る向きの長さ）。
    描くのはブラウザ: 画面のプレビューはこの命令どおりに描き、プリンターへは同じ絵を 90 度回した白黒の画像
    （ePOS-Print XML の <image>）で渡す。58mm の紙は、紙の印字幅に合わせて全体を縮める。
    命令（ops）: text（y は文字の下端）・line・rect（枠。fill を指定すると塗りつぶし）・poly（塗りつぶしの多角形）
    """

    width: int
    height: int = 576
    ops: list[dict] = field(default_factory=list)

    def text(self, x: int, y: int, s: str, *, size: int = 24, weight: int = 400, align: str = "left", max_width: int | None = None) -> "Canvas":
        """max_width を超える文字は、その幅に収まるように横を詰めて描く。"""
        if s:
            self.ops.append({"op": "text", "x": x, "y": y, "text": s, "size": size, "weight": weight, "align": align, "max": max_width})
        return self

    def line(self, x1: int, y1: int, x2: int, y2: int, *, width: int = 2, dash: list[int] | None = None) -> "Canvas":
        self.ops.append({"op": "line", "x1": x1, "y1": y1, "x2": x2, "y2": y2, "width": width, "dash": dash or []})
        return self

    def rect(self, x: int, y: int, w: int, h: int, *, width: int = 2, dash: list[int] | None = None, fill: str = "") -> "Canvas":
        """fill: "" = 枠だけ / "black" / "white"（下の線を消す）。"""
        self.ops.append({"op": "rect", "x": x, "y": y, "w": w, "h": h, "width": width, "dash": dash or [], "fill": fill})
        return self

    def poly(self, points: list[tuple[int, int]], *, fill: str = "black") -> "Canvas":
        self.ops.append({"op": "poly", "points": [list(p) for p in points], "fill": fill})
        return self

    def texts(self) -> list[str]:
        return [op["text"] for op in self.ops if op["op"] == "text"]


@dataclass
class Slip:
    kind: str
    title: str
    columns: int = 48
    rows: list[Row] = field(default_factory=list)
    canvas: Canvas | None = None  # 絵として印字する伝票（横型の領収書）。あるときは rows を使わない

    # --- 組み立て ---
    def text(self, s: str, *, align: str = "left", size: int = 1, bold: bool = False) -> "Slip":
        self.rows.append(Row("text", left=s, align=align, size=size, bold=bold))
        return self

    def pair(self, left: str, right: str, *, size: int = 1, bold: bool = False) -> "Slip":
        self.rows.append(Row("pair", left=left, right=right, size=size, bold=bold))
        return self

    def cols(self, *cells: Cell) -> "Slip":
        self.rows.append(Row("cols", cells=list(cells)))
        return self

    def section(self, label: str) -> "Slip":
        self.rows.append(Row("section", left=label))
        return self

    def rule(self, style: str = "") -> "Slip":
        self.rows.append(Row("rule", style=style))
        return self

    def feed(self) -> "Slip":
        self.rows.append(Row("feed"))
        return self

    def as_dict(self) -> dict:
        return {"kind": self.kind, "title": self.title, "columns": self.columns, "rows": [asdict(r) for r in self.rows],
                "canvas": asdict(self.canvas) if self.canvas else None}


# --- 文字幅（全角 = 2 桁） --------------------------------------------------------
def width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("F", "W", "A") else 1 for ch in s)


def cut(s: str, max_width: int) -> str:
    out, w = [], 0
    for ch in s:
        cw = width(ch)
        if w + cw > max_width:
            break
        out.append(ch)
        w += cw
    return "".join(out)


def wrap(s: str, max_width: int) -> list[str]:
    """桁数で折り返す（単語の区切りは気にしない。伝票の 1 項目が長いときだけ使う）。"""
    if max_width <= 0:
        return [s]
    lines, cur, w = [], [], 0
    for ch in s:
        cw = width(ch)
        if w + cw > max_width and cur:
            lines.append("".join(cur))
            cur, w = [], 0
        cur.append(ch)
        w += cw
    if cur or not lines:
        lines.append("".join(cur))
    return lines


def pair_lines(left: str, right: str, cols: int) -> list[str]:
    """左右に振り分けた行。収まらなければ左を折り返して、最後の行の右に金額を置く。"""
    gap = 1
    if width(left) + gap + width(right) <= cols:
        return [left + " " * (cols - width(left) - width(right)) + right]
    lines = wrap(left, cols)
    last = lines[-1]
    if width(last) + gap + width(right) <= cols:
        lines[-1] = last + " " * (cols - width(last) - width(right)) + right
    else:
        lines.append(" " * max(0, cols - width(right)) + right)
    return lines


def rule_line(style: str, columns: int) -> str:
    """区切り線。実線は全角の罫線素片（つながって 1 本の線になる）。"""
    if style == "solid":
        return "─" * (columns // 2)
    if style == "double":
        return "=" * columns
    return "-" * columns


def section_line(label: str, columns: int) -> str:
    head = f"---■ {label} ■"
    return head + "-" * max(columns - width(head), 0)


# --- 桁をそろえた列 ---------------------------------------------------------------
def _cell_parts(c: Cell) -> tuple[str, int, int]:
    """セルに収まるように切った文字と、左右の空き（等倍の桁数）。"""
    w = 2 if c.w == 2 else 1
    text = cut(c.text, max(c.width, 0) // w)
    pad = max(c.width - width(text) * w, 0)
    if c.align == "right":
        return text, pad, 0
    if c.align == "center":
        return text, pad // 2, pad - pad // 2
    return text, 0, pad


def cols_segments(cells: list[Cell]) -> list[tuple[str, int, int, bool]]:
    """1 行ぶんの (文字, 横倍, 縦倍, 太字) の並び。空きは等倍の空白で埋め、行末の空白は落とす。"""
    segs: list[tuple[str, int, int, bool]] = []

    def add(text: str, w: int, h: int, bold: bool):
        if not text:
            return
        if segs and segs[-1][1:] == (w, h, bold):
            segs[-1] = (segs[-1][0] + text, w, h, bold)
        else:
            segs.append((text, w, h, bold))

    for c in cells:
        text, lpad, rpad = _cell_parts(c)
        add(" " * lpad, 1, 1, False)
        add(text, 2 if c.w == 2 else 1, 2 if c.h == 2 else 1, bool(c.bold))
        add(" " * rpad, 1, 1, False)
    while segs and not segs[-1][0].strip():
        segs.pop()
    return segs


def cols_plain(cells: list[Cell]) -> str:
    """等倍の桁で並べた 1 行（横 2 倍の文字は、使う桁数ぶんの空白を後ろに足す）。"""
    out = []
    for c in cells:
        text, lpad, rpad = _cell_parts(c)
        extra = width(text) if c.w == 2 else 0
        out.append(" " * lpad + text + " " * (extra + rpad))
    return "".join(out).rstrip()


def cols_underline(cells: list[Cell]) -> str:
    """下線の行（下線を引くセルが無ければ空文字）。"""
    out, found = [], False
    for c in cells:
        text, lpad, rpad = _cell_parts(c)
        used = width(text) * (2 if c.w == 2 else 1)
        if c.underline and used:
            found = True
            out.append(" " * lpad + ("=" if c.underline == "double" else "-") * used + " " * rpad)
        else:
            out.append(" " * (lpad + used + rpad))
    return "".join(out).rstrip() if found else ""


def plain_lines(slip: Slip) -> list[str]:
    """テキストにしたもの（テスト・ログ用。倍角の行は半分の桁で数える）。"""
    out: list[str] = []
    for r in slip.rows:
        cols = slip.columns // (2 if r.size == 2 else 1)
        if r.kind == "rule":
            out.append(rule_line(r.style, slip.columns))
        elif r.kind == "section":
            out.append(section_line(r.left, slip.columns))
        elif r.kind == "cols":
            out.append(cols_plain(r.cells))
            ul = cols_underline(r.cells)
            if ul:
                out.append(ul)
        elif r.kind == "feed":
            out.append("")
        elif r.kind == "pair":
            out.extend(pair_lines(r.left, r.right, cols))
        else:
            for ln in wrap(r.left, cols):
                pad = cols - width(ln)
                if r.align == "center":
                    ln = " " * (pad // 2) + ln
                elif r.align == "right":
                    ln = " " * pad + ln
                out.append(ln)
    return out


# --- ePOS-Print XML ------------------------------------------------------------------
def to_epos_xml(slip: Slip) -> str:
    """
    ePOS-Print XML（<epos-print> 要素）。TM Print Assistant に data-type=eposprintxml で渡す。
    日本語は <text lang="ja"/>。倍角は width / height = 2（列の行は、行の途中で倍率を切り替える）。最後に用紙を送ってカットする。
    """
    out: list[str] = [f'<epos-print xmlns="{EPOS_NS}">', '<text lang="ja" smooth="true"/>']
    state = {"align": None, "scale": None, "bold": None}

    def style(align: str, w: int, h: int, bold: bool):
        if state["align"] != align:
            out.append(f'<text align="{align}"/>')
            state["align"] = align
        if state["scale"] != (w, h):
            out.append(f'<text width="{w}" height="{h}"/>')
            state["scale"] = (w, h)
        if state["bold"] != bold:
            out.append(f'<text em="{"true" if bold else "false"}"/>')
            state["bold"] = bold

    def esc(s: str) -> str:
        # 日本語（lang="ja"）のプリンターは 0x5C を「¥」で印字する。エプソンのマニュアルも ¥ は「\」で書く前提なので、
        # 「¥」（U+00A5。Shift_JIS への変換で落ちることがある）は「\」（U+005C）にして送る。幅はどちらも半角 1 桁
        return escape(s.replace(chr(0xA5), chr(0x5C)))

    def line(s: str):
        out.append(f"<text>{esc(s)}&#10;</text>")

    for r in slip.rows:
        cols = slip.columns // (2 if r.size == 2 else 1)
        if r.kind == "rule":
            style("left", 1, 1, False)
            line(rule_line(r.style, slip.columns))
        elif r.kind == "section":
            style("left", 1, 1, False)
            line(section_line(r.left, slip.columns))
        elif r.kind == "cols":
            segs = cols_segments(r.cells)
            if not segs:
                out.append('<feed line="1"/>')
                continue
            for i, (text, w, h, bold) in enumerate(segs):
                style("left", w, h, bold)
                out.append(f"<text>{esc(text)}{'&#10;' if i == len(segs) - 1 else ''}</text>")
            ul = cols_underline(r.cells)
            if ul:
                style("left", 1, 1, False)
                line(ul)
        elif r.kind == "feed":
            out.append('<feed line="1"/>')
        elif r.kind == "pair":
            style("left", r.size, r.size, r.bold)
            for s in pair_lines(r.left, r.right, cols):
                line(s)
        else:
            style(r.align, r.size, r.size, r.bold)
            for s in wrap(r.left, cols):
                line(s)
    out.append('<feed line="3"/>')
    out.append('<cut type="feed"/>')
    out.append("</epos-print>")
    return "".join(out)
