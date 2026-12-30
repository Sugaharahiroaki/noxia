"use client";

/**
 * 伝票のプレビューと印刷。
 * 会計の前: 会計伝票（かんたん）・精算伝票（明細つき）・概算伝票（いま／延長したら）。会計のあと: レシート（精算伝票・入金内訳つき）・領収書。レジ締め: レジ締め伝票。
 * 中身と金額はサーバーが作る（画面では計算しない）。印刷はエプソンのアプリ（TM Print Assistant）に渡す。
 * プリンターを使わない店でも、伝票は画面で見せられる。
 * 領収書は横型（紙を横に使う）。サーバーが決めた配置どおりに絵として描き、プリンターへは 90 度回した画像で渡す（lib/slipCanvas）。
 */
import { useEffect, useRef, useState } from "react";
import { ErrorBox, Field, Modal, Spinner } from "@/components/ui";
import { api, ApiError, errorMessage, newIdempotencyKey } from "@/lib/api";
import { fmtTime, toInt, yen } from "@/lib/format";
import { sendToPrinter } from "@/lib/printing";
import { drawSlipCanvas, slipCanvasEposXmls } from "@/lib/slipCanvas";
import type { EstimateTier, PrintResponse, PrintSlip, PrinterConfig, SlipCanvas, SlipCell } from "@/lib/types";
import { useLoad } from "@/lib/useLoad";

/** 店舗のプリンター設定（印刷ボタンを出すかどうか） */
export function usePrinter() {
  const q = useLoad<PrinterConfig>("/api/printing/config", [], { refetchOnFocus: false });
  const cfg = q.data;
  return {
    config: cfg,
    can: (kind: "bill" | "statement" | "estimate" | "receipt" | "ryoshusho" | "closing") =>
      !!cfg?.enabled &&
      !!{ bill: cfg.print_bill, statement: cfg.print_statement, estimate: cfg.print_estimate, receipt: cfg.print_receipt, ryoshusho: cfg.print_ryoshusho, closing: cfg.print_closing }[kind],
  };
}

/** 桁をそろえた列の 1 行（品名・単価・数量・金額、伝票の頭の項目、請求金額 など）。列の幅はセルの桁数の比 */
function SlipCols({ cells }: { cells: SlipCell[] }) {
  // 縦だけ 2 倍の文字（入店時刻・請求金額）は縦に伸ばして見せる。大きい文字のない行は、その分だけ上を空ける
  const tallOnly = cells.some((c) => c.h === 2 && c.w === 1) && !cells.some((c) => c.w === 2);
  return (
    <div className="flex items-baseline" style={{ paddingTop: tallOnly ? 12 : 0 }}>
      {cells.map((c, j) => (
        <span key={j} className="num" style={{ flex: `${c.width} 1 0`, minWidth: 0, textAlign: c.align, whiteSpace: "pre", fontSize: c.w === 2 ? 24 : 14, fontWeight: c.bold ? 700 : 400 }}>
          <span
            style={{
              display: "inline-block",
              borderBottom: c.underline === "double" ? "3px double #111" : c.underline === "dashed" ? "1px dashed #111" : undefined,
              paddingBottom: c.underline ? 2 : 0,
            }}
          >
            <span style={c.h === 2 && c.w === 1 ? { display: "inline-block", transform: "scaleY(1.7)", transformOrigin: "50% 100%" } : undefined}>{c.text}</span>
          </span>
        </span>
      ))}
    </div>
  );
}

/**
 * プリンターに渡すデータ（1 つ = エプソンのアプリに 1 回で渡す分）。ふつうの伝票はサーバーが作った XML、
 * 絵の伝票（横型の領収書）はここで画像の XML にする。何枚かに分けた領収書はまとめて渡し、多いときだけ何回かに分ける
 */
function printXmls(resp: PrintResponse): string[] {
  if (!resp.slip.canvas) return [resp.epos_xml];
  return slipCanvasEposXmls((resp.slips ?? [resp.slip]).flatMap((s) => (s.canvas ? [s.canvas] : [])), resp.paper_width);
}

