"use client";

import { useState } from "react";
import { errorMessage } from "@/lib/api";
import { toInt, yen } from "@/lib/format";
import { Modal, NumberPad } from "./ui";

export const CANCEL_REASONS = ["入力ミス", "お客様のキャンセル", "提供できなかった"];
const DISCOUNT_REASONS = ["常連割引", "サービス", "端数調整"];

/** 理由を大きなボタンで選ぶ（その他は入力） */
export function ReasonModal({
  title,
  note,
  reasons,
  confirmLabel,
  danger,
  onClose,
  onSubmit,
}: {
  title: string;
  note?: string;
  reasons: string[];
  confirmLabel: string;
  danger?: boolean;
  onClose: () => void;
  onSubmit: (reason: string) => Promise<void>;
}) {
  const [picked, setPicked] = useState<string | null>(null);
  const [other, setOther] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const reason = picked === "その他" ? other.trim() : picked;
  return (
    <Modal
      title={title}
      onClose={busy ? undefined : onClose}
      footer={
        <>
          <button className="btn btn-xl" onClick={onClose} disabled={busy}>
            やめる
          </button>
          <button
            className={`btn btn-xl ${danger ? "btn-danger" : "btn-primary"}`}
            disabled={!reason || busy}
            onClick={async () => {
              setBusy(true);
              setError(null);
              try {
                await onSubmit(reason!);
              } catch (e) {
                setError(errorMessage(e));
              } finally {
                setBusy(false);
              }
            }}
          >
            {busy ? "処理中…" : confirmLabel}
          </button>
        </>
      }
    >
      {note && <p className="text-lg mb-3">{note}</p>}
      <div className="text-base mb-2" style={{ color: "var(--color-muted)" }}>
        理由（記録されます）
      </div>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
        {[...reasons, "その他"].map((r) => (
          <button key={r} className={`btn btn-lg ${picked === r ? "btn-primary" : ""}`} onClick={() => setPicked(r)} aria-pressed={picked === r}>
            {r}
          </button>
        ))}
      </div>
      {picked === "その他" && <input className="input mt-3" autoFocus value={other} onChange={(e) => setOther(e.target.value)} placeholder="理由を入力" />}
      {error && (
        <p className="text-lg font-bold mt-3" role="alert" style={{ color: "var(--color-danger)" }}>
          {error}
        </p>
      )}
    </Modal>
  );
}

export type ProductDiscount = { amount: number; reason: string };

/**
 * 商品の値引き（注文画面で商品を選んで「料金調整（値引き）」）: 1 つあたりの値引き額と理由を決めるだけで、ここでは何も登録しない。
 * 決めたあとに「誰に付けるか」を押すと、値引き後の単価で今回の注文に入る（単価・バックの計算はサーバー）。売値まで（売値と同じ = 無料）。
 */
