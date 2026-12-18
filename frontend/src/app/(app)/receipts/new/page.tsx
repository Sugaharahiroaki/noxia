"use client";

/**
 * レシート（領収書）の登録: 撮る → AI が読み取る → そのまま登録。
 * 上部バーの「レシート」ボタンで撮った写真はここへ渡され、開いた瞬間に送信して AI が読み取る。読み取れたらサーバーがそのまま登録する
 * （この画面を離れても登録される）。支払方法は前回と同じもので始め、読み取りを待つあいだに変えられる。
 * 読み取れなかった・疑わしいものだけ「確認 → 支払方法・登録」へ進む（理由は check_note）。
 * 勘定科目と税率は AI が分ける。決められたものはそのまま帳簿に入り、決められなかったものは確認待ちに残る。
 * 登録後は卓一覧へ戻り「取り消す」付きの通知を出す。
 */
import { useRouter } from "next/navigation";
import { useEffect, useMemo, useRef, useState } from "react";
import { CameraCapture, type CapturedFile } from "@/components/CameraCapture";
import { FieldErrors, ReasonPicker, RequireCaps, Wizard } from "@/components/common";
import { PollingDialog } from "@/components/PollingDialog";
import { useToast } from "@/components/Toast";
import { ErrorBox, NumberPad } from "@/components/ui";
import { api, ApiError, newIdempotencyKey, uploadFile } from "@/lib/api";
import { fmtDate, yen } from "@/lib/format";
import { onPendingCapture, takePendingCapture } from "@/lib/pendingCapture";
import { useSession } from "@/lib/session";
import { PAYMENT_METHODS, type Receipt, type ReceiptPaymentMethod } from "@/lib/types_expenses";

const STEPS = ["撮影", "確認", "支払方法・登録"];
const MEMO_OPTIONS = ["氷・レモン・割り物", "お菓子・乾き物", "備品・消耗品", "お酒の仕入", "タクシー・交通費", "お客様用の買い物"];
/** 確認の理由（check_note）と同じことを言う警告。二重に出さない */
const HELD_WARNINGS = new Set(["not_receipt", "multiple_receipts", "breakdown_mismatch"]);
const METHOD_KEY = "noxia.receipt.method"; // 前回選んだ支払方法（次の初期値にする）

function todayJst(): string {
  return new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Tokyo" });
}
function addDays(iso: string, d: number): string {
  const dt = new Date(iso + "T00:00:00+09:00");
  dt.setDate(dt.getDate() + d);
  return dt.toLocaleDateString("sv-SE", { timeZone: "Asia/Tokyo" });
}
function lastMethod(): ReceiptPaymentMethod {
  try {
    const v = window.localStorage.getItem(METHOD_KEY);
    if (v && PAYMENT_METHODS.some((m) => m.key === v)) return v as ReceiptPaymentMethod;
  } catch {
    /* 保存できない端末では既定のまま */
  }
  return "store_cash";
}
function rememberMethod(m: ReceiptPaymentMethod) {
  try {
    window.localStorage.setItem(METHOD_KEY, m);
  } catch {
    /* 保存できなくても登録には影響しない */
  }
}