/** 絵の伝票（横型の領収書）のプレビュー。印字と同じ絵を、横向きのまま見せる */
function SlipCanvasPreview({ slip, canvas }: { slip: PrintSlip; canvas: SlipCanvas }) {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const cv = ref.current;
    const ctx = cv?.getContext("2d");
    if (!cv || !ctx) return;
    // 画面では 2 倍の細かさで描く（文字がにじまないように）
    ctx.setTransform(2, 0, 0, 2, 0, 0);
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    drawSlipCanvas(ctx, canvas);
  }, [canvas]);
  return (
    <canvas
      ref={ref}
      width={canvas.width * 2}
      height={canvas.height * 2}
      className="mx-auto block rounded-md shadow-sm"
      style={{ width: "100%", maxWidth: 720, background: "#fff", border: "1px solid #ddd" }}
      role="img"
      data-testid={`slip-${slip.kind}`}
      aria-label={`${slip.title}のプレビュー`}
    >
      {canvas.ops.map((op) => (op.op === "text" ? op.text : "")).filter(Boolean).join(" ")}
    </canvas>
  );
}

/** 紙の見た目のプレビュー（行の中身はサーバーの slip そのまま） */
export function SlipPreview({ slip }: { slip: PrintSlip }) {
  if (slip.canvas) return <SlipCanvasPreview slip={slip} canvas={slip.canvas} />;
  return (
    <div
      className="mx-auto rounded-md shadow-sm"
      style={{ background: "#fff", color: "#111", width: slip.columns <= 35 ? 270 : 360, padding: "14px 14px 20px", border: "1px solid #ddd", fontSize: 14, lineHeight: 1.45 }}
      data-testid={`slip-${slip.kind}`}
      aria-label={`${slip.title}のプレビュー`}
    >
      {slip.rows.map((r, i) => {
        const style = { fontSize: r.size === 2 ? 24 : 14, fontWeight: r.bold ? 700 : 400 } as const;
        if (r.kind === "rule")
          return <div key={i} style={{ borderTop: r.style === "solid" ? "1px solid #333" : r.style === "double" ? "3px double #333" : "1px dashed #888", margin: "6px 0" }} />;
        if (r.kind === "section")
          return (
            <div key={i} className="flex items-center gap-1" style={{ marginTop: 4 }}>
              <span style={{ borderTop: "1px dashed #888", width: 18 }} />
              <span>■ {r.left} ■</span>
              <span style={{ borderTop: "1px dashed #888", flex: 1 }} />
            </div>
          );
        if (r.kind === "cols") return <SlipCols key={i} cells={r.cells} />;
        if (r.kind === "feed") return <div key={i} style={{ height: 10 }} />;
        if (r.kind === "pair")
          return (
            <div key={i} className="flex justify-between gap-3" style={style}>
              <span>{r.left}</span>
              <span className="num whitespace-nowrap">{r.right}</span>
            </div>
          );
        return (
          <div key={i} style={{ ...style, textAlign: r.align, whiteSpace: "pre-wrap", wordBreak: "break-all" }}>
            {r.left}
          </div>
        );
      })}
    </div>
  );
}

/** 「印刷する」ボタン（エプソンのアプリを開く） */
export function PrintButton({ resp, label = "印刷する", className = "btn btn-xl btn-primary", onPrinted }: { resp: PrintResponse | null; label?: string; className?: string; onPrinted?: () => void }) {
  const [sent, setSent] = useState(false);
  if (!resp) return null;
  if (!resp.printable) {
    return (
      <span className="text-sm self-center" style={{ color: "var(--color-muted)" }}>
        印刷は「店舗設定 → プリンター」で使う設定にすると出せます
      </span>
    );
  }
  return (
    <>
      {sent && (
        <span className="text-sm self-center" style={{ color: "var(--color-muted)" }}>
          エプソンのアプリで印刷します。終わったら画面左上の「◀」で NOXIA に戻ります
        </span>
      )}
      <button
        className={className}
        onClick={() => {
          setSent(true);
          sendToPrinter(printXmls(resp)[0]);
          onPrinted?.();
        }}
        data-testid="print-button"
      >
        🖨 {label}
      </button>
    </>
  );
}

/** 伝票を読み込んでプレビューと印刷（会計のあとの精算伝票・レジ締め伝票・テスト印刷） */
export function PrintDialog({ title, path, onClose }: { title: string; path: string; onClose: () => void }) {
  const q = useLoad<PrintResponse>(path, [], { refetchOnFocus: false });
  return (
    <Modal
      title={title}
      onClose={onClose}
      footer={
        <>
          <button className="btn btn-xl" onClick={onClose}>
            閉じる
          </button>
          <PrintButton resp={q.data} />
        </>
      }
    >
      <ErrorBox error={q.error} onRetry={() => q.reload(false)} />
      {q.loading && <Spinner label="伝票を作っています…" />}
      {q.data && <SlipPreview slip={q.data.slip} />}
    </Modal>
  );
}