export function ProductDiscountModal({
  productName,
  price,
  initial,
  onClose,
  onDone,
}: {
  productName: string;
  price: string;
  initial?: ProductDiscount | null;
  onClose: () => void;
  onDone: (d: ProductDiscount) => void;
}) {
  const max = toInt(price);
  const known = (r: string) => DISCOUNT_REASONS.includes(r);
  const [amount, setAmount] = useState(initial ? String(initial.amount) : "");
  const [picked, setPicked] = useState<string | null>(initial ? (known(initial.reason) ? initial.reason : "その他") : null);
  const [other, setOther] = useState(initial && !known(initial.reason) ? initial.reason : "");
  const reason = picked === "その他" ? other.trim() : picked;
  const n = toInt(amount);
  const over = n > max;
  return (
    <Modal
      title={`${productName} の値引き`}
      wide
      onClose={onClose}
      footer={
        <>
          <button className="btn btn-xl" onClick={onClose}>
            やめる
          </button>
          <button className="btn btn-xl btn-primary" disabled={!n || over || !reason} onClick={() => onDone({ amount: n, reason: reason! })}>
            {n && !over ? `${yen(n)} 引きで決める` : "決める"}
          </button>
        </>
      }
    >
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div>
          <div className="flex items-baseline justify-between gap-2">
            <span className="text-lg num">売値 {yen(max)}</span>
            <span className="text-4xl font-bold num" data-testid="product-discount-amount">
              −{yen(n)}
            </span>
          </div>
          <div className="text-right text-xl font-bold num mb-2" role={over ? "alert" : undefined} style={over ? { color: "var(--color-danger)" } : undefined} data-testid="product-discount-after">
            {over ? `売値（${yen(max)}）までです` : `値引き後 ${yen(max - n)}`}
          </div>
          <NumberPad value={amount} onChange={setAmount} quick={[100, 300, 500, 1000].filter((q) => q < max)} />
        </div>
        <div>
          <p className="text-sm mb-2" style={{ color: "var(--color-muted)" }}>
            1 つあたりの値引き額です。決めたあとに「誰に付けるか」を押すと、値引きした金額で注文に入ります（バックも値引き後の金額で計算）。
          </p>
          {max > 0 && (
            <button className="btn w-full mb-3" onClick={() => setAmount(String(max))}>
              無料にする（{yen(max)} 引き）
            </button>
          )}
          <div className="text-base mb-2" style={{ color: "var(--color-muted)" }}>
            理由（記録されます）
          </div>
          <div className="grid gap-2">
            {[...DISCOUNT_REASONS, "その他"].map((r) => (
              <button key={r} className={`btn btn-lg ${picked === r ? "btn-primary" : ""}`} onClick={() => setPicked(r)} aria-pressed={picked === r}>
                {r}
              </button>
            ))}
          </div>
          {picked === "その他" && <input className="input mt-3" value={other} onChange={(e) => setOther(e.target.value)} placeholder="理由を入力" />}
        </div>
      </div>
    </Modal>
  );
}

/** 値引き（伝票全体）。金額と理由。値増しは扱わない（UNIFIED_PLAN 6 章 Q9） */
export function DiscountModal({ title = "値引き", onClose, onSubmit }: { title?: string; onClose: () => void; onSubmit: (amount: number, reason: string) => Promise<void> }) {
  const [amount, setAmount] = useState("");
  const [picked, setPicked] = useState<string | null>(null);
  const [other, setOther] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const reason = picked === "その他" ? other.trim() : picked;
  return (
    <Modal
      title={title}
      wide
      onClose={busy ? undefined : onClose}
      footer={
        <>
          <button className="btn btn-xl" onClick={onClose} disabled={busy}>
            やめる
          </button>
          <button
            className="btn btn-xl btn-primary"
            disabled={!toInt(amount) || !reason || busy}
            onClick={async () => {
              setBusy(true);
              setError(null);
              try {
                await onSubmit(toInt(amount), reason!);
              } catch (e) {
                setError(errorMessage(e));
              } finally {
                setBusy(false);
              }
            }}
          >
            {busy ? "処理中…" : `${yen(toInt(amount))} 値引きする`}
          </button>
        </>
      }
    >
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div>
          <div className="text-5xl font-bold num text-right mb-3">{yen(toInt(amount))}</div>
          <NumberPad value={amount} onChange={setAmount} quick={[500, 1000, 2000, 5000]} />
        </div>
        <div>
          <div className="text-base mb-2" style={{ color: "var(--color-muted)" }}>
            理由（記録されます）
          </div>
          <div className="grid gap-2">
            {[...DISCOUNT_REASONS, "その他"].map((r) => (
              <button key={r} className={`btn btn-lg ${picked === r ? "btn-primary" : ""}`} onClick={() => setPicked(r)}>
                {r}
              </button>
            ))}
          </div>
          {picked === "その他" && <input className="input mt-3" value={other} onChange={(e) => setOther(e.target.value)} placeholder="理由を入力" />}
          {error && (
            <p className="text-lg font-bold mt-3" role="alert" style={{ color: "var(--color-danger)" }}>
              {error}
            </p>
          )}
        </div>
      </div>
    </Modal>
  );
}