export default function NewReceiptPage() {
  const router = useRouter();
  const toast = useToast();
  const { can } = useSession();
  const [step, setStep] = useState(0);
  const [captured, setCaptured] = useState<CapturedFile | null>(null);
  const [progress, setProgress] = useState<number | null>(null);
  const [receipt, setReceipt] = useState<Receipt | null>(null);
  const [polling, setPolling] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [switching, setSwitching] = useState(false); // 読み取り中の支払方法の変更を送っている
  // 確認値
  const [date, setDate] = useState(todayJst());
  const [amount, setAmount] = useState("");
  const [vendor, setVendor] = useState("");
  const [method, setMethod] = useState<ReceiptPaymentMethod>("store_cash");
  const [memo, setMemo] = useState("");
  // 送信中の写真と二重登録防止キー（撮り直すたびに新しいキー。同じ写真の再送は同じキー）
  const uploadKey = useRef(newIdempotencyKey());
  const draft = useRef<Receipt | null>(null);

  function fillFrom(r: Receipt) {
    setReceipt(r);
    draft.current = r;
    if (r.receipt_date) setDate(r.receipt_date);
    if (r.total_amount) setAmount(String(Math.round(Number(r.total_amount))));
    if (r.vendor) setVendor(r.vendor);
    setMethod(r.payment_method);
  }

  /** 登録できた: 通知（取り消す付き）を出して元の画面へ戻る。 */
  function leaveRegistered(r: Receipt) {
    draft.current = null;
    const how = PAYMENT_METHODS.find((m) => m.key === r.payment_method)?.label ?? "";
    const state = r.status === "approved" ? "AI が仕分けて帳簿に入れました" : r.register_wait ? "開店したときにレジから引いて帳簿に入れます" : "確認待ち";
    // 店舗現金は登録した時点でレジから引く（レジ締めで差し引かれる）
    const fromRegister = r.register_cash ? `・レジから ${yen(r.register_cash.amount)} 引きました` : "";
    toast.show({
      message: `レシートを登録しました（${yen(r.total_amount)}${r.vendor ? `・${r.vendor}` : ""}・${how}・${state}${fromRegister}）`,
      action: {
        label: "取り消す",
        onClick: async () => {
          await api(`/api/expenses/receipts/${r.id}/void`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: { reason: "登録直後の取り消し" } });
          toast.show({ message: "登録を取り消しました", tone: "info" });
        },
      },
    });
    goBack();
  }

  function goBack() {
    router.replace(can("floor.operate") ? "/floor" : "/receipts");
  }

  /** 読み取りが終わった: 登録まで済んでいれば戻る。下書きのまま（読み取れない・疑わしい）なら確認の画面へ。 */
  function settle(r: Receipt) {
    setPolling(false);
    if (r.status === "draft") {
      fillFrom(r);
      setStep(1);
    } else if (r.status === "voided") {
      draft.current = null;
      retake();
    } else {
      leaveRegistered(r);
    }
  }

  /** 読み取りを待つあいだに支払方法を変える（登録はこの支払方法で行われる）。 */
  async function switchMethod(m: ReceiptPaymentMethod) {
    if (!receipt || switching || m === method) return;
    const before = method;
    setSwitching(true);
    setMethod(m); // 押した瞬間に選んだ色にする（送れなかったら戻す）
    try {
      await api<Receipt>(`/api/expenses/receipts/${receipt.id}`, { method: "PATCH", body: { payment_method: m } });
      rememberMethod(m);
    } catch (e) {
      // 先に読み取りが終わっていた（登録済み）ときは変えられない。登録の通知に実際の支払方法が出る
      setMethod(before);
      setErr(e);
    } finally {
      setSwitching(false);
    }
  }

  /** 登録していない下書きを捨てる（撮り直したとき。失敗しても先へ進む）。 */
  async function discardDraft() {
    const d = draft.current;
    draft.current = null;
    if (!d) return;
    try {
      await api(`/api/expenses/receipts/${d.id}/void`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: { reason: "撮り直し" } });
    } catch {
      /* 下書きが残るだけ（一覧から取り消せる） */
    }
  }

  async function upload(c: CapturedFile) {
    setBusy(true);
    setErr(null);
    setProgress(0);
    try {
      const r = await uploadFile<Receipt>("/api/expenses/receipts", c.file, { payment_method: lastMethod(), origin: c.isPdf ? "electronic" : "paper_photo", auto_submit: "1", captured_at: new Date().toISOString() },
        { idempotencyKey: uploadKey.current, onProgress: setProgress });
      fillFrom(r);
      if (r.status === "ocr_running") setPolling(true);
      else settle(r);
    } catch (e) {
      setErr(e);
    } finally {
      setBusy(false);
      setProgress(null);
    }
  }

  /** 撮れた写真で始める: すぐ送信して AI 読取へ（「これでよい」は聞かない）。 */
  function begin(c: CapturedFile) {
    void discardDraft();
    uploadKey.current = newIdempotencyKey();
    setCaptured(c);
    setReceipt(null);
    setPolling(false);
    setStep(0);
    setDate(todayJst());
    setAmount("");
    setVendor("");
    setMemo("");
    void upload(c);
  }

  function retake() {
    void discardDraft();
    setCaptured(null);
    setReceipt(null);
    setErr(null);
    setStep(0);
  }

  // 「レシート」ボタンで撮った写真が渡されていれば、開いた瞬間に始める。開いたままもう一度撮ったときも同じ
  useEffect(() => {
    setMethod(lastMethod());
    const start = () => {
      const c = takePendingCapture();
      if (c) begin(c);
    };
    start();
    return onPendingCapture(start);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function finish() {
    if (!receipt) return;
    setBusy(true);
    setErr(null);
    try {
      const r1 = await api<Receipt>(`/api/expenses/receipts/${receipt.id}`, {
        method: "PATCH",
        body: { receipt_date: date, total_amount: amount, vendor, payment_method: method, memo, version: receipt.version },
      });
      const r2 = await api<Receipt>(`/api/expenses/receipts/${receipt.id}/submit`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: { version: r1.version } });
      rememberMethod(method);
      leaveRegistered(r2);
    } catch (e) {
      setErr(e);
    } finally {
      setBusy(false);
    }
  }

  const ocr = receipt?.ocr;
  const missing = useMemo(() => new Set(ocr?.missing_fields ?? []), [ocr]);
  const breakdownTotal = (receipt?.tax_breakdown ?? []).reduce((s, r) => s + Number(r.taxable_incl), 0);
  const mismatch = receipt && receipt.tax_breakdown.length > 0 && amount !== "" && breakdownTotal !== Number(amount);
  const aiRead = ocr?.status === "done";
  const aiAccount = ocr?.suggested_account_name || ""; // 承認できる人にだけ返る

  return (
    <RequireCaps caps={["expenses.submit"]} message="領収書を登録する権限がありません。">
      <div className="max-w-3xl mx-auto space-y-4">
        {/* 読み取れたらそのまま登録するので、手順は確認が要るときだけ出す */}
        {step > 0 && <Wizard steps={STEPS} current={step} />}
        <ErrorBox error={err} />
        {err instanceof ApiError && err.details ? <FieldErrors details={err.details} /> : null}

        {step === 0 && (
          <div className="space-y-3">
            <h1 className="text-2xl font-bold">{captured ? "送っています…" : "レシートを撮る"}</h1>
            <CameraCapture value={captured} onChange={(c) => (c ? begin(c) : retake())} retake={false} label="レシートを撮る" />
            {captured && busy && (
              <p className="badge badge-accent" style={{ fontSize: "1.1rem" }}>
                {progress !== null ? `送信中… ${Math.round(progress * 100)}%` : "送信中…"}
              </p>
            )}
            {captured && !busy && !polling && !receipt && (
              <div className="grid grid-cols-2 gap-3">
                <button className="btn btn-xl" onClick={retake}>
                  撮り直す
                </button>
                <button className="btn btn-xl btn-primary" onClick={() => upload(captured)}>
                  もう一度送る
                </button>
              </div>
            )}
          </div>
        )}

        {polling && receipt && (
          <PollingDialog<Receipt>
            title="レシートを読み取っています"
            path={`/api/expenses/receipts/${receipt.id}`}
            isDone={(r) => r.status !== "ocr_running"}
            onDone={settle}
            onFailed={() => {
              // 待たずに戻る・時間切れ: 登録はサーバーが続ける
              draft.current = null;
              toast.show({ message: "読み取れたら自動で登録します。読み取れなかったときは「レシート・領収書」の確認待ちに残ります。", tone: "info", durationMs: 8000 });
              goBack();
            }}
            skipLabel="待たずに戻る（読み取れたら自動で登録）"
            message="読み取れたら、そのまま登録します。"
          >
            <div data-testid="reading-methods">
              <span className="label">何で払いましたか（違うときだけ押してください）</span>
              <div className="grid grid-cols-2 gap-2">
                {PAYMENT_METHODS.map((m) => (
                  <button key={m.key} className={`btn btn-lg ${method === m.key ? "btn-primary" : ""}`} aria-pressed={method === m.key} onClick={() => switchMethod(m.key)}>
                    {m.label}
                  </button>
                ))}
              </div>
            </div>
          </PollingDialog>
        )}

        {step === 1 && receipt && (
          <div className="space-y-4">
            <h1 className="text-2xl font-bold">内容を確認してください</h1>
            {ocr?.status === "failed" || ocr?.status === "skipped" ? (
              <p className="badge badge-warn" style={{ fontSize: "1rem", whiteSpace: "normal" }}>
                {ocr.status === "failed" ? "読み取れなかったので、手で入力してください。" : "AI 読取を使えないので、手で入力してください。"}
                {ocr.error ? `（${ocr.error}）` : ""}
              </p>
            ) : null}
            {receipt.check_note && (
              <p className="badge badge-warn" style={{ fontSize: "1.1rem", whiteSpace: "normal" }} data-testid="check-note">
                {receipt.check_note}
              </p>
            )}
            {ocr?.warnings.filter((w) => !HELD_WARNINGS.has(w.code)).map((w) => (
              <p key={w.code} className="badge badge-warn" style={{ fontSize: "1rem" }}>
                {w.message}
              </p>
            ))}
            <div className="grid md:grid-cols-2 gap-4">
              <div className="space-y-3">
                <div>
                  <span className="label">金額（税込）</span>
                  <div className="card-2 num text-right" style={{ fontSize: "3rem", fontWeight: 800, minHeight: 84, borderColor: missing.has("total_amount") && amount === "" ? "var(--color-danger)" : undefined }}>
                    {amount ? yen(amount) : "—"}
                  </div>
                  {mismatch && (
                    <p className="text-sm mt-1" style={{ color: "var(--color-warn)" }}>
                      8%・10% の内訳の合計（{yen(breakdownTotal)}）と違います。登録はできますが、オーナー・経理の確認待ちになります。
                    </p>
                  )}
                </div>
                <NumberPad value={amount} onChange={setAmount} quick={[1000, 2000, 3000, 5000]} />
              </div>
              <div className="space-y-3">
                <div>
                  <span className="label">日付</span>
                  <div className="grid grid-cols-2 gap-2 mb-2">
                    <button className={`btn btn-lg ${date === todayJst() ? "btn-primary" : ""}`} onClick={() => setDate(todayJst())}>
                      今日
                    </button>
                    <button className={`btn btn-lg ${date === addDays(todayJst(), -1) ? "btn-primary" : ""}`} onClick={() => setDate(addDays(todayJst(), -1))}>
                      昨日
                    </button>
                  </div>
                  <input type="date" className="input input-lg" style={{ textAlign: "left" }} max={todayJst()} value={date} onChange={(e) => e.target.value && setDate(e.target.value)} />
                  <div className="text-sm mt-1" style={{ color: "var(--color-muted)" }}>
                    {fmtDate(date)}
                  </div>
                </div>
                <div>
                  <span className="label">お店の名前（支払先）</span>
                  <input className="input input-lg" style={{ textAlign: "left", borderColor: missing.has("vendor") && !vendor ? "var(--color-danger)" : undefined }} value={vendor} onChange={(e) => setVendor(e.target.value)} placeholder="読み取れなかったら入力" />
                </div>
                {aiRead && (
                  <div className="card-2" data-testid="ai-sorting">
                    <div className="label">AI の仕分け</div>
                    {aiAccount && (
                      <div className="flex justify-between text-lg">
                        <span>勘定科目</span>
                        <strong>{aiAccount}</strong>
                      </div>
                    )}
                    {receipt.tax_breakdown.length > 0 ? (
                      receipt.tax_breakdown.map((r, i) => (
                        <div key={i} className="flex justify-between text-lg num">
                          <span>{Number(r.rate) === 0 ? "税の対象外" : `${r.rate}% 対象`}</span>
                          <span>{yen(r.taxable_incl)}</span>
                        </div>
                      ))
                    ) : (
                      <div className="text-sm" style={{ color: "var(--color-muted)" }}>
                        税率の記載が読み取れませんでした（10% として扱います）。
                      </div>
                    )}
                  </div>
                )}
                {receipt.invoice_number && (
                  <div className="text-sm" style={{ color: "var(--color-muted)" }}>
                    登録番号 {receipt.invoice_number}
                  </div>
                )}
                {/* 進むボタンは右の列に置く（iPad 横でスクロールせずに押せるように） */}
                <div className="grid grid-cols-2 gap-3 pt-1">
                  <button className="btn btn-xl" onClick={retake}>
                    撮り直す
                  </button>
                  <button className="btn btn-xl btn-primary" disabled={!amount || Number(amount) <= 0 || !date} onClick={() => setStep(2)}>
                    次へ →
                  </button>
                </div>
              </div>
            </div>
          </div>
        )}

        {step === 2 && receipt && (
          <div className="space-y-4">
            <h1 className="text-2xl font-bold">何で払いましたか</h1>
            {receipt.check_note && (
              <p className="badge badge-warn" style={{ fontSize: "1rem", whiteSpace: "normal" }}>
                {receipt.check_note}
              </p>
            )}
            <div className="grid md:grid-cols-2 gap-4">
              <div className="grid grid-cols-1 gap-2 content-start">
                {PAYMENT_METHODS.map((m) => (
                  <button key={m.key} className={`btn btn-lg ${method === m.key ? "btn-primary" : ""}`} style={{ minHeight: 68, flexDirection: "column", alignItems: "flex-start" }} onClick={() => setMethod(m.key)}>
                    <span>{m.label}</span>
                    <span className="text-sm font-normal" style={{ opacity: 0.8 }}>
                      {m.hint}
                    </span>
                  </button>
                ))}
              </div>
              <div className="space-y-3">
                <div className="card-2 space-y-1 text-lg">
                  <div className="flex justify-between">
                    <span>金額</span>
                    <strong className="num">{yen(amount)}</strong>
                  </div>
                  <div className="flex justify-between">
                    <span>日付</span>
                    <span>{fmtDate(date)}</span>
                  </div>
                  <div className="flex justify-between">
                    <span>支払先</span>
                    <span>{vendor || "—"}</span>
                  </div>
                  {method === "store_cash" && (
                    <p className="text-sm" style={{ color: "var(--color-muted)" }} data-testid="store-cash-note">
                      登録すると、いまのレジから出金します（レジ締めの現金・手残りから引かれます）。レジで先に同じ金額の出金を入れてあるときは、その出金に結び付きます。
                    </p>
                  )}
                  {method === "other" && (
                    <p className="text-sm" style={{ color: "var(--color-muted)" }}>
                      「その他」は確認待ちになり、オーナー・経理がどこから払ったかを決めます。
                    </p>
                  )}
                </div>
                <details>
                  <summary className="text-sm" style={{ color: "var(--color-muted)" }}>
                    メモを付ける（任意）{memo ? `: ${memo}` : ""}
                  </summary>
                  <div className="mt-2">
                    <ReasonPicker options={MEMO_OPTIONS} value={memo} onChange={setMemo} otherLabel="その他・入力する" />
                  </div>
                </details>
                <button className="btn btn-xl btn-ok w-full" style={{ minHeight: 100, fontSize: "1.8rem" }} disabled={busy} onClick={finish}>
                  {busy ? "登録中…" : "登録する"}
                </button>
                <button className="btn btn-lg w-full" onClick={() => setStep(1)} disabled={busy}>
                  ← 戻る
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    </RequireCaps>
  );
}