export type VisitSlipKind = "bill" | "statement" | "estimate";

const VISIT_SLIPS: { kind: VisitSlipKind; label: string; hint: string }[] = [
  { kind: "bill", label: "会計伝票", hint: "合計だけ（かんたん）" },
  { kind: "statement", label: "精算伝票", hint: "明細つき（誰に何がいくつ）" },
  { kind: "estimate", label: "概算伝票", hint: "いま／延長したら" },
];

/**
 * 会計の前に出す 3 種類の伝票（会計伝票・精算伝票・概算伝票）。上のボタンで選び、紙の見た目を確かめて印刷する。
 * 開いても何も記録しない。概算伝票は、お客様に画面で金額を見せる大きな表示にも切り替えられる（最初はその表示）。
 */
export function VisitSlipsDialog({ visitId, tableName, initial = "estimate", onClose }: { visitId: number; tableName: string; initial?: VisitSlipKind; onClose: () => void }) {
  const [kind, setKind] = useState<VisitSlipKind>(initial);
  const [showSlip, setShowSlip] = useState(false);
  const q = useLoad<PrintResponse>(`/api/visits/${visitId}/print/${kind}`, [], { refetchOnFocus: false });
  const tiers = q.data?.tiers ?? [];
  const label = VISIT_SLIPS.find((s) => s.kind === kind)?.label ?? "";
  // 概算伝票だけ、金額を大きく並べる表示がある（ほかの 2 つは紙の見た目だけ）
  const amounts = kind === "estimate" && !showSlip;
  return (
    <Modal
      title={`${tableName} の伝票`}
      wide
      onClose={onClose}
      footer={
        <>
          {kind === "estimate" && (
            <button className="btn btn-xl" onClick={() => setShowSlip((v) => !v)} disabled={!q.data}>
              {showSlip ? "金額だけ表示" : "伝票の見た目"}
            </button>
          )}
          <button className="btn btn-xl" onClick={onClose}>
            閉じる
          </button>
          <PrintButton key={kind} resp={q.data} label={`${label}を印刷`} />
        </>
      }
    >
      <div className="grid grid-cols-3 gap-2 mb-3" role="group" aria-label="伝票の種類">
        {VISIT_SLIPS.map((s) => (
          <button
            key={s.kind}
            className={`btn btn-lg flex-col !gap-0 ${kind === s.kind ? "btn-primary" : ""}`}
            aria-pressed={kind === s.kind}
            onClick={() => setKind(s.kind)}
            data-testid={`slip-tab-${s.kind}`}
          >
            <span className="text-xl font-bold leading-tight">{s.label}</span>
            <span className="text-sm font-normal leading-tight">{s.hint}</span>
          </button>
        ))}
      </div>
      <ErrorBox error={q.error} onRetry={() => q.reload(false)} />
      {q.loading && <Spinner label="伝票を作っています…" />}
      {q.data && !amounts && <SlipPreview slip={q.data.slip} />}
      {q.data && amounts && (
        <div className={`grid gap-3 ${tiers.length >= 3 ? "grid-cols-3" : tiers.length === 2 ? "grid-cols-2" : "grid-cols-1"}`} data-testid="estimate-tiers">
          {tiers.map((t) => (
            <TierCard key={t.minutes} tier={t} />
          ))}
        </div>
      )}
      {q.data && amounts && (
        <p className="text-sm mt-3" style={{ color: "var(--color-muted)" }}>
          税・サービス料を含む金額です。ご注文を追加すると変わります。延長の分数と料金は「店舗設定 → セット構成」の延長の候補です。
        </p>
      )}
    </Modal>
  );
}

function TierCard({ tier }: { tier: EstimateTier }) {
  const now = tier.minutes === 0;
  const bm = tier.by_method;
  return (
    <div className="card-2 text-center space-y-1" style={now ? { borderColor: "var(--color-accent)", borderWidth: 2 } : undefined} data-testid={`tier-${tier.minutes}`}>
      <div className="text-xl font-bold">{now ? "いまお会計なら" : `${tier.minutes}分 延長したら`}</div>
      <div className="text-base num" style={{ color: "var(--color-muted)" }}>
        {tier.planned_end_at ? `${fmtTime(tier.planned_end_at)} まで` : "時間無制限"}
      </div>
      <div className="font-bold num" style={{ fontSize: "2.6rem", lineHeight: 1.1, color: now ? undefined : "var(--color-orange)" }}>
        {yen(tier.total)}
      </div>
      {Number(tier.per_person) !== Number(tier.total) && (
        // お一人様の金額（サーバーが在席の人数で割った値。1 人の伝票では合計と同じなので出さない）
        <div className="text-base num" data-testid={`per-person-${tier.minutes}`}>
          お一人様 {yen(tier.per_person)}
        </div>
      )}
      {bm.cash && bm.card && (
        <div className="text-sm num" style={{ color: "var(--color-muted)" }}>
          現金 {yen(bm.cash)} ・ カード {yen(bm.card)}
        </div>
      )}
      {tier.extended_entries.length > 0 && !now && (
        <div className="text-xs" style={{ color: "var(--color-muted)" }}>
          延長するセット: {tier.extended_entries.join("・")}
        </div>
      )}
    </div>
  );
}

/** 分けられる枚数の上限（サーバーの receipts.MAX_SPLIT と同じ） */
const MAX_SPLIT = 30;

/** 1 枚ごとの金額をまとめた言葉（例: 「2,934円 × 1枚・2,933円 × 2枚」）。金額はサーバーが分けた値 */
function splitText(amounts: string[]): string {
  const groups = new Map<string, number>();
  for (const a of amounts) groups.set(a, (groups.get(a) ?? 0) + 1);
  return [...groups].map(([a, n]) => `${yen(a)} × ${n}枚`).join("・");
}

/**
 * 領収書（横型・収入印紙を貼る枠つき。宛名・但し書きを入れて発行。2 回目からは「再発行」と印字）。
 * 日付はふつう入れる。「日付なしで印刷」を押すと、日付の欄を手書き用に空けて出す。
 * 「人数で割る」（または枚数を選ぶ）と、領収額を割った金額で人数分の領収書を続けて出す（割り切れない分は 1 円ずつ、はじめの方の枚に足す）。
 */
export function RyoshushoDialog({ checkoutId, onClose }: { checkoutId: number; onClose: () => void }) {
  const [addressee, setAddressee] = useState("");
  const [proviso, setProviso] = useState<string | null>(null);
  const [split, setSplit] = useState(1);
  /** 画面で見せるだけの店（プリンターなし）で、日付を空けて見せる */
  const [blankView, setBlankView] = useState(false);
  const [page, setPage] = useState(0);
  const [preview, setPreview] = useState<PrintResponse | null>(null);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState(false);
  /** 1 回で渡しきれなかった残り（枚数が多いとき） */
  const [rest, setRest] = useState<string[]>([]);
  // 日付あり・なしは別の発行なので、キーも別に持つ
  const idem = useRef({ dated: newIdempotencyKey(), blank: newIdempotencyKey() });
  // 発行した回数。発行より前に予約・開始したプレビューの取り直し（戻ると「再発行」付き）で、発行した領収書の表示を上書きしない
  const issuedCount = useRef(0);

  // 入力に合わせてプレビューを作り直す（記録はしない）
  useEffect(() => {
    let stop = false;
    const at = issuedCount.current;
    const t = setTimeout(async () => {
      try {
        const qs = new URLSearchParams({ addressee, proviso: proviso ?? "", split: String(split), no_date: blankView ? "1" : "" });
        const r = await api<PrintResponse>(`/api/checkouts/${checkoutId}/print/ryoshusho?${qs}`);
        if (stop || at !== issuedCount.current) return;
        setPreview(r);
        setLoadError(null);
        if (proviso === null) setProviso(r.proviso_default ?? "");
      } catch (e) {
        if (!stop) setLoadError(e);
      }
    }, 300);
    return () => {
      stop = true;
      clearTimeout(t);
    };
  }, [checkoutId, addressee, proviso, split, blankView]);

  useEffect(() => {
    idem.current = { dated: newIdempotencyKey(), blank: newIdempotencyKey() };
  }, [addressee, proviso, split]);

  function changeSplit(n: number) {
    setSplit(Math.min(Math.max(n, 1), MAX_SPLIT));
    setPage(0);
    setRest([]);
    setError(null);
  }

  async function issue(noDate: boolean) {
    const k = noDate ? "blank" : "dated";
    setBusy(true);
    setError(null);
    issuedCount.current++;
    try {
      const r = await api<PrintResponse>(`/api/checkouts/${checkoutId}/print/ryoshusho`, {
        method: "POST",
        idempotencyKey: idem.current[k],
        body: { addressee, proviso: proviso ?? "", split, no_date: noDate },
      });
      setPreview(r);
      setPage(0);
      setDone(true);
      const [first, ...others] = printXmls(r);
      setRest(others);
      sendToPrinter(first);
    } catch (e) {
      setError(errorMessage(e));
      if (!(e instanceof ApiError && (e.code === "network" || e.code === "in_progress"))) idem.current[k] = newIdempotencyKey();
    } finally {
      setBusy(false);
    }
  }

  const slips = preview?.slips ?? (preview ? [preview.slip] : []);
  const amounts = preview?.amounts ?? [];
  const shown = slips[Math.min(page, slips.length - 1)];
  const people = preview?.people ?? 0;
  // 枚数を変えた直後は、新しい金額が届くまで発行できない（画面と違う金額で出さない）
  const ready = !!preview && proviso !== null && slips.length === split;
  const sheets = split > 1 ? `${split}枚を` : "";

  return (
    <Modal
      title="領収書"
      wide
      onClose={busy ? undefined : onClose}
      footer={
        <>
          <button className="btn btn-xl" onClick={onClose} disabled={busy}>
            閉じる
          </button>
          {preview?.printable ? (
            <>
              <button className="btn btn-xl" onClick={() => issue(true)} disabled={busy || !ready} data-testid="ryoshusho-issue-no-date">
                🖨 {sheets}日付なしで印刷
              </button>
              <button className="btn btn-xl btn-primary" onClick={() => issue(false)} disabled={busy || !ready} data-testid="ryoshusho-issue">
                🖨 {sheets}
                {preview.issued_before || done ? "再発行して印刷" : "発行して印刷"}
              </button>
            </>
          ) : (
            <>
              <button className="btn btn-xl" onClick={() => setBlankView((v) => !v)} disabled={!preview} aria-pressed={blankView} data-testid="ryoshusho-toggle-date">
                {blankView ? "日付を入れる" : "日付なしにする"}
              </button>
              <PrintButton resp={preview} />
            </>
          )}
        </>
      }
    >
      {/* 上に宛名と但し書き・分ける枚数、下に横型の領収書のプレビュー */}
      <div className="space-y-3">
        <div className="space-y-2">
          <div className="grid grid-cols-2 gap-3">
            <Field label="宛名（空欄なら手書き用に空けます）">
              <input className="input" value={addressee} onChange={(e) => setAddressee(e.target.value)} maxLength={40} placeholder="例: 株式会社〇〇" />
            </Field>
            <Field label="但し書き">
              <input className="input" value={proviso ?? ""} onChange={(e) => setProviso(e.target.value)} maxLength={40} />
            </Field>
          </div>
          <div className="flex flex-wrap items-center gap-2" role="group" aria-label="領収書を分ける">
            <button className={`btn ${split === 1 ? "btn-primary" : ""}`} aria-pressed={split === 1} disabled={busy} onClick={() => changeSplit(1)} data-testid="split-one">
              分けない（1枚）
            </button>
            {people > 1 && people <= MAX_SPLIT && (
              <button className={`btn ${split === people ? "btn-primary" : ""}`} aria-pressed={split === people} disabled={busy} onClick={() => changeSplit(people)} data-testid="split-people">
                人数で割る（{people}名）
              </button>
            )}
            <span className="flex items-center gap-1">
              <button className="btn" style={{ minWidth: 52 }} disabled={busy || split <= 1} onClick={() => changeSplit(split - 1)} aria-label="領収書の枚数を減らす">
                −
              </button>
              <span className="text-lg font-bold num text-center" style={{ minWidth: 48 }} data-testid="split-count">
                {split}枚
              </span>
              <button className="btn" style={{ minWidth: 52 }} disabled={busy || split >= MAX_SPLIT} onClick={() => changeSplit(split + 1)} aria-label="領収書の枚数を増やす">
                ＋
              </button>
            </span>
            {split > 1 && amounts.length === split && (
              <span className="text-lg font-bold num" data-testid="split-amounts">
                {splitText(amounts)}
              </span>
            )}
          </div>
          {preview?.issued_before && !done && (
            <p className="text-base font-bold" style={{ color: "var(--color-warn)" }}>
              この会計の領収書は発行済みです。もう一度出すと「再発行」と印字されます。
            </p>
          )}
          {done && (
            <p className="text-base font-bold" style={{ color: "var(--color-ok)" }}>
              発行を記録しました。エプソンのアプリで印刷します（終わったら画面左上の「◀」で戻ります）。
            </p>
          )}
          {rest.length > 0 && (
            <button
              className="btn btn-lg btn-ok w-full"
              onClick={() => {
                sendToPrinter(rest[0]);
                setRest(rest.slice(1));
              }}
              data-testid="ryoshusho-rest"
            >
              🖨 続きを印刷する（あと {rest.length} 回）
            </button>
          )}
          {preview && !preview.printable && (
            <p className="text-sm" style={{ color: "var(--color-muted)" }} data-testid="ryoshusho-screen-only">
              プリンターで出す設定になっていないので、画面で見せるだけです（発行の記録は付きません）。手書きで渡したときは、手書き領収書の金額の画面で記録できます。
            </p>
          )}
          {error && (
            <p className="text-base font-bold" role="alert" style={{ color: "var(--color-danger)" }}>
              {error}
            </p>
          )}
        </div>
        <div>
          <ErrorBox error={loadError} />
          {slips.length > 1 && (
            <div className="flex items-center justify-center gap-3 mb-2">
              <button className="btn btn-sm" disabled={page <= 0} onClick={() => setPage(page - 1)} aria-label="前の領収書を見る">
                ◀
              </button>
              <span className="num font-bold" data-testid="split-page">
                {page + 1} / {slips.length} 枚目
              </span>
              <button className="btn btn-sm" disabled={page >= slips.length - 1} onClick={() => setPage(page + 1)} aria-label="次の領収書を見る">
                ▶
              </button>
            </div>
          )}
          {shown ? <SlipPreview slip={shown} /> : !loadError && <Spinner label="領収書を作っています…" />}
        </div>
      </div>
    </Modal>
  );
}

/**
 * 会計のあとに出す「レシート」（精算伝票・入金内訳つき）と「領収書」のボタン。
 * プリンターの設定に関係なくいつも出す。プリンターで出す設定のものは印刷まで、そうでないものは画面で見せる（お客様に見せる・手書きの元にする）。
 * receiptAmount（サーバーが出した領収額。現金＋カード）が 0 の会計（全額ツケ）は、領収書を押せない。
 * compact: 下の小さい説明を出さない（パソコンの一覧の詳細など、ボタンを小さくしたいところ）。
 */
export function CheckoutPrintButtons({
  checkoutId,
  receiptAmount,
  className = "btn btn-xl",
  compact = false,
  onClosed,
}: {
  checkoutId: number;
  receiptAmount?: string;
  className?: string;
  compact?: boolean;
  /** ダイアログを閉じたとき（領収書を発行したら一覧の「発行済」を読み直す、など） */
  onClosed?: () => void;
}) {
  const printer = usePrinter();
  const [open, setOpen] = useState<"receipt" | "ryoshusho" | null>(null);
  const noRyoshusho = receiptAmount !== undefined && toInt(receiptAmount) <= 0;
  // 設定を読み込むまでは説明を出さない（読み込み中に「画面で見る」と出して、すぐ「印刷」に変わらないように）
  const loaded = !!printer.config;
  const close = () => {
    setOpen(null);
    onClosed?.();
  };
  const receiptHint = !loaded ? "" : printer.can("receipt") ? "精算伝票を印刷" : "精算伝票を画面で見る";
  const ryoshushoHint = noRyoshusho ? "全額ツケのため出せません" : !loaded ? "" : printer.can("ryoshusho") ? "宛名を入れて印刷" : "画面で見る";
  return (
    <>
      <button className={compact ? className : `${className} flex-col !gap-0`} onClick={() => setOpen("receipt")} data-testid="print-receipt">
        <span>🧾 レシート</span>
        {!compact && <span className="text-sm font-normal leading-tight">{receiptHint || " "}</span>}
      </button>
      <button
        className={compact ? className : `${className} flex-col !gap-0`}
        onClick={() => setOpen("ryoshusho")}
        disabled={noRyoshusho}
        title={noRyoshusho ? "全額ツケのため、領収書は出せません" : undefined}
        data-testid="print-ryoshusho"
      >
        <span>📄 領収書</span>
        {!compact && <span className="text-sm font-normal leading-tight">{ryoshushoHint || " "}</span>}
      </button>
      {open === "receipt" && <PrintDialog title="レシート（精算伝票・入金内訳つき）" path={`/api/checkouts/${checkoutId}/print/receipt`} onClose={close} />}
      {open === "ryoshusho" && <RyoshushoDialog checkoutId={checkoutId} onClose={close} />}
    </>
  );
}
